#!/usr/bin/env python3
"""
Add proxy relationships to Alma from a CSV export of the library proxy form.

For each row, the "Proxy email" user becomes a proxy for the "Email" user.
Users are looked up by the part of their @lclark.edu address before the @.

Usage:
    export ALMA_API_KEY=...            # or pass --api-key
    python alma_csv_proxies.py csv/proxies.csv                      # dry run
    python alma_csv_proxies.py csv/proxies.csv --apply --limit 1
    python alma_csv_proxies.py csv/proxies.csv --apply

Notes:
  * Nothing is written to Alma unless --apply is given.
  * Rows whose "Expiration date" has passed are skipped unless
    --include-expired is given.
  * Rows that can't be used (non-LC address, someone listed as their own
    proxy, ...) are listed for manual follow-up.
  * A user is only updated if the Alma record found has the CSV's email address
    or last name, in case an email prefix belongs to somebody else in Alma.
  * Existing proxies are kept, original records are backed up, and re-running
    is safe, as in alma_set_proxies.py. Keep both files in the same folder.

Requires: pip install requests
"""

import argparse
import csv
import os
import re
import sys
from datetime import date, datetime
from email.utils import parseaddr
from pathlib import Path

from alma_set_proxies import (
    DEFAULT_BASE_URL, Alma, AlmaError, build_update, changed_fields,
    is_proxy_for, same_id, save_backup)

EMAIL_DOMAIN = "lclark.edu"
COLUMNS = ["name", "email", "proxy", "proxy email", "expiration date"]


class RowError(Exception):
    """A row that needs a person to look at it."""


def clean_email(raw):
    """Return a lowercase address from 'a@b.edu' or 'Name <a@b.edu>'."""
    raw = raw.strip()
    bracketed = re.search(r"<([^<>]+)>", raw)
    address = bracketed.group(1) if bracketed else raw
    # Tidy typos in the domain only, e.g. "lclark,.edu".
    local, at, domain = address.strip().lower().rpartition("@")
    domain = re.sub(r"\.+", ".", re.sub(r"[,\s]", "", domain))
    if not at or parseaddr(f"{local}@{domain}")[1] != f"{local}@{domain}":
        raise RowError(f"can't read email address '{raw}'")
    if domain != EMAIL_DOMAIN:
        raise RowError(f"{local}@{domain} is not an @{EMAIL_DOMAIN} address")
    return f"{local}@{domain}"


def parse_date(raw):
    try:
        return datetime.strptime(raw.strip(), "%m/%d/%Y").date()
    except ValueError:
        raise RowError(f"can't read expiration date '{raw}'") from None


def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = [h.strip().lower() for h in next(reader, [])]
        missing = [c for c in COLUMNS if c not in header]
        if missing:
            sys.exit(f"ERROR: {path} has no column named: {', '.join(missing)}")
        index = {c: header.index(c) for c in COLUMNS}
        for values in reader:
            if any(v.strip() for v in values):
                values += [""] * (len(header) - len(values))
                yield reader.line_num, {c: values[i].strip() for c, i in index.items()}


def plan(path, include_expired):
    """Sort rows into (to do, expired, needs attention)."""
    todo, expired, problems = {}, [], []
    for line, row in read_rows(path):
        label = f"line {line}: {row['proxy']} for {row['name']}"
        try:
            # Expiry first: no need to chase bad addresses on expired rows.
            expires = parse_date(row["expiration date"])
            if expires < date.today() and not include_expired:
                expired.append(f"{label} (expired {expires})")
                continue
            proxy, sponsor = clean_email(row["proxy email"]), clean_email(row["email"])
            if proxy == sponsor:
                raise RowError(f"both email columns are {proxy}")
        except RowError as e:
            problems.append(f"{label} - {e}")
            continue
        # The same pair can be submitted more than once; do it once.
        todo.setdefault((proxy, sponsor), row)
    return todo, expired, problems


def words(text):
    return re.findall(r"\w+", (text or "").lower())


def find_user(alma, email, csv_name):
    """Look up a user by email prefix and check it's the person in the CSV."""
    user = alma.get_user(email.split("@")[0])
    addresses = {(e.get("email_address") or "").strip().lower()
                 for e in (user.get("contact_info") or {}).get("email") or []}
    alma_names = words(user.get("last_name")) + words(user.get("pref_last_name"))
    last_name = words(csv_name)[-1:]
    if email not in addresses and not (last_name and last_name[0] in alma_names):
        raise AlmaError(
            f"{email} found {user.get('full_name')} ({user['primary_id']}), but neither "
            f"the email nor the last name matches '{csv_name}'; not updated")
    return user


def add_proxy(alma, row, proxy_email, sponsor_email, apply, backup_dir):
    """Handle one pair. Returns (status, message)."""
    sponsor = find_user(alma, sponsor_email, row["name"])
    user = find_user(alma, proxy_email, row["proxy"])
    user_id, sponsor_id = user["primary_id"], sponsor["primary_id"]
    who = f"{user.get('full_name')} ({user_id}) for {sponsor.get('full_name')} ({sponsor_id})"

    if same_id(user_id, sponsor_id):
        raise AlmaError(f"both addresses belong to the same Alma user ({user_id})")
    if is_proxy_for(user, sponsor_id):
        return "skipped", f"{who}: already a proxy"
    if not apply:
        return "would update", who

    # Someone can be a proxy for several people. Keep only their first backup,
    # which is the record as it was before this run.
    backup_name = re.sub(r"[^A-Za-z0-9._@-]", "_", user_id) + ".json"
    if not (backup_dir / backup_name).exists():
        save_backup(backup_dir, user)
    alma.put_user(user_id, build_update(user, sponsor_id))

    after = alma.get_user(user_id)
    if not is_proxy_for(after, sponsor_id):
        raise AlmaError(f"{who}: PUT succeeded but the proxy isn't on the record")
    lost = [p["primary_id"] for p in user.get("proxy_for_user") or []
            if not is_proxy_for(after, p["primary_id"])]
    if lost:
        raise AlmaError(f"{who}: existing proxy entries were lost: {', '.join(lost)}")
    changed = changed_fields(user, after)
    if changed:
        return "updated, CHECK", f"{who}: other fields also changed: {', '.join(changed)}"
    return "updated", who


def print_list(title, lines):
    if lines:
        print(f"{title} ({len(lines)}):")
        for line in lines:
            print(f"  {line}")
        print()


def parse_args():
    p = argparse.ArgumentParser(description="Add proxies to Alma from a proxy form CSV.")
    p.add_argument("csv_file", type=Path)
    p.add_argument("--api-key", default=os.environ.get("ALMA_API_KEY"),
                   help="defaults to the ALMA_API_KEY environment variable")
    p.add_argument("--apply", action="store_true",
                   help="write changes to Alma (default is a dry run)")
    p.add_argument("--include-expired", action="store_true",
                   help="also add proxies whose expiration date has passed")
    p.add_argument("--limit", type=int, metavar="N",
                   help="only process the first N usable entries (for testing)")
    p.add_argument("--backup-dir", type=Path, help="default: backups/csv_<timestamp>")
    p.add_argument("--base-url", default=DEFAULT_BASE_URL)
    args = p.parse_args()
    if not args.api_key:
        p.error("provide --api-key or set ALMA_API_KEY")
    if args.limit is not None and args.limit < 1:
        p.error("--limit must be at least 1")
    if not args.csv_file.is_file():
        p.error(f"no such file: {args.csv_file}")
    return args


def main():
    args = parse_args()
    alma = Alma(args.api_key, args.base_url)
    backup_dir = args.backup_dir or Path("backups") / f"csv_{datetime.now():%Y%m%d-%H%M%S}"

    todo, expired, problems = plan(args.csv_file, args.include_expired)
    print(f"Mode: {'APPLY' if args.apply else 'dry run (use --apply to write changes)'}\n")
    print_list("Skipped, expired", expired)
    print_list("NEEDS ATTENTION, not processed", problems)

    entries = list(todo.items())[:args.limit]
    counts = {}
    for i, ((proxy_email, sponsor_email), row) in enumerate(entries, 1):
        try:
            status, message = add_proxy(
                alma, row, proxy_email, sponsor_email, args.apply, backup_dir)
        except (AlmaError, KeyError) as e:
            status = "FAILED"
            message = f"{row['proxy']} for {row['name']}: {e}"
        counts[status] = counts.get(status, 0) + 1
        print(f"[{i}/{len(entries)}] {status} - {message}", flush=True)

    print("\nSummary: " + (", ".join(f"{n} {s}" for s, n in counts.items()) or "nothing to do")
          + f"; {len(expired)} expired rows, {len(problems)} rows need attention")
    if args.apply and backup_dir.exists():
        print(f"Original records saved in {backup_dir}")
    if "FAILED" in counts:
        sys.exit(1)


if __name__ == "__main__":
    main()
