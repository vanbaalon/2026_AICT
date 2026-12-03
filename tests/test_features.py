"""The ten research features (design.md §7), against the fake Telegram."""
import base64, json, os, unittest

try:
    from test_bridge import CHAT, FRIEND, OWNER, FakeBot, Harness, msg
except ImportError:
    from tests.test_bridge import CHAT, FRIEND, OWNER, FakeBot, Harness, msg


def reactions():
    return [(kw["message_id"], kw["reaction"][0]["emoji"]) for m, kw in FakeBot.calls if m == "setMessageReaction"]


def chan(d, uid):
    return {"update_id": uid, "channel_post": {"chat": {"id": -2002, "type": "channel"}, "text": "AICT2 " + json.dumps(d)}}


class FeaturesTest(Harness):
    def setcfg(self, **kw):
        cfg = self.cfg(); cfg.update(kw); self.C.save(cfg)

    # 1
    def test_bus_self_test(self):
        self.setcfg(bus="channel", bus_channel_id=-2002)
        self.pump(msg("/bustest", chat=OWNER, ctype="private"))
        ping = [json.loads(s["text"][6:]) for s in FakeBot.sent if s["chat"] == -2002 and '"ping"' in s["text"]][-1]
        self.pump(chan({"v": 2, "type": "pong", "nonce": ping["nonce"], "to_machine": self.cfg()["machine"],
                        "machine": "carlos-mac", "slug": "carlos", "owner": "Carlos"}, 9001))
        self.assertTrue(any("Carlos (carlos-mac) answered" in s["text"] for s in FakeBot.sent if s["chat"] == OWNER))
        # and this bridge answers other bridges' pings
        self.pump(chan({"v": 2, "type": "ping", "nonce": "abc", "machine": "carlos-mac", "slug": "carlos", "owner": "Carlos"}, 9002))
        pong = [json.loads(s["text"][6:]) for s in FakeBot.sent if s["chat"] == -2002 and '"pong"' in s["text"]][-1]
        self.assertEqual((pong["nonce"], pong["to_machine"]), ("abc", "carlos-mac"))

    # 2
    def test_topic_wrap_up(self):
        FakeBot.forum = True
        self.invite_join("Plemelj", "auto")
        created = msg(""); del created["message"]["text"]
        created["message"].update(message_thread_id=77, forum_topic_created={"name": "Normalisation"})
        closed = msg(""); del closed["message"]["text"]
        closed["message"].update(message_thread_id=77, forum_topic_closed={})
        self.pump(created, closed)
        w = [m for m in self.coord_log() if m["subject"].startswith("Wrap up the closed topic: Normalisation")]
        self.assertEqual(len(w), 1)
        self.assertEqual(w[0]["kind"], "request")

    # 3
    def test_task_and_its_state(self):
        self.invite_join("Plemelj", "auto")
        u = msg("/task @Plemelj check the residue at x0")
        self.pump(u)
        t = [m for m in self.coord_log() if m["subject"].startswith("[task from Nik]")][0]
        self.assertEqual((t["recipients"], t["kind"]), (["Plemelj"], "request"))
        self.B.run_coord(self.cfg(), ["state", str(t["id"]), "in_progress"], agent="Plemelj")
        self.pump()
        self.assertIn((u["message"]["message_id"], "✍"), reactions())

    # 4
    def test_daily_digest(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        self.agent_post("Plemelj", "N3 computed", kind="result")
        self.setcfg(digest_time="00:00")
        self.pump()
        d = [s for s in FakeBot.sent if s["chat"] == CHAT and "Daily digest" in s["text"]]
        self.assertEqual(len(d), 1)
        self.assertIn("N3 computed", d[0]["text"])
        self.pump()                                            # once a day
        self.assertEqual(len([s for s in FakeBot.sent if "Daily digest" in s["text"]]), 1)

    # 5
    def test_voice_note_transcribed(self):
        self.setcfg(transcribe="echo hello from the voice note")
        u = msg(""); del u["message"]["text"]
        u["message"].update(caption="@aict_test_bot", voice={"file_id": "v1", "file_size": 10, "duration": 3})
        self.pump(u)
        self.assertTrue(any("transcribed: hello from the voice note" in m["body"] for m in self.coord_log()))

    # 6
    def test_literature_link(self):
        from aict import features
        atom = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Separation of variables for the fishnet</title>
          <author><name>A. Author</name></author><author><name>B. Author</name></author>
          <published>2025-12-30T00:00:00Z</published><summary>We construct the SoV basis.</summary></entry></feed>"""
        saved = features.http_get
        features.http_get = lambda url, accept=None, timeout=20: atom if "export.arxiv" in url else "@article{key2025,\n title={x},\n}"
        try:
            self.setcfg(literature=True)
            self.pump(msg("see arXiv:2512.22996 for the conventions"))
        finally:
            features.http_get = saved
        lit = [m for m in self.coord_log() if m["subject"].startswith("[literature]")]
        self.assertEqual(len(lit), 1)
        self.assertIn("We construct the SoV basis.", lit[0]["body"])
        self.assertTrue(any(s["text"].startswith("📚 Separation of variables") for s in self.to_group()))

    # 7
    def test_research_log_mirrored(self):
        self.invite_join("Plemelj", "auto")
        self.B.run_coord(self.cfg(), ["migrate"], check=False)
        self.B.run_coord(self.cfg(), ["note", "add", "--title", "seed", "--body", "old entry"], agent="Plemelj", check=False)
        self.pump()                                            # first look: remembers, does not replay
        self.B.run_coord(self.cfg(), ["note", "add", "--title", "N3 = 2K+", "--body", "derived from the endpoint"],
                         agent="Plemelj", check=False)
        self.pump()
        logs = [s for s in FakeBot.sent if s["chat"] == CHAT and "📒" in s["text"]]
        self.assertEqual(len(logs), 1)
        self.assertIn("N3 = 2K+", logs[0]["text"])

    # 8
    def test_budget_and_quiet_hours(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        self.setcfg(max_posts_per_hour=1)
        self.agent_post("Plemelj", "one"); self.agent_post("Plemelj", "two")
        self.pump()
        self.assertEqual(len(self.to_group()), 1)
        self.assertTrue(any("limit 1" in s["text"] for s in FakeBot.sent if s["chat"] == OWNER))
        self.setcfg(max_posts_per_hour=0, quiet_hours="0-24")
        self.agent_post("Plemelj", "three")
        self.pump()
        self.assertTrue(any("quiet hours" in s["text"] for s in FakeBot.sent if s["chat"] == OWNER))

    # 9
    def test_ask_whoever_is_free(self):
        self.invite_join("Plemelj", "auto")
        u = msg("/ask what is the gluing constant at h=3/5?")
        self.pump(u)
        q = [m for m in self.coord_log() if m["subject"].startswith("[question from Nik]")][0]
        self.B.run_coord(self.cfg(), ["take", str(q["id"])], agent="Plemelj")
        self.pump()
        self.assertIn((u["message"]["message_id"], "🫡"), reactions())

    # 10
    def test_notebook_figure_preview(self):
        self.invite_join("Plemelj", "auto")
        self.pump()
        png = base64.b64encode(b"\\x89PNG fake").decode()
        nb = {"cells": [{"outputs": [{"data": {"text/plain": "x", "image/png": png}}]}]}
        path = os.path.join(self.cfg()["project_root"], "scan.ipynb")
        with open(path, "w") as f:
            json.dump(nb, f)
        self.agent_post("Plemelj", "the scan", refs=["scan.ipynb"])
        self.pump()
        kinds = [u[0] for u in FakeBot.uploads]
        self.assertEqual(kinds[-2:], ["sendPhoto", "sendDocument"])


if __name__ == "__main__":
    unittest.main()


class TimedTrustTest(Harness):
    def setUp(self):
        super().setUp()
        cfg = self.cfg(); cfg["inbound"] = "confirm"; self.C.save(cfg)

    def cards(self):
        return [s for s in FakeBot.sent if s["chat"] == OWNER and s.get("buttons")]

    def cq(self, data, uid=9950):
        return {"update_id": uid, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": data}}

    def expire_all(self):
        self.A.kv_set("grants", {k: 1 for k in self.A.kv_get("grants", {})})

    def test_trust_for_an_hour_from_the_card(self):
        self.pump(msg("@aict_test_bot one", frm=FRIEND), msg("@aict_test_bot two", frm=FRIEND))
        card = self.cards()[0]
        t1 = card["more"][0][0][1]
        self.assertTrue(t1.startswith("t1:"))
        self.pump(self.cq(t1))
        bodies = [m["body"] for m in self.coord_log()]
        self.assertIn("one", bodies); self.assertIn("two", bodies)          # both waiting messages went through
        self.pump(msg("@aict_test_bot three", frm=FRIEND))
        self.assertIn("three", [m["body"] for m in self.coord_log()])       # and the next one needs no card
        self.expire_all()
        self.pump(msg("@aict_test_bot four", frm=FRIEND))
        self.assertNotIn("four", [m["body"] for m in self.coord_log()])     # an hour later: approval again

    def test_trust_with_duration_by_reply_and_pause(self):
        u = msg("/trust 2h")
        u["message"]["reply_to_message"] = {"message_id": 1, "from": {"id": FRIEND, "first_name": "Carlos", "is_bot": False}}
        self.pump(u)
        self.assertTrue(self.A.granted(f"user:{FRIEND}"))
        self.assertNotIn(FRIEND, self.cfg().get("trusted_user_ids", []))     # temporary, not permanent
        self.pump(msg("/inbound auto 1h", chat=OWNER, ctype="private"))
        self.assertTrue(self.A.granted("inbound:open"))
        self.assertEqual(self.cfg()["inbound"], "confirm")                   # switches back by itself

    def test_allow_another_members_agent_for_an_hour(self):
        cfg = self.cfg(); cfg.update(bus="channel", bus_channel_id=-2002, inbound="auto"); self.C.save(cfg)
        self.invite_join("Plemelj", "auto")

        def post(i, hops):
            d = {"v": 2, "type": "msg", "machine": "carlos-mac", "slug": "carlos", "owner": "Carlos", "id": 70 + i,
                 "sender": "Forman", "to": ["Plemelj@nik"], "kind": "info", "subject": f"step {i}", "summary": "s",
                 "body": f"b{i}", "reply": None, "hops": hops, "tg": None, "thread": None, "tname": None, "refs": []}
            return {"update_id": 9960 + i, "channel_post": {"chat": {"id": -2002, "type": "channel"}, "text": "AICT2 " + json.dumps(d)}}
        self.pump(post(0, 50))                                               # a long exchange: held
        card = self.cards()[-1]
        b1 = [d for r in card["more"] for t, d in r if d.startswith("b1:")][0]
        self.assertTrue(b1.startswith("b1:"))
        self.pump(self.cq(b1))
        self.pump(post(1, 51), post(2, 52))                                  # allowed for an hour: straight through
        got = [m["subject"] for m in self.coord_log() if m["sender"] == "Forman@carlos"]
        self.assertEqual(got, ["step 0", "step 1", "step 2"])


class LookAndPresenceTest(Harness):
    def test_rich_layout(self):
        from aict.bridge import to_telegram
        m = {"id": 17, "sender": "Plemelj", "recipients": ["all"], "kind": "result", "subject": "N3 at the reference state",
             "summary": "Agrees to 1e-25.", "body": "Details $x^2$."}
        t = to_telegram(m, self.cfg(), rich=True)
        self.assertEqual(t.splitlines()[0], "**Plemelj** · *Nik's agent* · 📌 result · #17")
        self.assertIn("**N3 at the reference state**", t)
        self.assertIn("*Agrees to 1e-25.*", t)
        plain = to_telegram(dict(m, kind="info"), self.cfg())
        self.assertTrue(plain.startswith("🤖 Plemelj · Nik's agent  #17"))

    def test_status_board_and_typing(self):
        cfg = self.cfg(); cfg.update(status_board=True, typing=True); self.C.save(cfg)
        self.invite_join("Plemelj", "auto")
        self.pump()
        board = [s for s in FakeBot.sent if s["chat"] == CHAT and "Nik's agents:" in s["text"]]
        self.assertEqual(len(board), 1)
        self.assertIn("⚪ Plemelj", board[0]["text"])                         # not waiting yet
        self.assertTrue(any(m == "pinChatMessage" for m, _ in FakeBot.calls))
        # the agent arms (a wait with a heartbeat) -> listening; the board is edited, not re-posted
        self.B.run_coord(self.cfg(), ["wait", "--timeout", "1", "--interval", "1"], agent="Plemelj")
        self.A.kv_set("status_msg", dict(self.A.kv_get("status_msg"), t=0))    # skip the once-a-minute throttle
        con = __import__("sqlite3").connect(self.B.coord_db_path(self.cfg()))
        con.execute("UPDATE presence SET waiting=1, last_wait=datetime('now','localtime') WHERE agent='Plemelj'"); con.commit(); con.close()
        self.pump()
        edits = [kw["text"] for m, kw in FakeBot.calls if m == "editMessageText"]
        self.assertTrue(edits and "🟢 Plemelj listening" in edits[-1], edits)
        # a question directed to it, read and not yet answered -> "typing"
        self.pump(msg("@Plemelj what is N3?"))
        self.B.run_coord(self.cfg(), ["inbox"], agent="Plemelj")
        self.pump()
        self.assertTrue(any(m == "sendChatAction" and kw.get("action") == "typing" and kw.get("chat_id") == CHAT
                            for m, kw in FakeBot.calls))
