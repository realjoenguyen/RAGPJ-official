# Excluded Tasks

Tasks excluded from evaluation runs because external websites block automated access
(Cloudflare bot detection, CAPTCHAs, etc.) even through residential proxies.

Task IDs are listed in `excluded_tasks.txt` (read by `run_multienv_gta1.py`).

## Google Drive Tasks (8 tasks)

Excluded automatically via `--ignore_googledrive` flag (default: True).
Google OAuth login always returns 403 from VM environments.

| Task ID | Domain | Reason |
|---------|--------|--------|
| `0c825995-5b70-4526-b663-113f4c999dd2` | multi_apps | Google Drive integration |
| `22a4636f-8179-4357-8e87-d1743ece1f81` | multi_apps | Google Drive integration |
| `46407397-a7d5-4c6b-92c6-dbe038b1457b` | multi_apps | Google Drive integration |
| `4e9f0faf-2ecc-4ae8-a804-28c9a75d1ddc` | multi_apps | Google Drive integration |
| `78aed49a-a710-4321-a793-b611a7c5b56b` | multi_apps | Google Drive integration |
| `897e3b53-5d4d-444b-85cb-2cdc8a97d903` | multi_apps | Google Drive integration |
| `a0b9dc9c-fc07-4a88-8c5d-5e3ecad91bcb` | multi_apps | Google Drive integration |
| `b52b40a5-ad70-4c53-b5b0-5650a8387052` | multi_apps | Google Drive integration |

## Akamai-blocked Tasks (2 tasks)

Real Chrome inside the VM, going through the proxy stack (`_proxy_setup` +
tinyproxy + a residential proxy pool), gets "Access Denied" from these sites,
and neither task ever succeeded in our runs. Re-enable them if your proxy
provider is not blocked.

| Task ID | Domain | Block type |
|---------|--------|------------|
| `2888b4e6-5b47-4b57-8bf5-c73827890774` | chrome | macys.com — Akamai "Access Denied" |
| `cabb3bae-cccb-41bd-9f5d-0f3a9fecd825` | chrome | kohls.com — Akamai "Access Denied" |

**Re-tested and KEPT runnable** (curl/standalone-Playwright reported false 403s,
but real Chrome through the proxy stack loads them fine):
- `06fe7178-4491-4589-810f-2e2bc9502122` — tripadvisor multi-tab
- `b7895e80-f4d1-4648-bee0-4eb45a6f1fa8` — tripadvisor
- `82279c77-8fc6-46f6-9622-3ba96f61b477` — cars.com

