# selectel-vm-watchdog

A small Docker service that keeps Selectel cloud VMs running.
Every `CHECK_INTERVAL` seconds it checks each VM and brings it back when it goes down:

| VM status | Action |
|---|---|
| `ACTIVE` | nothing |
| preempted (`EXPIRED` in the panel) | `unshelve` (same as **Resume** in the panel) |
| `SHUTOFF` (stopped manually) | `start`, only for VMs marked with `:shutoff` |
| anything else (`BUILD`, `ERROR`, …) | log only |

- Multiple Selectel accounts and multiple VMs per account.
- The VM region is discovered automatically.
- Failed starts (e.g. no free resources for a preemptible VM) are retried with a doubling pause, up to 30 minutes.
- Logs go to `./logs/watchdog.log` (rotated at 10 MB, 5 files kept) and to `docker compose logs`.

## Setup

### 1. Create a service user in Selectel

In the Selectel control panel, create a service user with access to the project that holds your VMs.
Note the user name, password, account number, project name and the UUIDs of the VMs.

### 2. Configure

```bash
cp .env_example .env
```

Fill in `.env`:

```env
CHECK_INTERVAL=30
START_COOLDOWN=300

ACCOUNTS=main

MAIN_USERNAME=watchdog
MAIN_PASSWORD=secret
MAIN_ACCOUNT_ID=123456
MAIN_PROJECT=my-project
MAIN_SERVERS=11111111-1111-1111-1111-111111111111,22222222-2222-2222-2222-222222222222:shutoff
```

| Variable | Meaning |
|---|---|
| `CHECK_INTERVAL` | seconds between checks (default 30) |
| `START_COOLDOWN` | seconds before retrying the same VM, doubles on each attempt up to 30 min (default 300) |
| `ACCOUNTS` | comma-separated account names; each name is the prefix of its variables |
| `<NAME>_USERNAME`, `<NAME>_PASSWORD` | service user credentials |
| `<NAME>_ACCOUNT_ID` | Selectel account number |
| `<NAME>_PROJECT` | project name or project ID |
| `<NAME>_SERVERS` | comma-separated VM UUIDs; add `:shutoff` to also start a VM after a manual shutdown |

To add another account, append its name to `ACCOUNTS` (`ACCOUNTS=main,client2`) and add the `CLIENT2_*` variables.

### 3. Run

Run it on a host outside the VMs it watches.

```bash
docker compose up -d
```

Or pull the prebuilt image instead of building:

```bash
docker compose pull && docker compose up -d
```

### 4. Check

```bash
tail -f logs/watchdog.log
```

A healthy start looks like:

```
start: 1 account(s), 1 VM(s), interval 30s, cooldown 300s
main | 54d1180d-... | found in region ru-9
main | 54d1180d-... | ACTIVE | status changed, was None
```

## Tests

```bash
docker compose run --rm --no-deps watchdog python -m unittest
```

## Notes

- With a **local** boot disk, a preempted VM is recreated from its image on resume and the disk data is lost. Use a network boot disk if the data matters.
- Log timestamps are in UTC.
