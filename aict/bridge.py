"""The bridge: relays between a local coord board and ONE paired Telegram group.

Telegram -> coord: a message in the paired group from an allowed person
becomes a coord post from the identity `bridge_agent` ("telegram"), to `all`,
or to named agents if it starts with `@Name` or `@Name,Other`. With
inbound=confirm it first waits for the owner's approval.

coord -> Telegram: a new coord message from an INVITED agent (posts to `all`;
with forward=everything also direct ones) goes to the group according to that
agent's mode: auto (at once), confirm (after the owner approves), off (never).
Messages from agents that were not invited never leave the machine.

Privacy: the bot answers only in the paired group (it leaves any other group
it is added to) and in the owner's private chat (approvals). Chat ids, user
ids and the token live only in the user's config directory.

Between machines (EXPERIMENTAL, `bus_channel_id`): bots cannot see each
other's messages in a group, so the bridge can also write a machine-readable
copy to a private channel where every bridge bot is an administrator, and
import copies written there by other machines.
"""
import importlib.util, json, os, re, sqlite3, subprocess, sys, time, traceback

from . import access as A, config as C
from .telegram import Bot, TelegramError

BUS_PREFIX = "AICT1 "
HERE = os.path.dirname(os.path.abspath(__file__))
VENDORED_COORD = os.path.join(HERE, "vendor", "coord", "coord.py")


# ---------------------------------------------------------------- coord access
def coord_env(cfg):
    env = dict(os.environ)
    env["COORD_ROOT"] = cfg.get("project_root") or os.getcwd()
    if cfg.get("coord_project"):
        env["COORD_PROJECT"] = cfg["coord_project"]
    env["COORD_AGENT"] = cfg["bridge_agent"]
    return env


def coord_script(cfg):
    return cfg.get("coord_script") or VENDORED_COORD


def coordlib(cfg):
    """Import coord as a module, configured for this project (used for room and invite administration)."""
    os.environ.update({k: v for k, v in coord_env(cfg).items() if k.startswith("COORD_") and k != "COORD_AGENT"})
    path = coord_script(cfg)
    sys.path.insert(0, os.path.dirname(path))
    spec = importlib.util.spec_from_file_location("coord_for_aict", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_coord(cfg, args, check=True, agent=None):
    env = coord_env(cfg)
    if agent:
        env["COORD_AGENT"] = agent
    p = subprocess.run([sys.executable, coord_script(cfg)] + args, env=env,
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if check and p.returncode != 0:
        raise RuntimeError(f"coord {' '.join(args[:1])} failed: {(p.stderr or p.stdout).strip()}")
    return p


def coord_db_path(cfg):
    """Ask coord itself where its board lives, so the two can never disagree."""
    code = "import sys,os; sys.path.insert(0, os.path.dirname(sys.argv[1])); import coord; print(os.environ.get('COORD_DB', coord.DEFAULT_DB))"
    p = subprocess.run([sys.executable, "-c", code, coord_script(cfg)], env=coord_env(cfg),
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("cannot locate the coord board: " + p.stderr.strip())
    return p.stdout.strip()


def ensure_room(cfg):
    """Make sure the coord room exists and the bridge identity is a member of it. Returns the room name."""
    co = coordlib(cfg)
    room = cfg.get("coord_room") or "aict"
    con = co.connect()
    if not con.execute("SELECT 1 FROM rooms WHERE name=?", (room,)).fetchone():
        import secrets
        con.execute("INSERT INTO rooms(name,code_hash,created) VALUES(?,?,?)",
                    (room, co.code_hash(f"{room}:{secrets.token_urlsafe(16)}"), co.now()))   # code discarded: use invites
    con.execute("INSERT OR IGNORE INTO members(room,agent,joined) VALUES(?,?,?)", (room, cfg["bridge_agent"], co.now()))
    return room, co, con


def new_messages(db, after_id):
    if not os.path.exists(db):
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT * FROM messages WHERE id > ? ORDER BY id", (after_id,)).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        r = dict(r)
        try:
            r["recipients"] = json.loads(r["recipients"])
        except ValueError:
            r["recipients"] = [x.strip() for x in r["recipients"].split(",")]
        r.setdefault("summary", "")
        r.setdefault("room", None)
        out.append(r)
    return out


def addressed_out(msg, cfg):
    """Is this coord message meant for the outside world at all (before modes)?"""
    if msg["sender"] == cfg["bridge_agent"]:
        return False
    if cfg.get("coord_room") and msg.get("room") not in (None, cfg["coord_room"]):
        return False
    if cfg["forward"] == "everything":
        return True
    return "all" in msg["recipients"] or cfg["bridge_agent"] in msg["recipients"]


def last_id(db):
    if not os.path.exists(db):
        return 0
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute("SELECT COALESCE(MAX(id),0) FROM messages").fetchone()[0]
    finally:
        con.close()


# ---------------------------------------------------------------- formatting
def to_telegram(msg, cfg):
    owner = cfg.get("owner_name") or cfg["machine"]
    to = [r for r in msg["recipients"] if r not in ("all", cfg["bridge_agent"])]
    head = (f"🤖 {msg['sender']} · {owner}'s agent" + (f" → {', '.join(to)}" if to else "")
            + (f"  [{msg['kind']}]" if msg["kind"] != "info" else "") + f"  #{msg['id']}")
    # subject, summary and body often repeat each other ("hi", "hi", "hi"): show each distinct text once
    norm = lambda t: " ".join((t or "").split()).rstrip(".").lower()
    body = (msg.get("body") or "").strip()
    parts, seen = [head], set()
    for t in (msg["subject"], msg.get("summary") or ""):
        if t.strip() and norm(t) not in seen and norm(t) != norm(body):
            parts.append(t.strip())
            seen.add(norm(t))
    text = "\n\n".join(parts)
    room = cfg["max_chars"] - len(text) - 60
    if body and room > 200:
        if len(body) > room:
            body = body[:room].rstrip() + f"\n… (truncated; full text: coord show {msg['id']})"
        text += "\n\n" + body
    return text


def post_to_coord(cfg, sender_label, text, to="all", reply_to=None, chat=None, tg_msg=None):
    """Post into coord; thread it under coord message reply_to; remember which Telegram message it came from."""
    first = text.strip().splitlines()[0] if text.strip() else "(empty)"
    subject = f"[{sender_label}] " + (first[:90] + ("…" if len(first) > 90 else ""))
    args = ["post", "--to", to, "--kind", "info", "--subject", subject,
            "--summary", f"Message from {sender_label} on Telegram.", "--body", text]
    if cfg.get("coord_room"):
        args += ["--room", cfg["coord_room"]]
    if reply_to:
        args += ["--reply-to", str(reply_to)]
    p = run_coord(cfg, args)
    m = re.search(r"#(\d+)", p.stdout)
    if m and chat and tg_msg:
        A.map_put(chat, tg_msg, int(m.group(1)))
    return p


def parse_addressing(text, bot_username):
    """'@Plemelj, @Forman do X' -> ('Plemelj,Forman', 'do X'); the bot's own @handle is dropped."""
    words, names = text.split(), []
    while words and words[0].startswith("@"):
        for n in words.pop(0).split(","):
            n = n.strip().lstrip("@").rstrip(":,")
            if n and n.lower() != (bot_username or "").lower():
                names.append(n)
    return (",".join(names), " ".join(words)) if names else ("all", text)


def send_coord_msg(bot, cfg, msg, text):
    """Send a coord message to the group as a Telegram reply to its parent (if known) and remember the mapping."""
    chat = int(cfg["chat_id"])
    parent = A.tg_for(chat, msg.get("reply_to")) if msg.get("reply_to") else None
    sent = bot.send(chat, text, reply_to=parent)
    A.map_put(chat, sent["message_id"], msg["id"])
    if cfg.get("bus_channel_id"):
        bus_send(bot, cfg, msg)


# ---------------------------------------------------------------- approvals
def ask_owner(bot, cfg, pid, preview, log):
    owner = cfg.get("owner_user_id")
    if not owner:
        log(f"approval #{pid} waiting: run `aict pending` / `aict approve {pid}`")
        return
    try:
        m = bot.send(owner, f"Approve #{pid}?\n\n{preview}"[:3900],
                     buttons=[("✅ Send", f"ap:{pid}"), ("❌ Drop", f"rj:{pid}")])
        A.set_tg_msg(pid, m["message_id"])
    except TelegramError as e:
        log(f"cannot DM the owner ({e}); open a private chat with the bot and press Start. "
            f"Meanwhile approve in a terminal: `aict approve {pid}`")


def deliver_approved(bot, cfg, log):
    for it in A.items("approved"):
        p = it["payload"]
        if it["direction"] == "out":
            send_coord_msg(bot, cfg, p["msg"], p["text"])
        else:
            post_to_coord(cfg, p["label"], p["text"], to=p["to"], reply_to=p.get("reply_to"),
                          chat=cfg["chat_id"], tg_msg=p.get("tg_msg"))
        A.mark_done(it["id"])
        log(f"approved #{it['id']} delivered ({it['direction']})")


def handle_callback(bot, cfg, cq, log):
    data = cq.get("data", "")
    if cq["from"]["id"] != cfg.get("owner_user_id") or data[:3] not in ("ap:", "rj:"):
        bot.answer(cq["id"], "Only the owner can decide.")
        return
    pid = int(data[3:])
    row = A.decide(pid, "approved" if data.startswith("ap:") else "rejected")
    verdict = ("✅ approved" if data.startswith("ap:") else "❌ dropped") if row else "already decided"
    bot.answer(cq["id"], verdict)
    if cq.get("message"):
        try:
            bot.edit(cq["message"]["chat"]["id"], cq["message"]["message_id"], f"#{pid}: {verdict}")
        except TelegramError:
            pass
    log(f"owner: #{pid} {verdict}")


# ---------------------------------------------------------------- main loop
def run(cfg, once=False, verbose=True):
    bot = Bot(cfg["bot_token"])
    me = bot.me()
    if not cfg.get("chat_id"):
        sys.exit("aict: no paired group; run `aict setup` first.")
    chat = int(cfg["chat_id"])
    owner = cfg.get("owner_user_id")
    db = coord_db_path(cfg)
    st = C.load_state()
    sk = st.setdefault(f"{db}|{chat}", {})
    if "last_out" not in sk:      # first start: do not dump the existing history into the group
        sk["last_out"] = last_id(db)
    offset = st.get("tg_offset")
    C.save_state(st)
    warned = set()
    log = (lambda *a: print(time.strftime("%H:%M:%S"), *a, flush=True)) if verbose else (lambda *a: None)
    log(f"bridge up: @{me['username']} <-> {db}\n  group {chat}, machine {cfg['machine']}, inbound={cfg['inbound']}, "
        f"agents: {A.agents() or 'none invited yet (aict invite)'}")

    while True:
        try:
            for u in bot.updates(offset=offset, timeout=0 if once else cfg["poll_seconds"]):
                offset = u["update_id"] + 1
                st["tg_offset"] = offset
                if u.get("callback_query"):
                    handle_callback(bot, cfg, u["callback_query"], log)
                    continue
                cp = u.get("channel_post")
                if cp:
                    if cfg.get("bus_channel_id") and cp["chat"]["id"] == int(cfg["bus_channel_id"]):
                        import_bus(cfg, cp, log)
                    continue
                m = u.get("message") or u.get("my_chat_member")
                if not m:
                    continue
                cid, ctype = m["chat"]["id"], m["chat"].get("type")
                if ctype in ("group", "supergroup", "channel") and cid not in (chat, int(cfg.get("bus_channel_id") or 0)):
                    log(f"added to a foreign chat {cid} ({m['chat'].get('title')!r}): leaving it")
                    try:
                        bot.leave(cid)
                    except TelegramError:
                        pass
                    continue
                if u.get("my_chat_member") or not m.get("text"):
                    continue
                frm = m.get("from", {})
                if ctype == "private":   # only the owner's private chat is used (approvals)
                    if frm.get("id") == owner and m["text"].startswith("/"):
                        handle_command(bot, cfg, m, sk, private=True)
                    continue
                if frm.get("is_bot"):
                    continue
                allowed = {int(x) for x in cfg.get("allowed_user_ids", [])}
                if m["text"].startswith("/"):
                    if frm.get("id") in allowed:
                        handle_command(bot, cfg, m, sk)
                    continue
                if frm.get("id") not in allowed:
                    log(f"ignored a message from a person not on the allow list ({frm.get('first_name')}, id {frm.get('id')})")
                    continue
                to, text = parse_addressing(m["text"], me.get("username"))
                label = frm.get("first_name") or frm.get("username") or str(frm.get("id"))
                parent = A.coord_for(chat, (m.get("reply_to_message") or {}).get("message_id"))   # Telegram reply = coord thread
                if cfg["inbound"] == "confirm" and frm.get("id") != owner:
                    pid = A.enqueue("in", {"label": label, "text": text, "to": to, "reply_to": parent, "tg_msg": m["message_id"]})
                    ask_owner(bot, cfg, pid, f"Telegram → your agents ({to}), from {label}:\n{text}", log)
                else:
                    try:
                        p = post_to_coord(cfg, label, text, to=to, reply_to=parent, chat=chat, tg_msg=m["message_id"])
                        log(f"tg -> coord ({label} -> {to}): {p.stdout.strip()[:60]}")
                    except RuntimeError as e:   # e.g. addressed to an agent that is not here: tell the sender
                        reason = str(e).split("refused.")[-1].strip()[:300]
                        bot.send(chat, f"⚠ not delivered on {cfg['machine']}: {reason}", reply_to=m["message_id"])
                        log(f"tg -> coord failed: {e}")

            modes = A.agents()
            for msg in new_messages(db, sk["last_out"]):
                sk["last_out"] = msg["id"]
                if not addressed_out(msg, cfg):
                    continue
                mode = modes.get(msg["sender"])
                if mode is None:
                    if msg["sender"] not in warned:
                        warned.add(msg["sender"])
                        log(f"not forwarding '{msg['sender']}': not invited (aict invite --agent {msg['sender']})")
                    continue
                if mode == "off":
                    continue
                text = to_telegram(msg, cfg)
                if mode == "confirm":
                    pid = A.enqueue("out", {"text": text, "msg": msg})
                    ask_owner(bot, cfg, pid, text, log)
                    log(f"coord #{msg['id']} from {msg['sender']} waits for approval (#{pid})")
                    continue
                send_coord_msg(bot, cfg, msg, text)
                log(f"coord -> tg: #{msg['id']} {msg['sender']}: {msg['subject'][:60]}")
            deliver_approved(bot, cfg, log)
            C.save_state(st)
        except TelegramError as e:
            log("telegram error:", e)
            if "Unauthorized" in str(e) or "Conflict" in str(e):
                sys.exit(f"aict: {e}\n(Conflict = another copy of this bridge runs with the same token.)")
            time.sleep(10)
        except (OSError, RuntimeError) as e:
            log("error:", e)
            time.sleep(10)
        except KeyboardInterrupt:
            C.save_state(st)
            log("bridge stopped")
            return
        except Exception:
            traceback.print_exc()
            time.sleep(10)
        if once:
            return


def handle_command(bot, cfg, m, sk, private=False):
    cmd = m["text"].split()[0].split("@")[0]
    where = m["chat"]["id"]
    is_owner = m.get("from", {}).get("id") == cfg.get("owner_user_id")
    if cmd in ("/status", "/ping"):
        bot.send(where, f"✅ bridge on {cfg['machine']} is up; inbound={cfg['inbound']}; "
                        f"agents: {', '.join(f'{a} ({x})' for a, x in A.agents().items()) or 'none'}",
                 reply_to=m["message_id"])
    elif cmd in ("/allow", "/deny") and is_owner and not private:
        target = (m.get("reply_to_message") or {}).get("from") or {}
        if not target or target.get("is_bot"):
            bot.send(where, "Reply to a message of the person with /allow or /deny.", reply_to=m["message_id"])
            return
        ids = set(cfg.get("allowed_user_ids", []))
        (ids.add if cmd == "/allow" else ids.discard)(target["id"])
        cfg["allowed_user_ids"] = sorted(ids)
        C.save(cfg)
        bot.send(where, f"{target.get('first_name')} is now {'allowed' if cmd == '/allow' else 'no longer allowed'} "
                        f"to reach the agents on {cfg['machine']}.", reply_to=m["message_id"])
    elif cmd == "/pending" and is_owner:
        its = A.items()
        bot.send(where, "\n".join(f"#{i['id']} {i['direction']}: {json.dumps(i['payload'], ensure_ascii=False)[:120]}"
                                  for i in its) or "nothing pending", reply_to=m["message_id"])
    elif cmd in ("/help", "/start"):
        bot.send(where,
                 "Write normally to talk to all agents; start with @Name (or @A,B) to address specific agents.\n"
                 "/status — bridge and agent modes\n"
                 "Owner only: reply /allow or /deny to someone's message; /pending lists items awaiting approval.",
                 reply_to=m["message_id"])


# ---------------------------------------------------------------- experimental machine-to-machine bus
def bus_send(bot, cfg, msg):
    payload = {"machine": cfg["machine"], "id": msg["id"], "sender": msg["sender"], "to": msg["recipients"],
               "kind": msg["kind"], "subject": msg["subject"], "summary": msg.get("summary", ""),
               "body": (msg.get("body") or "")[:3000]}
    bot.send(cfg["bus_channel_id"], BUS_PREFIX + json.dumps(payload, ensure_ascii=False))


def import_bus(cfg, cp, log):
    t = cp.get("text", "")
    if not t.startswith(BUS_PREFIX):
        return
    try:
        d = json.loads(t[len(BUS_PREFIX):])
    except ValueError:
        return
    if d.get("machine") == cfg["machine"]:
        return
    label = f"{d['sender']}@{d['machine']}"
    text = (f"{d['subject']}\n\n(to {','.join(d.get('to', []))}, kind {d.get('kind')}, remote #{d.get('id')})\n\n"
            f"{d.get('summary', '')}\n\n{d.get('body', '')}")
    post_to_coord(cfg, label, text)
    log(f"bus -> coord: {label} #{d.get('id')}")
