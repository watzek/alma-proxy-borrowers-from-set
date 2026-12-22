# alma-proxy-borrowers-from-set
In Alma, for a set of users, designates set members as proxy borrowers for a specific user




pip install requests


### 1. Dry run: shows what would change, writes nothing
python alma_set_proxies.py --set-id SET_ID --proxy-for USER_ID --api-key myApiKey

### 2. Update one user, then check that record in Alma
python alma_set_proxies.py --set-id SET_ID --proxy-for USER_ID --apply --limit 1 --api-key myApiKey

### 3. Update the whole set
python alma_set_proxies.py --set-id SET_ID --proxy-for USER_ID --apply --api-key myApiKey
