import logging
import unittest

logging.disable(logging.CRITICAL)

from watchdog import MAX_DELAY, SelectelApi, Watchdog, decide, load_config, parse_servers, project_scope

ENV = {
    "ACCOUNTS": "main, client2",
    "MAIN_USERNAME": "u", "MAIN_PASSWORD": "p#1", "MAIN_ACCOUNT_ID": "1", "MAIN_PROJECT": "pr",
    "MAIN_SERVERS": "a, b:shutoff",
    "CLIENT2_USERNAME": "u2", "CLIENT2_PASSWORD": "p2", "CLIENT2_ACCOUNT_ID": "2", "CLIENT2_PROJECT": "pr2",
    "CLIENT2_SERVERS": "c",
}


class FakeApi:
    def __init__(self, status, fail=False):
        self.st, self.fail, self.calls = status, fail, []

    def status(self, sid):
        return self.st

    def action(self, sid, action):
        self.calls.append(action)
        if self.fail:
            raise RuntimeError("HTTP 409: no resources")


class ConfigTest(unittest.TestCase):
    def test_parse_servers(self):
        self.assertEqual(parse_servers("a, b:shutoff,"), {"a": False, "b": True})
        with self.assertRaises(ValueError):
            parse_servers("a:start")

    def test_load_config(self):
        interval, cooldown, accs = load_config(ENV)
        self.assertEqual((interval, cooldown), (30, 300))
        self.assertEqual([a["name"] for a in accs], ["main", "client2"])
        self.assertEqual(accs[0]["servers"], {"a": False, "b": True})
        self.assertEqual(accs[0]["password"], "p#1")

    def test_missing_var(self):
        env = dict(ENV)
        del env["CLIENT2_PROJECT"]
        with self.assertRaisesRegex(ValueError, "CLIENT2_PROJECT"):
            load_config(env)
        with self.assertRaises(ValueError):
            load_config({})


    def test_project_scope(self):
        self.assertEqual(project_scope("0123456789abcdef0123456789abcdef", "1"),
                         {"project_id": "0123456789abcdef0123456789abcdef"})
        self.assertEqual(project_scope("Gidra", "794293"),
                         {"project_name": "Gidra", "project_domain_name": "794293"})


class DecideTest(unittest.TestCase):
    def test_matrix(self):
        for st in ("EXPIRED", "SHELVED", "SHELVED_OFFLOADED"):
            self.assertEqual(decide(st, False), "unshelve")
        self.assertEqual(decide("SHUTOFF", True), "os-start")
        self.assertIsNone(decide("SHUTOFF", False))
        for st in ("ACTIVE", "BUILD", "REBOOT", "ERROR"):
            self.assertIsNone(decide(st, True))


class WatchdogTest(unittest.TestCase):
    def test_backoff_and_reset(self):
        wd, api = Watchdog(100), FakeApi("SHELVED_OFFLOADED")
        wd.check("m", "a", False, api, 0)
        wd.check("m", "a", False, api, 50)        # still in the pause
        self.assertEqual(api.calls, ["unshelve"])
        wd.check("m", "a", False, api, 100)       # pause over, the next one is now 200
        wd.check("m", "a", False, api, 250)
        wd.check("m", "a", False, api, 300)
        self.assertEqual(len(api.calls), 3)
        api.st = "ACTIVE"
        wd.check("m", "a", False, api, 1000)
        self.assertEqual(wd.state[("m", "a")]["delay"], 100)

    def test_delay_capped(self):
        wd, api = Watchdog(1000), FakeApi("EXPIRED")
        for t in range(0, 100000, 1000):
            wd.check("m", "a", False, api, t)
        self.assertEqual(wd.state[("m", "a")]["delay"], MAX_DELAY)

    def test_shutoff_flag(self):
        wd, api = Watchdog(100), FakeApi("SHUTOFF")
        wd.check("m", "a", False, api, 0)
        self.assertEqual(api.calls, [])
        wd.check("m", "b", True, api, 0)
        self.assertEqual(api.calls, ["os-start"])

    def test_action_error_still_backs_off(self):
        wd, api = Watchdog(100), FakeApi("EXPIRED", fail=True)
        with self.assertRaises(RuntimeError):
            wd.check("m", "a", False, api, 0)
        wd.check("m", "a", False, api, 10)
        self.assertEqual(len(api.calls), 1)


class Resp:
    def __init__(self, code, status=None):
        self.status_code, self.text = code, ""
        self._json = {"server": {"status": status}}

    def json(self):
        return self._json


class RegionTest(unittest.TestCase):
    def make(self, where):
        api = SelectelApi.__new__(SelectelApi)
        api.name, api.region, api.seen = "m", {}, []
        api.regions = lambda: ["ru-1", "ru-3", "ru-7"]

        def req(method, region, path, **kw):
            api.seen.append(region)
            return Resp(200, "ACTIVE") if region == where else Resp(404)
        api._req = req
        return api

    def test_found_and_cached(self):
        api = self.make("ru-3")
        self.assertEqual(api.status("x"), "ACTIVE")
        self.assertEqual(api.region, {"x": "ru-3"})
        api.status("x")
        self.assertEqual(api.seen, ["ru-1", "ru-3", "ru-3"])

    def test_not_found(self):
        with self.assertRaises(LookupError):
            self.make("nowhere").status("x")


if __name__ == "__main__":
    unittest.main()
