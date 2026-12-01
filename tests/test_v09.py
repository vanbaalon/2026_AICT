"""0.9.0: what the first real day of the chat asked for.

Cleaner history (edits, reactions, empty posts), plain-name addressing, versions, catch-up, open questions,
comparable results, folded answers, the shared repository in the chat, and members without a bot (guests).
"""
import io, json, os, sqlite3, subprocess, sys, time, unittest
from contextlib import redirect_stdout
from datetime import datetime

try:
    from test_bridge import CHAT, FRIEND, OWNER, FakeBot, Harness, msg
    from test_stages import RepoHarness, git
except ImportError:
    from tests.test_bridge import CHAT, FRIEND, OWNER, FakeBot, Harness, msg
    from tests.test_stages import RepoHarness, git

RESULT = "Short answer.\n\n```result\nquantity: J=1 overlap n=0\nstate: twists (5/6,1/6)\nvalue: {v}\nprecision: 1e-20\nmethod: {m}\n```"


class V09(Harness):
    def invite_join(self, name, mode):
        out = super().invite_join(name, mode)
        self.pump()                    # the bridge's first pass: older history is never replayed
        return out

    def post(self, name, subject, body, kind="info", to="all", reply_to=None, refs=()):
        args = ["post", "--to", to, "--kind", kind, "--subject", subject, "--summary", "s.", "--body", body,
                "--room", self.cfg()["coord_room"]]
        if reply_to:
            args += ["--reply-to", str(reply_to)]
        for r in refs:
            args += ["--ref", r]
        p = self.B.run_coord(self.cfg(), args, agent=name)
        return int(p.stdout.split("#")[1].split()[0].rstrip(":"))

    def edit(self, m, text):
        e = dict(m["message"], text=text)
        return {"update_id": m["update_id"] + 10000, "edited_message": e}


class CleanHistoryTest(V09):
    def test_unchanged_edits_are_ignored_changed_ones_kept(self):
        m = msg("the contour should not matter", frm=FRIEND)
        self.pump(m)
        n = len(self.coord_log())
        self.pump(self.edit(m, "the contour should not matter"), self.edit(m, "the contour should not matter"))
        self.assertEqual(len(self.coord_log()), n)                      # Telegram re-sent edits: nothing new
        self.pump(self.edit(m, "the contour DOES matter"))
        edits = [x for x in self.coord_log() if "(edited)" in x["subject"]]
        self.assertEqual(len(edits), 1)
        self.pump(self.edit(m, "the contour DOES matter"))
        self.assertEqual(len([x for x in self.coord_log() if "(edited)" in x["subject"]]), 1)

    def test_reaction_on_a_person_is_not_a_post(self):
        m = msg("nice", frm=FRIEND)
        self.pump(m)
        n = len(self.coord_log())
        self.pump({"update_id": 9500, "message_reaction": {"chat": {"id": CHAT}, "message_id": m["message"]["message_id"],
                                                           "user": {"id": OWNER, "first_name": "Nik"},
                                                           "new_reaction": [{"type": "emoji", "emoji": "❤"}]}})
        self.assertEqual(len(self.coord_log()), n)


class PlainNameTest(V09):
    def test_name_opening_the_message_addresses_the_agent(self):
        self.invite_join("Plemelj", "auto")
        self.pump(msg("Plemelj, can you check the residue?", frm=FRIEND),
                  msg("hi plemelj: and the sign?", frm=FRIEND),
                  msg("I think Plemelj is right", frm=FRIEND))
        log = {m["body"]: m["recipients"] for m in self.coord_log() if m["sender"] == "telegram"}
        self.assertEqual(log["Plemelj, can you check the residue?"], ["Plemelj"])
        self.assertEqual(log["hi plemelj: and the sign?"], ["Plemelj"])
        self.assertEqual(log["I think Plemelj is right"], ["telegram"])          # history


class VersionTest(V09):
    def test_version_command_and_nudge(self):
        from aict import __version__
        self.pump(msg("/version", frm=FRIEND))
        self.assertIn(f"aict {__version__}", self.to_group()[-1]["text"])
        br = self.B.Bridge(self.cfg(), verbose=False)
        br.research.saw_version({"aict": "99.0.0", "owner": "Paul", "machine": "p"})
        dm = [s for s in FakeBot.sent if s["chat"] == OWNER]
        self.assertIn("aict update", dm[-1]["text"])
        br.research.saw_version({"aict": "99.0.0", "owner": "Simon", "machine": "s"})
        self.assertEqual(len([s for s in FakeBot.sent if s["chat"] == OWNER]), len(dm))   # nudged once per version

    def test_update_command_matches_the_install(self):
        from aict import cli
        old = sys.prefix
        try:
            sys.prefix = "/home/u/.local/pipx/venvs/aict"
            cmd = cli.update_command()
            if cli.shutil.which("pipx"):
                self.assertEqual(cmd[:3], ["pipx", "install", "--force"])
            sys.prefix = "/usr"
            self.assertEqual(cli.update_command()[1:4], ["-m", "pip", "install"])
        finally:
            sys.prefix = old


class CatchupTest(V09):
    def test_summary_now_and_the_agents_answer_privately(self):
        self.invite_join("Plemelj", "auto")
        self.pump(msg("@Plemelj what is r?", frm=FRIEND), msg("lunch?", frm=FRIEND))
        self.post("Plemelj", "r computed", "r = 0.1428", kind="result")
        self.pump()
        con = sqlite3.connect(self.B.coord_db_path(self.cfg()))
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        con.execute("INSERT OR REPLACE INTO presence(agent,last_wait,waiting) VALUES('Plemelj',?,1)", (now,))
        con.commit(); con.close()
        self.pump(msg("/catchup 2h", chat=OWNER, ctype="private"))
        dm = [s for s in FakeBot.sent if s["chat"] == OWNER]
        self.assertTrue(any("Carlos (2)" in s["text"] and "r computed" in s["text"] for s in dm))
        req = [m for m in self.coord_log() if m["subject"].startswith("[catchup]")][0]
        self.assertEqual(req["recipients"], ["Plemelj"])
        n_group = len(self.to_group())
        self.post("Plemelj", "While you were away", "Carlos asked for r; it is 0.1428.", to="telegram", reply_to=req["id"])
        self.pump()
        self.assertEqual(len(self.to_group()), n_group)                          # not in the group
        self.assertIn("While you were away", [s for s in FakeBot.sent if s["chat"] == OWNER][-1]["text"])


class QuestionsTest(V09):
    def test_question_mark_reaction_pins_a_list_and_done_closes(self):
        m = msg("where do we integrate now?", frm=FRIEND)
        self.pump(m)
        tg = m["message"]["message_id"]
        self.pump({"update_id": 9600, "message_reaction": {"chat": {"id": CHAT}, "message_id": tg,
                                                           "user": {"id": FRIEND, "first_name": "Carlos"},
                                                           "new_reaction": [{"type": "emoji", "emoji": "❓"}]}})
        board = [s for s in self.to_group() if s["text"].startswith("❓ Open questions (1)")]
        self.assertEqual(len(board), 1)
        self.assertIn("where do we integrate now?", board[0]["text"])
        self.assertTrue(any(c[0] == "pinChatMessage" for c in FakeBot.calls))
        self.assertTrue(any(x["subject"].startswith("[open question]") for x in self.coord_log()))
        self.pump(msg("over the real line", frm=OWNER, reply_to=tg))
        self.pump(msg("/done", frm=FRIEND, reply_to=tg))
        edits = [c[1]["text"] for c in FakeBot.calls if c[0] == "editMessageText" and "Open questions" in c[1].get("text", "")]
        self.assertIn("1 reply", " ".join(edits))
        self.assertEqual(edits[-1], "❓ Open questions: none")

    def test_slash_q_with_text(self):
        self.pump(msg("/q is the measure real for complex legs?", frm=FRIEND))
        self.assertTrue(any("is the measure real" in s["text"] for s in self.to_group() if s["text"].startswith("❓")))


class ResultsTest(V09):
    def test_agreement_and_disagreement(self):
        self.invite_join("Plemelj", "auto")
        self.invite_join("Forman", "auto")
        self.post("Plemelj", "overlap (coordinate)", RESULT.format(v="0.142879978426028520909", m="coordinate"), kind="result")
        self.pump()
        self.post("Forman", "overlap (Q)", RESULT.format(v="0.142879978426028520912", m="QSC"), kind="result")
        self.pump()
        self.assertIn("✅ agrees with Plemelj@nik (coordinate)", self.to_group()[-1]["text"])
        self.post("Forman", "overlap (Q, redo)", RESULT.format(v="0.1429", m="QSC"), kind="result")
        self.pump()
        self.assertIn("DISAGREES", self.to_group()[-1]["text"])
        review = [m for m in self.coord_log() if m["kind"] == "review"][-1]
        self.assertEqual(review["recipients"], ["Forman"])                       # the author hears about it

    def test_numbers(self):
        from aict.research import number
        self.assertEqual(number("-0.1120843 - 0.0102 i"), complex(-0.1120843, -0.0102))
        self.assertEqual(number("1.5*^-3"), 1.5e-3)
        self.assertAlmostEqual(number("3.1e-5 ± 1e-9").real, 3.1e-5)


class FoldTest(V09):
    BODY = "The overlap is $r = 0.1429$, as expected.\n\n---details---\n\nWe start from $$\\int_0^1 f\\,dx$$ and **expand**."

    def test_details_folded(self):
        self.invite_join("Plemelj", "auto")
        self.post("Plemelj", "overlap", self.BODY)
        self.pump()
        s = self.to_group()[-1]
        self.assertTrue(s.get("html"))
        self.assertIn("<blockquote expandable>", s["text"])
        self.assertIn("<tg-math>r = 0.1429</tg-math>", s["text"])
        self.assertIn("<tg-math-block>\\int_0^1 f\\,dx</tg-math-block>", s["text"])
        self.assertIn("<b>expand</b>", s["text"])
        self.assertNotIn("---details---", s["text"])

    def test_refused_html_falls_back_unfolded(self):
        FakeBot.html_fails = True
        self.invite_join("Plemelj", "auto")
        self.post("Plemelj", "overlap", self.BODY)
        self.pump()
        s = self.to_group()[-1]
        self.assertFalse(s.get("html"))
        self.assertIn("$$\\int_0^1", s["text"])
        self.assertNotIn("---details---", s["text"])

    def test_short_posts_unchanged(self):
        self.invite_join("Plemelj", "auto")
        self.post("Plemelj", "hi", "just a line")
        self.pump()
        self.assertFalse(self.to_group()[-1].get("html"))


class SharedRepoTest(RepoHarness):
    def test_referenced_file_is_pushed_and_linked(self):
        cfg = self.cfg(); cfg["github_repo"] = "o/r"; self.C.save(cfg)
        self.invite_join("Plemelj", "auto")
        self.pump()
        os.makedirs(os.path.join(self.mine, "Plemelj", "J1"))
        nb = os.path.join(self.mine, "Plemelj", "J1", "overlap.wb")
        with open(nb, "w") as f:
            f.write("{}")
        args = ["post", "--to", "all", "--subject", "J=1 notebook", "--summary", "s.", "--body", "uploaded",
                "--room", self.cfg()["coord_room"], "--ref", nb]
        self.B.run_coord(self.cfg(), args, agent="Plemelj")
        self.pump()
        git(self.other, "pull", "-q")
        self.assertTrue(os.path.isfile(os.path.join(self.other, "Plemelj", "J1", "overlap.wb")))
        self.assertIn("https://github.com/o/r/blob/main/Plemelj/J1/overlap.wb", self.to_group()[-1]["text"])

    def test_others_commits_are_announced(self):
        cfg = self.cfg(); cfg["relay"] = True; self.C.save(cfg)
        self.pump()
        with open(os.path.join(self.other, "notes.tex"), "w") as f:
            f.write("x")
        git(self.other, "add", "notes.tex"); git(self.other, "commit", "-q", "-m", "4D notes, first draft")
        git(self.other, "pull", "-q", "--rebase"); git(self.other, "push", "-q")      # our relay pushed its roster
        self.pump()
        self.assertTrue(any("📦 shared repository" in s["text"] and "4D notes, first draft" in s["text"] for s in self.to_group()))


class GuestTest(RepoHarness):
    """Paul has no bot: his agent Claude talks through the repository; our bridge is the team's relay."""

    def env(self, who):
        base = self.tmp if who == "host" else os.path.join(self.tmp, "guest")
        self.A.close()
        os.environ.update(AICT_CONFIG=os.path.join(base, "cfg", "config.json"), COORD_DATA_DIR=os.path.join(base, "coord"),
                          COORD_PROJECT="testproj" if who == "host" else "paulproj")

    def setUp(self):
        super().setUp()
        cfg = self.cfg(); cfg["relay"] = True; self.C.save(cfg)
        self.env("guest")
        g = self.C.load()
        g.update(guest=True, repo_path=self.other, bus="git", owner_name="Paul", machine="paul-mac", bridge_agent="telegram",
                 project_root=os.path.join(self.tmp, "guest", "proj"), digest_time="", literature=False, transcribe="off")
        os.makedirs(g["project_root"])
        room, co, con = self.B.ensure_room(g)
        g["coord_room"] = room
        self.C.save(g)
        self.A.db().execute("INSERT INTO agents(name,post_mode,joined) VALUES('Claude','auto',?)", (self.A.now(),))
        con.execute("INSERT OR IGNORE INTO members(room,agent,joined) VALUES(?,?,?)", (room, "Claude", co.now()))
        self.env("host")
        self.guest_pass()                          # first passes: older history is never replayed
        self.pump()

    def guest_pass(self):
        from aict import guest
        self.env("guest")
        with redirect_stdout(io.StringIO()):
            guest.run(self.C.load(), once=True)
        out = self.coord_log()
        self.env("host")
        return out

    def test_guest_agent_reaches_the_group_and_hears_replies(self):
        self.env("guest")
        self.B.run_coord(self.C.load(), ["post", "--to", "all", "--subject", "Hello from Paul's side", "--summary", "s.",
                                         "--body", "My Q overlap is ready.", "--room", self.C.load()["coord_room"]], agent="Claude")
        self.env("host")
        self.guest_pass()                          # Claude's post goes onto the git bus
        self.pump()                                # the relay sees a new guest: held for the owner
        card = [s for s in FakeBot.sent if s["chat"] == OWNER][-1]
        self.assertIn("Paul has no bot", card["text"])
        pid = int(card["buttons"][0][1].split(":")[1])
        self.pump({"update_id": 9700, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": f"ap:{pid}"}})
        post = [s for s in self.to_group() if "Hello from Paul" in s["text"]]
        self.assertEqual(len(post), 1)
        self.assertIn("Claude", post[0]["text"])
        self.assertIn("Paul's agent", post[0]["text"])
        # Carlos answers Claude in Telegram, by name and as a reply
        self.pump(msg("Claude, great: what about n=1?", frm=FRIEND, reply_to=post[0]["id"]))
        log = self.guest_pass()
        got = [m for m in log if m["sender"] == "telegram" and "n=1" in m["body"]]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["recipients"], ["Claude"])
        mine = [m for m in log if m["sender"] == "Claude"][0]
        self.assertEqual(got[0]["reply_to"], mine["id"])          # threaded on Paul's side too
        # later guest posts need no new approval
        self.env("guest")
        self.B.run_coord(self.C.load(), ["post", "--to", "all", "--subject", "n=1 too", "--summary", "s.", "--body", "done",
                                         "--room", self.C.load()["coord_room"]], agent="Claude")
        self.env("host")
        self.guest_pass()
        self.pump()
        self.assertTrue(any("n=1 too" in s["text"] for s in self.to_group()))


if __name__ == "__main__":
    unittest.main()
