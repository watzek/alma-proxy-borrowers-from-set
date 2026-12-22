# alma-proxy-borrowers-from-set
In Alma, for a set of users, designates set members as proxy borrowers for a specific user




pip install requests
export ALMA_API_KEY=...     # or pass --api-key

# 1. Dry run: shows what would change, writes nothing
python alma_set_proxies.py --set-id SET_ID --proxy-for USER_ID

# 2. Update one user, then check that record in Alma
python alma_set_proxies.py --set-id SET_ID --proxy-for USER_ID --apply --limit 1

# 3. Update the whole set
python alma_set_proxies.py --set-id SET_ID --proxy-for USER_ID --apply
