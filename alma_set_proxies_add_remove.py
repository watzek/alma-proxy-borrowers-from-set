#!/usr/bin/env python3
"""
Make every user in an Alma user set a proxy for one specific user,
or (with --remove) take that proxy relationship away from every user in the set.

Usage:
    export ALMA_API_KEY=...            # or pass --api-key
    python alma_set_proxies.py --set-id 123 --proxy-for 0725447            # dry run
    python alma_set_proxies.py --set-id 123 --proxy-for 0725447 --apply --limit 1
    python alma_set_proxies.py --set-id 123 --proxy-for 0725447 --apply

    # Remove last term's group (use last term's set):
    python alma_set_proxies.py --set-id 122 --proxy-for 0725447 --remove            # dry run
    python alma_set_proxies.py --set-id 122 --proxy-for 0725447 --remove --apply --limit 1
    python alma_set_proxies.py --set-id 122 --proxy-for 0725447 --remove --apply

    Each semester: run --remove with LAST term's set first, then add with the
    NEW set, so students who continue end up correctly linked.

The API key needs: Configuration (read) and Users (read/write).

Notes:
  * Nothing is written to Alma unless --apply is given.
  * Alma's user PUT replaces the whole record, lists included, so the script
    sends the full record back and ADDS to any existing proxy_for_user entries.
  * user_role is left out of the PUT: Alma keeps existing roles when it's absent.
  * With --apply, each original record is saved to the backup directory first.
    Those files contain patron data; delete them when you no longer need them.
  * With --remove, only the --proxy-for user is taken off each record; any
    other proxy relationships the user has are kept.
  * Safe to re-run: users who are already proxies (or, with --remove, who
    aren't proxies) are skipped.
  * Each run writes a results CSV (user IDs and outcomes only) to the
    current folder unless --log is given.

Requires: pip install requests
"""

import argparse
import copy
import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import requests

DEFAULT_BASE_URL = "https://api-na.hosted.exlibrisgroup.com/almaws/v1"
PROXY_TYPE = "CIRCULATION"
PAGE_SIZE = 100
MAX_TRIES = 5

# Fields that are expected to differ after an update, so not worth a warning.
IGNORE_IN_CHECK = {"proxy_for_user", "last_modified_date", "last_modified_by"}


class AlmaError(Exception):
    pass


class Alma:
    def __init__(self, api_key, base_url):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"apikey {api_key}",
            "Accept": "application/json",
        })

    def request(self, method, path, **kwargs):
        """Call the API, retrying rate limits, server errors and dropped connections."""
        for attempt in range(1, MAX_TRIES + 1):
            last_try = attempt == MAX_TRIES
            try:
                resp = self.session.request(
                    method, self.base_url + path, timeout=60, **kwargs)
            except requests.RequestException as e:
                if last_try:
                    raise AlmaError(f"{method} {path}: {e}") from e
            else:
                if resp.ok:
                    try:
                        return resp.json()
                    except ValueError as e:
                        raise AlmaError(f"{method} {path}: response was not JSON") from e
                retryable = resp.status_code == 429 or resp.status_code >= 500
                if last_try or not retryable or "DAILY_THRESHOLD" in resp.text:
                    raise AlmaError(
                        f"{method} {path}: HTTP {resp.status_code}: {error_text(resp)}")
            time.sleep(2 ** (attempt - 1))

    def get_set(self, set_id):
        return self.request("GET", f"/conf/sets/{quote(set_id, safe='')}")

    def get_set_members(self, set_id):
        """Return all set members, paging until we have total_record_count."""
        members, offset = [], 0
        while True:
            page = self.request(
                "GET", f"/conf/sets/{quote(set_id, safe='')}/members",
                params={"limit": PAGE_SIZE, "offset": offset})
            batch = page.get("member") or []
            members.extend(batch)
            offset += len(batch)
            total = int(page.get("total_record_count") or 0)
            if offset >= total:
                return members
            if not batch:
                raise AlmaError(f"Set says it has {total} members but only {offset} came back")

    def get_user(self, user_id):
        return self.request("GET", f"/users/{quote(user_id, safe='')}")

    def put_user(self, user_id, user):
        return self.request("PUT", f"/users/{quote(user_id, safe='')}", json=user)


def error_text(resp):
    """Pull the readable messages out of an Alma error response."""
    try:
        errors = resp.json()["errorList"]["error"]
        return "; ".join(f"{e.get('errorCode')} {e.get('errorMessage')}" for e in errors)
    except (ValueError, KeyError, TypeError, AttributeError):
        return resp.text[:300]


def member_user_id(member):
    """Get the user id from a set member: from its /users/ link, else its id."""
    path = urlsplit(member.get("link") or "").path
    if "/users/" in path:
        user_id = unquote(path.split("/users/", 1)[1].strip("/"))
        if user_id:
            return user_id
    if member.get("id"):
        return member["id"]
    raise AlmaError(f"No user id in set member: {member}")


def same_id(a, b):
    return (a or "").strip().lower() == (b or "").strip().lower()


def is_proxy_for(user, target_id):
    return any(same_id(p.get("primary_id"), target_id)
               for p in user.get("proxy_for_user") or [])


def build_update(user, target_id, remove=False):
    updated = copy.deepcopy(user)
    updated.pop("user_role", None)
    proxies = [
        {"primary_id": p["primary_id"], "proxy_type": p.get("proxy_type") or PROXY_TYPE}
        for p in user.get("proxy_for_user") or []
        if not (remove and same_id(p.get("primary_id"), target_id))
    ]
    if not remove:
        proxies.append({"primary_id": target_id, "proxy_type": PROXY_TYPE})
    updated["proxy_for_user"] = proxies
    return updated


def normalized(value):
    """Make lists order-independent so before/after records can be compared."""
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((normalized(v) for v in value),
                      key=lambda v: json.dumps(v, sort_keys=True))
    return value


def changed_fields(before, after):
    return sorted(
        k for k in (before.keys() | after.keys()) - IGNORE_IN_CHECK
        if normalized(before.get(k)) != normalized(after.get(k)))


def save_backup(backup_dir, user):
    backup_dir.mkdir(parents=True, exist_ok=True)
    name = re.sub(r"[^A-Za-z0-9._@-]", "_", user["primary_id"])
    (backup_dir / f"{name}.json").write_text(
        json.dumps(user, indent=2, ensure_ascii=False), encoding="utf-8")


def process_member(alma, user_id, target_id, apply, backup_dir, remove=False):
    """Handle one user. Returns (primary_id, status, message)."""
    user = alma.get_user(user_id)
    primary_id = user["primary_id"]

    if same_id(primary_id, target_id):
        return primary_id, "skipped", "is the proxy-for user; can't be their own proxy"
    if remove and not is_proxy_for(user, target_id):
        return primary_id, "skipped", "not a proxy for this user"
    if not remove and is_proxy_for(user, target_id):
        return primary_id, "skipped", "already a proxy"

    # Other proxy relationships this user has, which must survive the update.
    others = [p["primary_id"] for p in user.get("proxy_for_user") or []
              if not same_id(p.get("primary_id"), target_id)]
    note = f" (keeping existing: {', '.join(others)})" if others else ""
    if not apply:
        return primary_id, "would update", note.strip()

    save_backup(backup_dir, user)
    alma.put_user(primary_id, build_update(user, target_id, remove))

    # Re-read the record rather than trusting the PUT response.
    after = alma.get_user(primary_id)
    if remove and is_proxy_for(after, target_id):
        raise AlmaError("PUT succeeded but the proxy is still on the record")
    if not remove and not is_proxy_for(after, target_id):
        raise AlmaError("PUT succeeded but the proxy isn't on the record")
    lost = [p for p in others if not is_proxy_for(after, p)]
    if lost:
        raise AlmaError(f"other proxy entries were lost: {', '.join(lost)}")
    changed = changed_fields(user, after)
    if changed:
        return primary_id, "updated, CHECK", \
            f"other fields also changed: {', '.join(changed)}{note}"
    return primary_id, "updated", note.strip()


def parse_args():
    p = argparse.ArgumentParser(
        description="Make every user in an Alma set a proxy for one user "
                    "(or remove that proxy relationship with --remove).")
    p.add_argument("--set-id", required=True, help="Alma set ID (a set of users)")
    p.add_argument("--proxy-for", required=True, metavar="USER_ID",
                   help="user the set members will be proxies for")
    p.add_argument("--api-key", default=os.environ.get("ALMA_API_KEY"),
                   help="defaults to the ALMA_API_KEY environment variable")
    p.add_argument("--remove", action="store_true",
                   help="remove the proxy relationship instead of adding it")
    p.add_argument("--apply", action="store_true",
                   help="write changes to Alma (default is a dry run)")
    p.add_argument("--log", type=Path,
                   help="results CSV path (default: proxy_results_<set id>_<timestamp>.csv)")
    p.add_argument("--limit", type=int, metavar="N",
                   help="only process the first N set members (for testing)")
    p.add_argument("--backup-dir", type=Path, help="default: backups/<set id>_<timestamp>")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    args = p.parse_args()
    if not args.api_key:
        p.error("provide --api-key or set ALMA_API_KEY")
    if args.limit is not None and args.limit < 1:
        p.error("--limit must be at least 1")
    return args


def main():
    args = parse_args()
    alma = Alma(args.api_key, args.base_url)
    set_name = re.sub(r"[^A-Za-z0-9_-]", "_", args.set_id)
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    backup_dir = args.backup_dir or Path("backups") / f"{set_name}_{stamp}"
    log_path = args.log or Path(f"proxy_results_{set_name}_{stamp}.csv")
    action = "remove" if args.remove else "add"

    try:
        # Check both inputs before touching anyone.
        target = alma.get_user(args.proxy_for)
        target_id = target["primary_id"]
        alma_set = alma.get_set(args.set_id)
        content = (alma_set.get("content") or {}).get("value")
        if content != "USER":
            raise AlmaError(f"Set {args.set_id} contains {content}, not USER")
        members = alma.get_set_members(args.set_id)
    except AlmaError as e:
        sys.exit(f"ERROR: {e}")

    print(f"Set:       {alma_set.get('name')} ({len(members)} members)")
    print(f"Proxy for: {target.get('full_name') or ''} ({target_id})")
    print(f"Action:    {action.upper()} proxy relationship")
    print(f"Mode:      {'APPLY' if args.apply else 'dry run (use --apply to write changes)'}\n")

    if args.limit is not None:
        members = members[:args.limit]

    counts = {}
    with open(log_path, "w", newline="", encoding="utf-8") as logf:
        log = csv.writer(logf)
        log.writerow(["user_id", "proxy_for", "action", "mode", "status", "detail"])
        for i, member in enumerate(members, 1):
            user_id = "?"
            try:
                user_id = member_user_id(member)
                user_id, status, message = process_member(
                    alma, user_id, target_id, args.apply, backup_dir, args.remove)
            except (AlmaError, KeyError) as e:
                status, message = "FAILED", str(e)
            counts[status] = counts.get(status, 0) + 1
            log.writerow([user_id, target_id, action,
                          "apply" if args.apply else "dry run", status, message])
            logf.flush()
            print(f"[{i}/{len(members)}] {user_id}: {status}{' - ' + message if message else ''}",
                  flush=True)

    print("\nSummary: " + (", ".join(f"{n} {s}" for s, n in counts.items()) or "set is empty"))
    print(f"Results log: {log_path}")
    if args.apply and backup_dir.exists():
        print(f"Original records saved in {backup_dir}")
    if "FAILED" in counts:
        sys.exit(1)


if __name__ == "__main__":
    main()
