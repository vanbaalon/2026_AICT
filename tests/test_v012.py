"""0.12: approvals that fit real work — cards rendered like the post, windows per direction, revisions before
publishing, direct agent chat, every setting from the private chat, files agents can read, agents' reactions."""
import json, os, sqlite3, time, unittest

try:
    from test_bridge import CHAT, FRIEND, OWNER, FakeBot, msg
    from test_v09 import V09
except ImportError:
    from tests.test_bridge import CHAT, FRIEND, OWNER, FakeBot, msg
    from tests.test_v09 import V09


def dm(text):
    return msg(text, chat=OWNER, ctype="private")


def tap(data, uid=9900, message_id=None):
    cq = {"id": "c", "from": {"id": OWNER}, "data": data}
    if message_id:
        cq["message"] = {"message_id": message_id, "chat": {"id": OWNER}, "text": ""}
    return {"update_id": uid, "callback_query": cq}


class V012(V09):
    def cards(self):
        return [s for s in FakeBot.sent if s["chat"] == OWNER and s.get("buttons") and "pprove #" in s["text"]]

    def calls(self, method):
        return [kw for m, kw in FakeBot.calls if m == method]

    def group_subjects(self):
        return [s["text"] for s in self.to_group()]


class CardTest(V012):
    def test_card_renders_like_the_post_and_keeps_it_after_the_decision(self):
        self.invite_join("Plemelj", "confirm")
        self.post("Plemelj", "Norm", "The norm is $N = \\frac{1}{2}$ at weak coupling.")
        self.pump()
        card = self.cards()[-1]
        self.assertTrue(card.get("html"))
        self.assertIn("<tg-math>", card["text"])                             # the formula renders on the card
        self.assertIn("Plemelj → the group", card["text"])
        datas = [d for t, d in card["buttons"]] + [d for r in card["more"] for t, d in r]
        self.assertTrue(any(d.startswith(p) for d in datas) for p in ("ap:", "rv:", "rj:", "fo:", "fa:"))
        pid = int(card["buttons"][0][1].split(":")[1])
        self.pump(tap(f"ap:{pid}", message_id=card["id"]))
        self.assertTrue(any("Norm" in t for t in self.group_subjects()))
        marks = self.calls("editMessageReplyMarkup")
        self.assertEqual(marks[-1]["reply_markup"]["inline_keyboard"], [])        # no fake buttons left
        r = [kw for kw in self.calls("setMessageReaction") if kw["chat_id"] == OWNER]
        self.assertEqual(r[-1]["reaction"][0]["emoji"], "👌")

    def test_window_does_not_release_old_drafts(self):
        self.invite_join("Plemelj", "confirm")
        self.post("Plemelj", "Yesterday", "old draft")
        self.pump()
        pid = int(self.cards()[-1]["buttons"][0][1].split(":")[1])
        self.A.db().execute("UPDATE pending SET created='2000-01-01 00:00:00' WHERE id=?", (pid,))
        self.post("Plemelj", "Today", "new draft")
        self.pump()
        pid2 = int(self.cards()[-1]["buttons"][0][1].split(":")[1])
        self.pump(tap(f"fo:{pid2}"))
        self.pump()
        texts = " ".join(self.group_subjects())
        self.assertIn("Today", texts)
        self.assertNotIn("Yesterday", texts)
        self.assertTrue(any("older waiting item" in s["text"] for s in FakeBot.sent if s["chat"] == OWNER))

    def test_plain_card_when_rich_is_refused(self):
        FakeBot.rich_fails = True
        try:
            self.invite_join("Plemelj", "confirm")
            self.post("Plemelj", "Plain", "x")
            self.pump()
        finally:
            FakeBot.rich_fails = False
        self.assertIn("Approve #", self.cards()[-1]["text"])


class WindowTest(V012):
    def test_outgoing_window_from_a_card_releases_and_frees_then_ends(self):
        self.invite_join("Plemelj", "confirm")
        self.post("Plemelj", "First", "a")
        self.pump()
        pid = int(self.cards()[-1]["buttons"][0][1].split(":")[1])
        self.pump(tap(f"fo:{pid}"))
        self.pump()
        self.post("Plemelj", "Second", "b")
        self.pump()
        texts = " ".join(self.group_subjects())
        self.assertIn("First", texts)
        self.assertIn("Second", texts)                                   # no card for the second one
        self.assertEqual(len(self.cards()), 1)
        g = self.A.kv_get("grants")
        self.A.kv_set("grants", {k: time.time() - 1 for k in g})          # the hour is over
        self.pump()
        self.assertTrue(any("back on" in s["text"] for s in FakeBot.sent if s["chat"] == OWNER))
        self.post("Plemelj", "Third", "c")
        self.pump()
        self.assertEqual(len(self.cards()), 2)

    def test_incoming_window_is_separate(self):
        self.invite_join("Plemelj", "auto")
        cfg = self.cfg(); cfg["inbound"] = "confirm"; cfg["allowed_user_ids"] = [OWNER, FRIEND]; self.C.save(cfg)
        self.pump(dm("/free in 1h"))
        self.pump(msg("@Plemelj check the sign", frm=FRIEND))
        self.assertTrue(any(m["body"] == "check the sign" for m in self.coord_log()))
        self.assertFalse(self.A.granted("out:*"))                          # outgoing untouched


class RevisionTest(V012):
    def test_revise_then_revised_version_comes_back_and_replaces_the_draft(self):
        self.invite_join("Plemelj", "confirm")
        self.pump(msg("@Plemelj what is r?", frm=OWNER))
        q = [m for m in self.coord_log() if m["body"].endswith("what is r?")][0]
        self.post("Plemelj", "Value of r", "A very long technical answer ...", reply_to=q["id"])
        self.pump()
        pid = int(self.cards()[-1]["buttons"][0][1].split(":")[1])
        self.pump(tap(f"rv:{pid}"))
        self.pump(dm("Say it in one sentence, with the number first."))
        req = [m for m in self.coord_log() if m["subject"].startswith("[revise]")]
        self.assertEqual(len(req), 1)
        self.assertEqual(req[0]["recipients"], ["Plemelj"])
        self.assertIn("number first", req[0]["body"])
        self.assertFalse(any("Value of r" in t for t in self.group_subjects()))   # the draft was not published
        self.post("Plemelj", "r = 0.1429", "r = 0.142880, from the coordinate side.", reply_to=req[0]["id"])
        self.pump()
        card = self.cards()[-1]
        self.assertIn("Revised (round 1)", card["text"])
        self.assertIn("number first", card["text"])
        pid2 = int(card["buttons"][0][1].split(":")[1])
        self.pump(tap(f"ap:{pid2}"))
        sent = [s for s in self.to_group() if "0.1429" in s["text"]]
        self.assertEqual(len(sent), 1)
        qtg = self.A.tg_and_thread_for(CHAT, q["id"])[0]
        self.assertEqual(sent[0]["reply_to"], qtg)                           # threaded where the draft would have gone

    def test_quick_note_and_standing_style_note(self):
        self.invite_join("Plemelj", "confirm")
        self.post("Plemelj", "Long", "x")
        self.pump()
        pid = int(self.cards()[-1]["buttons"][0][1].split(":")[1])
        self.pump(tap(f"rv:{pid}"), tap(f"rq:{pid}:plain", uid=9901))
        self.assertTrue(any("Plainer" in m["body"] for m in self.coord_log() if m["subject"].startswith("[revise]")))
        self.pump(tap("sn:keep", uid=9902))
        brief = open(os.path.join(self.cfg()["project_root"], "CLAUDE.md"), encoding="utf-8").read()
        self.assertIn("standing style notes", brief)
        self.assertIn("Plainer", brief)


class TalkTest(V012):
    def test_direct_agent_chat_frees_agent_messages_only_and_ends_on_budget(self):
        self.invite_join("Plemelj", "confirm")
        from aict.bus import Bus
        Bus(self.B.Bridge(self.cfg(), verbose=False), "channel").add_members("paul", ["Claude"])   # Paul's agent is known
        self.pump(dm("/talk 1h 2"))
        told = [m for m in self.coord_log() if m["subject"].startswith("[direct chat open")]
        self.assertEqual(told[0]["recipients"], ["Plemelj"])
        self.assertTrue(any("may talk directly" in t for t in self.group_subjects()))
        self.post("Plemelj", "To Paul's agent", "check this", to="Claude@paul")
        self.pump()
        self.assertEqual(len(self.cards()), 0)                              # agent→agent: no card
        self.post("Plemelj", "To everyone", "hello", to="all")
        self.pump()
        self.assertEqual(len(self.cards()), 1)                              # the group still needs approval
        self.post("Plemelj", "Again to Paul's agent", "and this", to="Claude@paul")
        self.pump()
        self.assertTrue(any("Direct agent chat ended (budget used)" in s["text"] for s in FakeBot.sent if s["chat"] == OWNER))
        self.post("Plemelj", "Third to Paul's agent", "no budget left", to="Claude@paul")
        self.pump()
        self.assertEqual(len(self.cards()), 2)
        self.assertTrue(any(m["subject"].startswith("[direct chat closed") for m in self.coord_log()))

    def test_panel_shows_and_ends_windows(self):
        self.invite_join("Plemelj", "auto")
        self.pump(dm("/free"))
        panel = [s for s in FakeBot.sent if s["chat"] == OWNER and s["text"].startswith("Approvals now")][-1]
        self.assertIn("📤 Outgoing", panel["text"])
        self.pump(tap("fr:o:3600"))
        self.assertTrue(self.A.granted("out:*"))
        self.pump(dm("/free off"))
        self.assertFalse(self.A.granted("out:*"))


class SettingsTest(V012):
    def test_toggle_cycle_edit_and_set(self):
        self.invite_join("Plemelj", "auto")
        self.pump(dm("/settings"))
        root = [s for s in FakeBot.sent if s["chat"] == OWNER and s["text"].startswith("⚙️")][-1]
        self.assertTrue(any(d == "cf:s:posts" for r in [root["buttons"]] + root["more"] for t, d in r))
        self.pump(tap("cf:t:fold"))
        self.assertFalse(self.cfg()["fold"])
        self.pump(tap("cf:c:respond_to", uid=9901))
        self.assertEqual(self.cfg()["respond_to"], "all")
        self.pump(tap("cf:e:fold_chars", uid=9902), dm("abc"))
        self.assertEqual(self.cfg()["fold_chars"], 1500)                      # rejected, asked again
        self.pump(dm("900"))
        self.assertEqual(self.cfg()["fold_chars"], 900)
        self.pump(dm("/set rich off"), dm("/set quiet_hours 22-7"), dm("/set bot_token x"))
        cfg = self.cfg()
        self.assertEqual((cfg["rich"], cfg["quiet_hours"]), (False, "22-7"))
        self.assertNotEqual(cfg["bot_token"], "x")                             # never from Telegram

    def test_only_the_owner(self):
        self.pump({"update_id": 9950, "callback_query": {"id": "c", "from": {"id": FRIEND}, "data": "cf:t:fold"}})
        self.assertTrue(self.cfg()["fold"])

    def test_changelog_section(self):
        from aict.settings_menu import changelog_section, whats_new
        text = "# Changes\n\n## 0.12.0 — 2026-12-03\n- new\n\n## 0.11.0 — 2026-12-02\n- old\n"
        self.assertIn("- old", changelog_section(text, "0.11.0"))
        self.assertIn("- new", whats_new("0.12.0", get=lambda url: text))


class FilesTest(V012):
    def test_text_and_notebook_content_reach_the_agent(self):
        from aict.filetext import note
        p = os.path.join(self.tmp, "plan.md")
        open(p, "w", encoding="utf-8").write("# Plan\nCompute $r$ at h=3/5.")
        n = note(p, "Carlos")
        self.assertIn("Compute $r$ at h=3/5.", n)
        nb = os.path.join(self.tmp, "calc.ipynb")
        json.dump({"cells": [{"cell_type": "markdown", "source": ["# Title"]}, {"cell_type": "code", "source": "x = 1"}]},
                  open(nb, "w"))
        n = note(nb, "Carlos")
        self.assertIn("x = 1", n)
        self.assertTrue(os.path.exists(nb + ".txt"))

    def test_document_from_a_person(self):
        self.invite_join("Plemelj", "auto")
        real = FakeBot.download

        def dl(bot, file_id, dest):
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            open(dest, "w", encoding="utf-8").write("Residue check: sign is negative.")
            return dest
        FakeBot.download = dl
        try:
            m = msg("", frm=OWNER)
            m["message"].pop("text")
            m["message"].update(caption="@Plemelj notes", document={"file_id": "F1", "file_name": "notes.md", "file_size": 40})
            self.pump(m)
        finally:
            FakeBot.download = real
        body = [x for x in self.coord_log() if "notes.md" in x["body"]][-1]["body"]
        self.assertIn("Residue check: sign is negative.", body)

    def test_channel_bus_carries_files(self):
        from aict.bus import Bus
        cfg = self.cfg(); cfg["bus_channel_id"] = -3003; self.C.save(cfg)
        br = self.B.Bridge(self.cfg(), verbose=False)
        bus = Bus(br, "channel")
        f = os.path.join(self.tmp, "plot.pdf")
        open(f, "wb").write(b"%PDF-1.4 fake")
        br.attachments = lambda m: [f]
        bus.publish_msg({"id": 7, "sender": "Plemelj", "recipients": ["all"], "kind": "info", "subject": "s", "body": "b"},
                        None, None)
        up = [u for u in FakeBot.uploads if u[0] == "sendDocument"]
        self.assertTrue(up and up[-1][2]["caption"].startswith("AICTF "))
        line = [s for s in FakeBot.sent if s["chat"] == -3003][-1]["text"]
        self.assertEqual(json.loads(line[6:])["files"], ["plot.pdf"])
        # the receiving side
        bus.receive_file({"chat": {"id": -3003}, "caption": "AICTF paulmac 12 fig.pdf", "document": {"file_id": "X"}})
        got = self.A.kv_get("bus_files")["paulmac#12"]
        self.assertTrue(got[0].endswith(os.path.join("from-paulmac", "12", "fig.pdf")))


class ReactionTest(V012):
    def test_agent_reaction_sets_a_telegram_reaction_and_posts_nothing(self):
        from aict import reactions
        self.assertEqual(reactions.resolve("wow"), "🤯")
        self.assertIsNone(reactions.resolve("🦖"))
        self.invite_join("Plemelj", "confirm")
        self.pump(msg("the contour closes in the UHP", frm=FRIEND))
        q = [m for m in self.coord_log() if "contour" in m["body"]][0]
        n_group = len(self.to_group())
        self.B.run_coord(self.cfg(), ["post", "--to", "telegram", "--kind", "info", "--subject", "[react] agree",
                                      "--summary", "r.", "--body", "👍", "--reply-to", str(q["id"]),
                                      "--room", self.cfg()["coord_room"]], agent="Plemelj")
        self.pump()
        tg = self.A.tg_and_thread_for(CHAT, q["id"])[0]
        r = [kw for kw in self.calls("setMessageReaction") if kw["message_id"] == tg]
        self.assertEqual(r[-1]["reaction"][0]["emoji"], "👍")
        self.assertEqual(len(self.to_group()), n_group)
        self.assertEqual(len(self.cards()), 0)                                 # a reaction needs no approval
        self.pump()
        r2 = [kw for kw in self.calls("setMessageReaction") if kw["message_id"] == tg]
        self.assertEqual(r2[-1]["reaction"][0]["emoji"], "👍")               # 👀 did not overwrite it


if __name__ == "__main__":
    unittest.main()
