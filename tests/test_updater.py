"""0.10: the bridge updates itself once a day, only to a commit whose CI passed, and says so after restarting."""
import json, subprocess, time, unittest
from unittest import mock

try:
    from test_bridge import OWNER, FakeBot, Harness
except ImportError:
    from tests.test_bridge import OWNER, FakeBot, Harness

SHA = "abc1234def5678" + "0" * 26


def github(version="99.1.0", ci=("success", "success")):
    def get(url):
        if url.endswith("/commits/main"):
            return json.dumps({"sha": SHA})
        if "/check-runs" in url:
            return json.dumps({"check_runs": [{"status": "completed" if c else "in_progress", "conclusion": c} for c in ci]})
        if url.endswith("aict/__init__.py"):
            assert SHA in url                      # the version is read from the very commit that is installed
            return f'"""x"""\n__version__ = "{version}"\n'
        raise OSError("unexpected " + url)
    return get


class UpdaterTest(Harness):
    def setUp(self):
        super().setUp()
        self.br = self.B.Bridge(self.cfg(), verbose=False)
        self.runs, self.restarts = [], []
        u = self.br.updater
        u.run = lambda cmd, **kw: self.runs.append(cmd) or subprocess.CompletedProcess(cmd, self.rc, "", "boom")
        u.restart = lambda: self.restarts.append(1)
        self.rc = 0
        self.p = mock.patch("aict.updater.installed_copy", return_value=True)
        self.p.start()
        self.addCleanup(self.p.stop)

    def acc(self):
        from aict import access
        return access

    def test_installs_the_tested_commit_restarts_and_tells_the_owner(self):
        from aict import updater
        self.br.updater.get = github()
        self.assertEqual(self.br.updater.check(), "99.1.0")
        self.assertTrue(self.runs[0][-1].endswith("@" + SHA))
        self.assertEqual(self.restarts, [1])
        self.assertIsNone(self.br.updater.check())                      # once a day
        self.assertEqual(len(self.runs), 1)
        with mock.patch.object(updater, "__version__", "99.1.0"):
            self.br.updater.announce()
            self.br.updater.announce()
        dm = [s["text"] for s in FakeBot.sent if s["chat"] == OWNER and "updated itself" in s["text"]]
        self.assertEqual(len(dm), 1)
        self.assertIn("99.1.0", dm[0])

    def test_nothing_while_ci_runs_or_fails_or_not_newer(self):
        for get in (github(ci=("success", None)), github(ci=("success", "failure")), github(version="0.0.1"),
                    github(ci=())):
            self.acc().kv_set("update_check", 0)
            self.br.updater.get = get
            self.assertIsNone(self.br.updater.check())
        self.assertEqual(self.runs, [])
        self.br.updater.get = github(ci=("success", None))
        self.acc().kv_set("update_check", 0)
        self.br.updater.check()
        self.assertEqual(self.acc().kv_get("update_retry"), 3600)             # pending CI: look again in an hour

    def test_failed_install_is_reported_once_and_not_retried(self):
        self.rc = 1
        self.br.updater.get = github()
        self.assertIsNone(self.br.updater.check())
        self.acc().kv_set("update_check", 0)
        self.br.updater.check()
        self.assertEqual(len(self.runs), 1)
        self.assertEqual(self.restarts, [])
        self.assertEqual(len([s for s in FakeBot.sent if s["chat"] == OWNER and "could not update" in s["text"]]), 1)

    def test_offline_and_switched_off(self):
        def offline(url):
            raise OSError("no network")
        self.br.updater.get = offline
        self.assertIsNone(self.br.updater.check())
        self.assertEqual(self.acc().kv_get("update_retry"), 3600)
        self.acc().kv_set("update_check", 0)
        self.br.cfg["auto_update"] = False
        self.br.updater.get = github()
        self.assertIsNone(self.br.updater.check())
        self.assertEqual(self.runs, [])

    def test_source_checkout_never_updates(self):
        self.p.stop()
        from aict import updater
        self.assertFalse(updater.installed_copy())
        self.p.start()


if __name__ == "__main__":
    unittest.main()
