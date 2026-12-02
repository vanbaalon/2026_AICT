"""0.11: guided setup — each step is diagnosed, the fix is shown, Enter re-checks, the step advances when it passes."""
import io, unittest
from contextlib import redirect_stdout

from aict import diagnose as D


class GateTest(unittest.TestCase):
    def run_gate(self, results, answers, **kw):
        res, ans, asked = iter(results), iter(answers), []

        def ask(prompt):
            asked.append(prompt)
            return next(ans)
        with redirect_stdout(io.StringIO()) as out:
            c = D.gate("x", lambda: next(res), ask=ask, **kw)
        return c, asked, out.getvalue()

    def test_retries_until_it_passes(self):
        bad = D.Check(D.FAIL, "Admin", "not an admin", ["Group → Administrators → add the bot"])
        c, asked, out = self.run_gate([bad, bad, D.Check(D.OK, "Admin", "admin")], ["", "s"])
        self.assertTrue(c.ok)
        self.assertEqual(len(asked), 2)                       # 's' is not accepted for a failing, required step
        self.assertNotIn("s to skip", asked[0])
        self.assertIn("→ Group → Administrators", out)
        self.assertIn("✓ admin", out)

    def test_warnings_and_optional_steps_can_be_skipped(self):
        warn = D.Check(D.WARN, "Topics", "off", ["Edit → Topics → on"])
        c, asked, out = self.run_gate([warn], ["s"])
        self.assertFalse(c.ok)
        self.assertIn("s to skip", asked[0])
        self.assertIn("skipped", out)

    def test_q_stops_and_says_how_to_resume(self):
        bad = D.Check(D.FAIL, "Bot", "no", [])
        with self.assertRaises(D.Stop) as e:
            self.run_gate([bad], ["q"])
        self.assertIn("aict init", str(e.exception))


class ReportTest(unittest.TestCase):
    def test_next_steps_failures_first(self):
        checks = [D.Check(D.OK, "Bot", "@b"),
                  D.Check(D.WARN, "Sandbox", "not sandboxed", ["Run `aict guard`"]),
                  D.Check(D.FAIL, "Private chat", "cannot message you", ["Press START"])]
        buf = io.StringIO()
        self.assertFalse(D.report(checks, buf))
        text = buf.getvalue()
        self.assertIn("What to do next:", text)
        self.assertLess(text.index("1. Private chat"), text.index("2. Sandbox"))
        buf = io.StringIO()
        self.assertTrue(D.report(checks[:2], buf))


class AdminCheckTest(unittest.TestCase):
    class Bot:
        def __init__(self, member, forum=True):
            self.member, self.forum = member, forum

        def call(self, method, **kw):
            return self.member if method == "getChatMember" else {"is_forum": self.forum}

    me = {"id": 1, "username": "b_bot"}

    def test_levels(self):
        cfg = {"chat_id": -1}
        self.assertEqual(D.admin(cfg, self.Bot({"status": "member"}), self.me).level, D.FAIL)
        self.assertEqual(D.admin(cfg, self.Bot({"status": "member"}), dict(self.me, can_read_all_group_messages=True)).level, D.WARN)
        c = D.admin(cfg, self.Bot({"status": "administrator", "can_pin_messages": True, "can_delete_messages": True,
                                   "can_manage_topics": False}), self.me)
        self.assertEqual((c.level, c.detail), (D.WARN, "admin, but without: Manage Topics"))
        self.assertTrue(D.admin(cfg, self.Bot({"status": "administrator", "can_pin_messages": True,
                                               "can_delete_messages": True, "can_manage_topics": False}, forum=False), self.me).ok)


if __name__ == "__main__":
    unittest.main()
