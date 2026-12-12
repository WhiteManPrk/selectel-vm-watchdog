"""Selectel VM watchdog: brings back preempted (and, optionally, manually stopped) VMs."""
import logging
import os
import re
import signal
import sys
import time
from logging.handlers import RotatingFileHandler

from keystoneauth1 import session
from keystoneauth1.identity import v3

AUTH_URL = "https://cloud.api.selcloud.ru/identity/v3"
MAX_DELAY = 1800  # upper bound for the pause between start attempts, seconds
# shortcut: the API status of a preempted VM is unverified (panel shows EXPIRED); confirm on the first real preemption
UNSHELVE_STATUSES = {"EXPIRED", "SHELVED", "SHELVED_OFFLOADED"}
ACCOUNT_KEYS = ("USERNAME", "PASSWORD", "ACCOUNT_ID", "PROJECT", "SERVERS")

log = logging.getLogger("watchdog")


def parse_servers(value):
    """'uuid1,uuid2:shutoff' -> {'uuid1': False, 'uuid2': True}"""
    servers = {}
    for item in filter(None, (x.strip() for x in value.split(","))):
        sid, _, flag = item.partition(":")
        if flag not in ("", "shutoff"):
            raise ValueError(f"unknown suffix ':{flag}' for {sid}")
        servers[sid] = flag == "shutoff"
    return servers


def load_config(env):
    names = [n.strip() for n in env.get("ACCOUNTS", "").split(",") if n.strip()]
    if not names:
        raise ValueError("ACCOUNTS is empty")
    accounts = []
    for name in names:
        p = name.upper() + "_"
        missing = [p + k for k in ACCOUNT_KEYS if not env.get(p + k)]
        if missing:
            raise ValueError(f"account {name}: missing {', '.join(missing)}")
        servers = parse_servers(env[p + "SERVERS"])
        if not servers:
            raise ValueError(f"account {name}: {p}SERVERS is empty")
        accounts.append({
            "name": name,
            "username": env[p + "USERNAME"],
            "password": env[p + "PASSWORD"],
            "account_id": env[p + "ACCOUNT_ID"],
            "project": env[p + "PROJECT"],
            "servers": servers,
        })
    return int(env.get("CHECK_INTERVAL", 30)), int(env.get("START_COOLDOWN", 300)), accounts


def project_scope(project, account_id):
    """PROJECT is either a project ID (32 hex chars) or its name from the Selectel panel."""
    if re.fullmatch(r"[0-9a-f]{32}", project):
        return {"project_id": project}
    return {"project_name": project, "project_domain_name": account_id}


def decide(status, allow_shutoff):
    """Nova action needed for this status, or None."""
    if status in UNSHELVE_STATUSES:
        return "unshelve"
    if status == "SHUTOFF" and allow_shutoff:
        return "os-start"
    return None


class SelectelApi:
    """Nova API of one account. Each VM's region is discovered once and cached."""

    def __init__(self, acc):
        auth = v3.Password(
            auth_url=AUTH_URL,
            username=acc["username"],
            password=acc["password"],
            user_domain_name=acc["account_id"],
            **project_scope(acc["project"], acc["account_id"]),
        )
        self.name = acc["name"]
        self.sess = session.Session(auth=auth, timeout=30)
        self.region = {}  # server_id -> region

    def _req(self, method, region, path, **kw):
        return self.sess.request(
            path, method, raise_exc=False,
            endpoint_filter={"service_type": "compute", "interface": "public", "region_name": region}, **kw)

    def regions(self):
        eps = self.sess.auth.get_access(self.sess).service_catalog.get_endpoints(
            service_type="compute", interface="public")
        return sorted({e.get("region_id") or e.get("region") for e in eps.get("compute", [])})

    def status(self, sid):
        if sid not in self.region:
            regions = self.regions()
            for r in regions:
                resp = self._req("GET", r, f"/servers/{sid}")
                if resp.status_code == 404:
                    continue
                _check(resp)
                self.region[sid] = r
                log.info("%s | %s | found in region %s", self.name, sid, r)
                return resp.json()["server"]["status"]
            raise LookupError(f"VM not found in any region {regions}")
        resp = self._req("GET", self.region[sid], f"/servers/{sid}")
        if resp.status_code == 404:
            del self.region[sid]  # moved or deleted: search again on the next cycle
            raise LookupError("VM disappeared from its region, will search again on the next cycle")
        _check(resp)
        return resp.json()["server"]["status"]

    def action(self, sid, action):
        _check(self._req("POST", self.region[sid], f"/servers/{sid}/action", json={action: None}))


def _check(resp):
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")


class Watchdog:
    def __init__(self, cooldown):
        self.cooldown = cooldown
        self.state = {}  # (account, sid) -> {"status", "next_try", "delay"}

    def check(self, acc_name, sid, allow_shutoff, api, now):
        st = self.state.setdefault((acc_name, sid), {"status": None, "next_try": 0, "delay": self.cooldown})
        status = api.status(sid)
        action = decide(status, allow_shutoff)
        if status != st["status"]:
            note = "" if action or status != "SHUTOFF" else " (no :shutoff, leaving it)"
            log.info("%s | %s | %s | status changed, was %s%s", acc_name, sid, status, st["status"], note)
            st["status"] = status
        if status == "ACTIVE":
            st["delay"] = self.cooldown
            return
        if not action or now < st["next_try"]:
            return
        # the pause doubles on every attempt: both on API errors and when the VM fails to come up
        st["next_try"] = now + st["delay"]
        wait = st["delay"]
        st["delay"] = min(st["delay"] * 2, MAX_DELAY)
        log.warning("%s | %s | %s | sending %s, next attempt in %ss at the earliest",
                    acc_name, sid, status, action, wait)
        api.action(sid, action)


def setup_logging():
    fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    os.makedirs("logs", exist_ok=True)
    for h in (RotatingFileHandler("logs/watchdog.log", maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"),
              logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # as PID 1 in a container, SIGTERM is ignored otherwise
    setup_logging()
    try:
        interval, cooldown, accounts = load_config(os.environ)
    except ValueError as e:
        log.error("config: %s", e)
        sys.exit(1)
    apis = {a["name"]: SelectelApi(a) for a in accounts}
    wd = Watchdog(cooldown)
    log.info("start: %d account(s), %d VM(s), interval %ss, cooldown %ss",
             len(accounts), sum(len(a["servers"]) for a in accounts), interval, cooldown)
    while True:
        for acc in accounts:
            for sid, allow_shutoff in acc["servers"].items():
                try:
                    wd.check(acc["name"], sid, allow_shutoff, apis[acc["name"]], time.monotonic())
                except Exception as e:  # one VM or account failing must not stop the others
                    log.error("%s | %s | error: %s", acc["name"], sid, e)
        time.sleep(interval)


if __name__ == "__main__":
    main()
