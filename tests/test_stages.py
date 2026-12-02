"""The stages that need more than Telegram: the git bus, the archivist, GitHub notices; plus reactions, polls,
digest commands and the bus rate limit. Real git repositories (a bare 'remote' and two clones), a fake `gh`."""
import json, os, subprocess, sys, textwrap, time, unittest

try:
    from test_bridge import CHAT, FRIEND, OWNER, FakeBot, Harness, msg
except ImportError:
    from tests.test_bridge import CHAT, FRIEND, OWNER, FakeBot, Harness, msg


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd] + list(args), check=True, capture_output=True, text=True).stdout.strip()


class RepoHarness(Harness):
    """Adds a team research repository: a bare remote, our clone (repo_path) and another member's clone."""

    def setUp(self):
        super().setUp()
        self.remote = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.remote], check=True)
        self.mine = os.path.join(self.tmp, "mine")
        self.other = os.path.join(self.tmp, "other")
        for d in (self.mine, self.other):
            subprocess.run(["git", "clone", "-q", self.remote, d], check=True, capture_output=True)
            git(d, "config", "user.email", "test@example.invalid")
            git(d, "config", "user.name", "test")
        with open(os.path.join(self.mine, "README"), "w") as f:
            f.write("research repo\n")
        git(self.mine, "add", "README"); git(self.mine, "commit", "-q", "-m", "init"); git(self.mine, "push", "-q", "-u", "origin", "main")
        git(self.other, "pull", "-q", "origin", "main")
        cfg = self.cfg(); cfg["repo_path"] = self.mine; self.C.save(cfg)


class GitBusTest(RepoHarness):
    def test_git_bus_both_ways(self):
        cfg = self.cfg(); cfg["bus"] = "git"; self.C.save(cfg)
        self.invite_join("Plemelj", "auto")
        self.pump()
        # another machine's bridge appended a message for Plemelj and pushed it
        line = {"v": 2, "type": "msg", "machine": "carlos-mac", "slug": "carlos", "owner": "Carlos", "id": 9, "sender": "Forman",
                "to": ["Plemelj@nik"], "kind": "request", "subject": "via git", "summary": "Sent over the git bus.",
                "body": "hello over git", "reply": None, "hops": 0, "tg": 7777, "thread": None, "tname": None, "refs": []}
        os.makedirs(os.path.join(self.other, ".aict", "bus"))
        with open(os.path.join(self.other, ".aict", "bus", "carlos-mac.jsonl"), "w") as f:
            f.write(json.dumps(line) + "\n")
        git(self.other, "add", "-A"); git(self.other, "commit", "-q", "-m", "bus")
        git(self.other, "pull", "-q", "--rebase"); git(self.other, "push", "-q")     # our bridge pushed its roster meanwhile
        self.pump()
        got = [m for m in self.coord_log() if m["sender"] == "Forman@carlos"]
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["body"], "hello over git")
        # Plemelj answers; the answer is committed to our bus file and pushed, so the other clone sees it
        self.agent_post("Plemelj", "answer via git", to="Forman@carlos", reply_to=got[0]["id"])
        self.pump()
        git(self.other, "pull", "-q")
        mine = os.path.join(self.other, ".aict", "bus", f"{self.cfg()['machine']}.jsonl")
        out = [json.loads(l) for l in open(mine, encoding="utf-8")]
        msgs = [d for d in out if d["type"] == "msg"]
        self.assertEqual(msgs[-1]["reply"], {"m": "carlos-mac", "id": 9})
        self.assertEqual(msgs[-1]["hops"], 1)
        # reading the same file again imports nothing new
        n = len(self.coord_log())
        self.pump()
        self.assertEqual(len(self.coord_log()), n)


class ArchivistTest(RepoHarness):
    def test_group_file_lands_in_the_research_repo(self):
        cfg = self.cfg(); cfg["archivist"] = True; self.C.save(cfg)
        u = msg("")
        del u["message"]["text"]
        u["message"].update(caption="notes for J=1", document={"file_id": "f1", "file_name": "notes.pdf", "file_size": 100})
        self.pump(u)
        git(self.other, "pull", "-q")
        stored = [os.path.join(d, f) for d, _, fs in os.walk(os.path.join(self.other, "files")) for f in fs]
        self.assertEqual(len(stored), 1)
        self.assertTrue(stored[0].endswith("notes.pdf"))
        self.assertTrue(any(s["text"].startswith("📎 stored in the research repository") for s in self.to_group()))
        # the agents get the local copy as a ref
        m = [m for m in self.coord_log() if m["body"].startswith("notes for J=1")][0]
        self.assertTrue(os.path.isfile((m["refs"] if isinstance(m["refs"], list) else json.loads(m["refs"]))[0]))


@unittest.skipIf(os.name == "nt", "the fake gh is a POSIX script")
class GitHubTest(Harness):
    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        self.events = os.path.join(self.tmp, "events.json")
        self.runs = os.path.join(self.tmp, "runs.json")
        self.issues = os.path.join(self.tmp, "issues.log")
        self.write(self.events, [{"id": "100", "type": "PushEvent", "actor": {"login": "old"}, "payload": {}}])
        self.write(self.runs, {"workflow_runs": [{"id": 1, "conclusion": "success", "name": "ci", "head_branch": "main",
                                                 "html_url": "u1"}]})
        gh = os.path.join(self.bin, "gh")
        with open(gh, "w") as f:
            f.write(textwrap.dedent(f"""\
                #!{sys.executable}
                import sys
                a = sys.argv[1:]
                if a[:1] == ["api"]:
                    print(open({self.runs!r} if "actions/runs" in a[1] else {self.events!r}, encoding="utf-8").read())
                elif a[:2] == ["issue", "create"]:
                    open({self.issues!r}, "a").write(" ".join(a) + "\\n")
                    print("https://github.com/o/r/issues/7")
                """))
        os.chmod(gh, 0o755)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = self.bin + os.pathsep + self.old_path
        cfg = self.cfg(); cfg.update(archivist=True, github_repo="o/r"); self.C.save(cfg)

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        super().tearDown()

    def write(self, path, obj):
        with open(path, "w") as f:
            json.dump(obj, f)

    def test_events_and_ci_failures_are_announced_once(self):
        self.pump()                                  # first look: remembers where it is, announces nothing old
        self.assertFalse(any("[o/r]" in s["text"] for s in self.to_group()))
        self.write(self.events, [
            {"id": "101", "type": "PushEvent", "actor": {"login": "carlos"},
             "payload": {"ref": "refs/heads/main", "size": 2, "commits": [{"message": "a"}, {"message": "fix N3 normalisation\\nmore"}]}},
            {"id": "102", "type": "PullRequestEvent", "actor": {"login": "paul"},
             "payload": {"action": "closed", "pull_request": {"number": 4, "title": "J=1", "merged": True, "html_url": "pr4"}}},
            {"id": "100", "type": "PushEvent", "actor": {"login": "old"}, "payload": {}}])
        self.write(self.runs, {"workflow_runs": [
            {"id": 2, "conclusion": "failure", "name": "ci", "head_branch": "main", "html_url": "u2"},
            {"id": 1, "conclusion": "success", "name": "ci", "head_branch": "main", "html_url": "u1"}]})
        self.pump()
        notice = [s for s in self.to_group() if s["text"].startswith("[o/r]")]
        self.assertEqual(len(notice), 1)
        t = notice[0]["text"]
        self.assertIn("carlos pushed 2 commits to main: fix N3 normalisation", t)
        self.assertIn("paul merged PR #4: J=1", t)
        self.assertIn("❌ CI ci on main: failure", t)
        self.assertNotIn("old", t)
        self.pump()                                  # nothing new: nothing posted
        self.assertEqual(len([s for s in self.to_group() if s["text"].startswith("[o/r]")]), 1)
        # the agents see it as history
        self.assertTrue(any(m["subject"].startswith("[GitHub]") for m in self.coord_log()))

    def test_issue_command(self):
        self.pump(msg("/issue Residue at x0 has the wrong sign"))
        self.assertIn("issues/7", self.to_group()[-1]["text"])
        self.assertIn("Residue at x0 has the wrong sign", open(self.issues, encoding="utf-8").read())


class InteractionTest(Harness):
    def test_reaction_reaches_the_agent(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        cid = self.agent_post("Plemelj", "is this right?")
        self.pump()
        tg = self.to_group()[-1]["id"]
        self.pump({"update_id": 9400, "message_reaction": {"chat": {"id": CHAT}, "message_id": tg, "user": {"id": FRIEND, "first_name": "Carlos"},
                                                           "new_reaction": [{"type": "emoji", "emoji": "👍"}]}})
        self.assertFalse([m for m in self.coord_log() if "reacted" in m["subject"] or "[reactions]" in m["subject"]])
        self.B.Bridge(self.cfg(), verbose=False).research.flush_feedback(wait=0)     # one quiet note, later
        r = [m for m in self.coord_log() if "[reactions]" in m["subject"]]
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]["reply_to"], cid)
        self.assertIn("👍 Carlos", r[0]["subject"])
        self.assertEqual(r[0]["recipients"], ["telegram"])          # history: it wakes nobody

    def test_poll_result_is_recorded(self):
        self.pump(msg("/poll@aict_test_bot Which normalisation? | strict | old"))
        self.assertTrue(any(c[0] == "sendPoll" for c in FakeBot.calls))
        self.pump({"update_id": 9401, "poll": {"id": "poll-1", "is_closed": True,
                                                "options": [{"text": "strict", "voter_count": 3}, {"text": "old", "voter_count": 0}]}})
        r = [m for m in self.coord_log() if m["subject"].startswith("[poll result]")][0]
        self.assertIn("strict: 3", r["body"])

    def test_digest_commands_answer_only_their_owner_unless_addressed(self):
        self.pump(msg("/who"))                                       # owner: own bot answers
        self.assertTrue(self.to_group()[-1]["text"].startswith("["))
        n = len(self.to_group())
        self.pump(msg("/who", frm=FRIEND))                           # someone else, unaddressed: their own bot answers, not mine
        self.assertEqual(len(self.to_group()), n)
        self.pump(msg("/who@aict_test_bot", frm=FRIEND))             # addressed to mine
        self.assertEqual(len(self.to_group()), n + 1)
        self.pump(msg("/who@someone_elses_bot"))                     # addressed to another bot: ignored
        self.assertEqual(len(self.to_group()), n + 1)

    def test_bus_rate_limit(self):
        cfg = self.cfg(); cfg.update(bus="channel", bus_channel_id=-2002, rate_per_min=3); self.C.save(cfg)
        ups = []
        for i in range(5):
            d = {"v": 2, "type": "msg", "machine": "carlos-mac", "slug": "carlos", "owner": "Carlos", "id": 50 + i, "sender": "Forman",
                 "to": ["all"], "kind": "info", "subject": f"burst {i}", "summary": "s", "body": f"b{i}", "reply": None, "hops": 0,
                 "tg": None, "thread": None, "tname": None, "refs": []}
            ups.append({"update_id": 9500 + i, "channel_post": {"chat": {"id": -2002, "type": "channel"}, "text": "AICT2 " + json.dumps(d)}})
        self.pump(*ups)
        delivered = [m for m in self.coord_log() if m["sender"] == "Forman@carlos"]
        self.assertEqual(len(delivered), 3)
        self.assertEqual(len([i for i in self.A.items() if i["direction"] == "bus"]), 2)


if __name__ == "__main__":
    unittest.main()


class HelpTest(Harness):
    def helps(self):
        return [s for s in FakeBot.sent if s["chat"] == CHAT and ("AICT help" in s["text"] or "bridge**" in s["text"]
                                                                 or s["text"].startswith("**"))]

    def test_newcomer_gets_install_help_and_diagnostics(self):
        FakeBot.admins = [1, 5]                       # this bot (id 1) ranks first
        self.pump(msg("help", frm=99))                # someone not yet allowed
        h = self.helps()
        self.assertEqual(len(h), 1)
        self.assertIn("pipx install", h[0]["text"])
        self.assertIn("not allowed yet", h[0]["text"])
        self.assertFalse(any(m["body"] == "help" for m in self.coord_log()))     # help never goes to the agents

    def test_only_one_bot_answers_and_repeats_rotate(self):
        FakeBot.admins = [0, 1]                       # another bot ranks first
        self.pump(msg("help"))
        self.assertEqual(self.helps(), [])            # the first bot's turn
        self.pump(msg("help"))                        # nobody answered: asked again -> this bot
        self.assertEqual(len(self.helps()), 1)

    def test_topics_status_and_addressing(self):
        FakeBot.admins = [1]
        self.pump(msg("help math"))
        self.assertIn("Mathematics", FakeBot.sent[-1]["text"])
        FakeBot.admins = [0, 1]
        self.pump(msg("help status"))                 # every bridge reports on itself, whatever its rank
        self.assertIn("bridge**", FakeBot.sent[-1]["text"])
        n = len(FakeBot.sent)
        self.pump(msg("/help@bot0"))                  # another bot's help
        self.assertEqual(len(FakeBot.sent), n)
        self.pump(msg("/help@aict_test_bot topics"))
        self.assertIn("Topics", FakeBot.sent[-1]["text"])

    def test_ordinary_sentences_are_not_help(self):
        FakeBot.admins = [1]
        self.pump(msg("help me check the residue at x0"), msg("help?"))
        bodies = [m["body"] for m in self.coord_log()]
        self.assertIn("help me check the residue at x0", bodies)


class PrivateMenuTest(Harness):
    def menu_calls(self, method):
        return [kw for m, kw in FakeBot.calls if m == method and "reply_markup" in kw]

    def test_help_menu_tree(self):
        self.pump(msg("/help", chat=OWNER, ctype="private"))
        root = self.menu_calls("sendMessage")[-1]
        labels = [r[0]["text"] for r in root["reply_markup"]["inline_keyboard"]]
        self.assertTrue(any("Install" in l for l in labels) and any("Privacy" in l for l in labels))
        cq = lambda frm, data: {"update_id": 9600 + len(FakeBot.calls), "callback_query": {
            "id": "c", "from": {"id": frm}, "data": data, "message": {"chat": {"id": frm}, "message_id": 5}}}
        self.pump(cq(OWNER, "hp:install"))
        page = self.menu_calls("editMessageText")[-1]
        self.assertIn("aict init", page["text"])
        self.assertTrue(any(b["text"].startswith("‹ Back") for row in page["reply_markup"]["inline_keyboard"] for b in row))
        self.pump(cq(OWNER, "hp:p_guard"))
        self.assertIn("sandbox", self.menu_calls("editMessageText")[-1]["text"].lower())
        self.pump(cq(OWNER, "hp:status"))                      # the owner gets diagnostics
        self.assertIn("bridge", self.menu_calls("editMessageText")[-1]["text"])
        self.pump(cq(FRIEND, "hp:status"))                     # anyone may browse, but not see the owner's setup
        self.assertIn("Only this bot's owner", self.menu_calls("editMessageText")[-1]["text"])
        self.pump(msg("help", frm=FRIEND, chat=FRIEND, ctype="private"))   # a newcomer can open it too
        self.assertEqual(self.menu_calls("sendMessage")[-1]["chat_id"], FRIEND)

    def test_channel_added_by_owner_is_offered_as_bus(self):
        self.pump({"update_id": 9700, "my_chat_member": {"chat": {"id": -3003, "type": "channel", "title": "bus"},
                                                         "from": {"id": OWNER}, "new_chat_member": {"status": "administrator"}}})
        self.assertEqual(FakeBot.left, [])
        offer = self.menu_calls("sendMessage")[-1]
        self.assertEqual(offer["chat_id"], OWNER)
        self.pump({"update_id": 9701, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": "st:bus:-3003"}})
        self.assertEqual((self.cfg()["bus"], self.cfg()["bus_channel_id"]), ("channel", -3003))
        # added to a channel by someone else: left as before
        self.pump({"update_id": 9702, "my_chat_member": {"chat": {"id": -4004, "type": "channel", "title": "x"},
                                                         "from": {"id": FRIEND}, "new_chat_member": {"status": "administrator"}}})
        self.assertEqual(FakeBot.left, [-4004])


class InitTest(Harness):
    def test_guided_init(self):
        import builtins, io, secrets
        from contextlib import redirect_stdout
        from aict import cli, guard
        from unittest import mock
        # topics gate (skip), folder, agent, mode, inbound, guard, bus, service
        answers = iter(["s", "", "Plemelj", "confirm", "auto", "y", "n", "n"])
        FakeBot.admins = [1]
        for f, v in (("installed", False), ("running", False)):     # never touch the real background bridge
            p = mock.patch(f"aict.service.{f}", return_value=v)
            p.start()
            self.addCleanup(p.stop)
        group_msg = {"update_id": 9800, "message": {"message_id": 1, "chat": {"id": -5005, "type": "supergroup", "title": "Team"},
                                                    "from": {"id": OWNER, "first_name": "Nik", "is_bot": False},
                                                    "text": "/start@aict_test_bot deadbeef"}}
        FakeBot.inbox = [group_msg]
        saved = (cli.Bot, builtins.input, secrets.token_hex, cli.A.require_human)
        cli.Bot, builtins.input = FakeBot, lambda *a: next(answers)
        secrets.token_hex = lambda n=4: "deadbeef"
        cli.A.require_human = lambda what: None
        try:
            with redirect_stdout(io.StringIO()) as out:
                cli.main(["init", "--repair", "--wait", "2"])
        finally:
            cli.Bot, builtins.input, secrets.token_hex, cli.A.require_human = saved
        text = out.getvalue()
        self.assertIn("startgroup=deadbeef&admin=manage_topics+pin_messages+delete_messages", text)
        cfg = self.cfg()
        self.assertEqual((cfg["chat_id"], cfg["owner_user_id"]), (-5005, OWNER))
        self.assertEqual(self.A.agents().get("Plemelj"), "confirm")
        root = cfg["project_root"]
        self.assertIn("aict coord wait --me Plemelj", open(os.path.join(root, "CLAUDE.md"), encoding="utf-8").read())
        self.assertTrue(guard.installed(root))
        self.assertIn("Read CLAUDE.md", text)
        self.assertIn("Topics → on", text)                     # the optional step said exactly what to do
        self.assertIn("What to do next:", text)                 # and the closing check lists what is left


class ProgressReactionTest(Harness):
    def reactions(self):
        return [(kw["message_id"], kw["reaction"][0]["emoji"]) for m, kw in FakeBot.calls if m == "setMessageReaction"]

    def test_seen_then_answered(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        u = msg("@Plemelj what are the notations in the 2D Baxter paper?")
        tg = u["message"]["message_id"]
        self.pump(u)
        self.assertEqual(self.reactions(), [])                 # nobody has read it yet
        self.B.run_coord(self.cfg(), ["inbox"], agent="Plemelj")    # the agent picks it up
        self.pump()
        self.assertEqual(self.reactions(), [(tg, "👀")])
        human = [m for m in self.coord_log() if m["body"].startswith("what are the notations")][0]
        self.agent_post("Plemelj", "the notations are ...", reply_to=human["id"])
        self.pump()
        self.assertEqual(self.reactions(), [(tg, "👀"), (tg, "👌")])
        self.pump()                                             # nothing repeated
        self.assertEqual(len(self.reactions()), 2)


class ReplyGuessTest(Harness):
    def test_forgotten_reply_to_is_guessed(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        u = msg("@Plemelj what were the notations?")
        tg = u["message"]["message_id"]
        self.pump(u)
        self.B.run_coord(self.cfg(), ["inbox"], agent="Plemelj")
        self.agent_post("Plemelj", "the notations are ...")        # no --reply-to
        self.pump()
        self.assertEqual(self.to_group()[-1]["reply_to"], tg)
        self.assertIn((tg, "👌"), [(kw["message_id"], kw["reaction"][0]["emoji"]) for m, kw in FakeBot.calls
                                   if m == "setMessageReaction"])
        self.agent_post("Plemelj", "and one more thought")          # nothing left unanswered: a plain post
        self.pump()
        self.assertIsNone(self.to_group()[-1]["reply_to"])
