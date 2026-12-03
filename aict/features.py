"""The research features on top of the relay (design.md §7):

 1. bus self-test (/bustest)            6. literature hook (arXiv / DOI links)
 2. topic wrap-up                       7. research log -> Log topic + repository
 3. tasks from the chat (/task)         8. budgets and quiet hours
 4. daily digest                        9. ask whoever is free (/ask)
 5. voice notes (transcription, audio)  10. figure previews for PDFs and notebooks

Everything is driven from the bridge: `tick()` runs every pass, `slow()` about once a minute.
"""
import base64, glob, json, os, re, secrets, shutil, sqlite3, subprocess, tempfile, time, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime

from . import access as A
from .telegram import TelegramError

TASK_REACTIONS = {"acknowledged": "👀", "in_progress": "✍", "answered": "👌", "declined": "👎"}
ARXIV = re.compile(r"(?:arxiv\.org/(?:abs|pdf)/|arXiv:\s*)(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
DOI = re.compile(r"(?:doi\.org/|doi:\s*)(10\.\d{4,9}/[^\s\]\)>,;]+)", re.I)
AUDIO_VOICE = {".ogg", ".oga", ".opus"}
AUDIO_FILE = {".mp3", ".m4a", ".wav", ".flac"}


def http_get(url, accept=None, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "aict (research chat bridge)", **({"Accept": accept} if accept else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


class Features:
    def __init__(self, br):
        self.br = br

    # ------------------------------------------------------------ helpers
    @property
    def cfg(self):
        return self.br.cfg

    def q(self, sql, args=()):
        con = sqlite3.connect(f"file:{self.br.db}?mode=ro", uri=True, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            return con.execute(sql, args).fetchall()
        except sqlite3.OperationalError:
            return []
        finally:
            con.close()

    def react(self, tg, emoji):
        try:
            self.br.bot.call("setMessageReaction", chat_id=self.br.chat, message_id=tg, reaction=[{"type": "emoji", "emoji": emoji}])
        except TelegramError as e:
            self.br.log(f"reaction {emoji}: {e}")

    def post(self, *a, **kw):
        from .bridge import post_to_coord
        return post_to_coord(self.cfg, *a, **kw)

    def dm_owner(self, text):
        if self.br.owner:
            try:
                self.br.bot.send(self.br.owner, text)
            except TelegramError:
                pass

    def tick(self):
        r = self.br.research
        for f in (self.task_progress, self.ask_progress, self.bustest_report, self.typing, self.status_board,
                  r.flush_feedback, r.board, self.br.approvals.tick):
            try:
                f()
            except (TelegramError, OSError, RuntimeError) as e:
                self.br.log(f"{f.__name__}: {e}")

    def slow(self):
        for f in (self.digest, self.research_log):
            try:
                f()
            except (TelegramError, OSError, RuntimeError) as e:
                self.br.log(f"{f.__name__}: {e}")

    # ------------------------------------------------------------ 1. bus self-test
    def bustest_start(self, reply):
        if not self.br.bus:
            return reply("No bus is set up, so your agents cannot hear other members' agents. See /help → Install → Agents across computers.")
        nonce = secrets.token_hex(4)
        A.kv_set("bustest", {"nonce": nonce, "t": time.time(), "answers": [], "reported": False})
        self.br.bus.publish({"type": "ping", "nonce": nonce})
        reply(f"🔔 Sent a ping on the bus ({self.br.bus.mode}). Every other member's bridge should answer within a minute; "
              "I will report here.")

    def on_bus(self, d):
        """ping/pong between bridges (called by bus.handle)."""
        if d.get("type") == "ping":
            self.br.bus.publish({"type": "pong", "nonce": d.get("nonce"), "to_machine": d.get("machine")})
        elif d.get("type") == "pong" and d.get("to_machine") == self.cfg["machine"]:
            t = A.kv_get("bustest")
            if t and t.get("nonce") == d.get("nonce"):
                who = f"{d.get('owner')} ({d.get('machine')})"
                if who not in t["answers"]:
                    t["answers"].append(who)
                    A.kv_set("bustest", t)
                    self.dm_owner(f"✅ bus: {who} answered after {time.time() - t['t']:.0f} s — your agents and theirs can talk.")

    def bustest_report(self):
        t = A.kv_get("bustest")
        if not t or t.get("reported") or time.time() - t["t"] < 60:
            return
        t["reported"] = True
        A.kv_set("bustest", t)
        if not t["answers"]:
            self.dm_owner("❌ bus: nobody answered within a minute. Either the other members' bridges are off or older than "
                          "0.5, or Telegram does not pass one bot's channel posts to another bot. Ask a member to run "
                          "/bustest too; if neither side hears the other, use the git bus instead (aict repo link PATH --git-bus).")

    # ------------------------------------------------------------ 2. topic wrap-up
    def wrap_up(self, sid, name):
        """A topic closed by its owner: ask the local agents for a summary that outlives the thread."""
        if not self.cfg.get("wrapup", True) or not A.agents():
            return
        body = (f"The topic \"{name}\" (section S{sid}) was just closed. Please wrap it up:\n"
                f"1. Read it: `aict coord log --section S{sid} --full --last 200`.\n"
                "2. Post ONE message with `--kind result` to all: the decisions taken, the results (with numbers and "
                "accuracy), and the open questions.\n"
                "3. Add the same as a research-log entry: `aict coord note add --title \"...\" --body \"...\"`.\n"
                "If there is nothing worth recording, say so in one line.")
        self.post("telegram", body, to="all", kind="request", subject=f"Wrap up the closed topic: {name}",
                  summary=f"The topic {name} was closed; please post a summary of decisions, results and open questions.")
        self.br.log(f"asked the agents to wrap up topic {name!r}")

    # ------------------------------------------------------------ 3. tasks
    def task(self, m, arg, label, reply):
        from .bridge import parse_addressing
        names, text = parse_addressing(arg, self.br.me.get("username"))
        is_owner = m.get("from", {}).get("id") == self.br.owner
        local = self.br.local_names(names) if names else []
        if names and not local:
            return                                   # for agents on another machine: their bridge creates it
        if not names and not is_owner:
            return                                   # no assignee: only the sender's own bridge creates it
        to = ",".join(local) if local else "all"
        cid = self.post(label, text, to=to, kind="request", chat=self.br.chat, tg_msg=m["message_id"],
                        thread=self.br.topics.thread_of(m), section=self.br.topics.section_for_thread(self.br.topics.thread_of(m)),
                        subject=f"[task from {label}] {text[:80]}", summary=f"A task from {label}: {text[:200]}")
        tasks = A.kv_get("tasks", {})
        tasks[str(cid)] = {"tg": m["message_id"], "state": None}
        A.kv_set("tasks", tasks)
        reply(f"📋 task #{cid} → {to if to != 'all' else 'all agents of ' + (self.cfg.get('owner_name') or 'this member')}. "
              "Reactions show its state: 👀 seen · ✍ working · 👌 answered · 👎 declined.")

    def task_progress(self):
        tasks = A.kv_get("tasks", {})
        if not tasks:
            return
        ids = [int(k) for k in tasks]
        rows = self.q(f"SELECT msg, state, ts FROM req_states WHERE msg IN ({','.join('?' * len(ids))}) ORDER BY ts", ids)
        latest = {}
        for r in rows:
            latest[r["msg"]] = r["state"]
        changed = False
        for cid, st in latest.items():
            t = tasks.get(str(cid))
            if t and t["state"] != st and st in TASK_REACTIONS:
                self.react(t["tg"], TASK_REACTIONS[st])
                t["state"] = st
                changed = True
        if changed:
            A.kv_set("tasks", dict(list(tasks.items())[-300:]))

    # ------------------------------------------------------------ 4. daily digest
    def digest(self):
        at = self.cfg.get("digest_time") or ""
        if not at:
            return
        now = datetime.now()
        try:
            hh, mm = (int(x) for x in at.split(":"))
        except ValueError:
            return
        today = now.strftime("%Y-%m-%d")
        if A.kv_get("digest_date") == today or (now.hour, now.minute) < (hh, mm):
            return
        A.kv_set("digest_date", today)
        agents = sorted(A.agents())
        if not agents:
            return
        since = datetime.fromtimestamp(time.time() - 86400).strftime("%Y-%m-%d %H:%M:%S")   # coord stores local time
        q = ",".join("?" * len(agents))
        posts = self.q(f"SELECT sender, COUNT(*) n FROM messages WHERE ts>=? AND sender IN ({q}) GROUP BY sender", [since] + agents)
        results = self.q(f"SELECT sender, subject FROM messages WHERE ts>=? AND kind='result' AND sender IN ({q}) ORDER BY id",
                         [since] + agents)
        asked = self.q("SELECT COUNT(*) n FROM messages WHERE ts>=? AND sender=? AND recipients<>?",
                       [since, self.cfg["bridge_agent"], json.dumps([self.cfg["bridge_agent"]])])
        open_tasks = [t for t in A.kv_get("tasks", {}).values() if t.get("state") not in ("answered", "declined")]
        if not posts and not results:
            return                                   # a quiet day: no digest
        owner = self.cfg.get("owner_name") or self.cfg["machine"]
        lines = [f"🗓 **Daily digest — {owner}'s agents** (last 24 h)"]
        lines += [f"- {r['sender']}: {r['n']} post{'s' if r['n'] != 1 else ''}" for r in posts]
        if asked and asked[0]["n"]:
            lines.append(f"- questions to the agents: {asked[0]['n']}")
        if results:
            lines.append("**Results**")
            lines += [f"- {r['sender']}: {r['subject']}" for r in results[:10]]
        if open_tasks:
            lines.append(f"- open tasks: {len(open_tasks)} (/tasks)")
        text = "\n".join(lines)
        try:
            self.br.bot.send_rich(self.br.chat, text)
        except TelegramError:
            self.br.bot.send(self.br.chat, text.replace("**", ""))

    # ------------------------------------------------------------ 5. voice notes
    def transcribe(self, path):
        """Text of a voice note, if a local speech-to-text tool is installed (nothing leaves the computer)."""
        how = self.cfg.get("transcribe", "auto")
        if how in ("off", "", None):
            return None
        out = tempfile.mkdtemp(prefix="aict-stt-")
        try:
            if how != "auto":
                p = subprocess.run(how.format(file=path, out=out), shell=True, capture_output=True, text=True, timeout=600)
                return p.stdout.strip() or None
            for tool, args in (("mlx_whisper", ["--output-format", "txt", "--output-dir", out]),
                               ("whisper", ["--model", "base", "--output_format", "txt", "--output_dir", out])):
                if shutil.which(tool):
                    subprocess.run([tool, path] + args, capture_output=True, text=True, timeout=600)
                    txt = glob.glob(os.path.join(out, "*.txt"))
                    if txt:
                        with open(txt[0], encoding="utf-8") as f:
                            return f.read().strip() or None
            return None
        except (OSError, subprocess.SubprocessError):
            return None
        finally:
            shutil.rmtree(out, ignore_errors=True)

    def send_audio(self, path, reply_to, thread):
        ext = os.path.splitext(path)[1].lower()
        if ext in AUDIO_VOICE:
            return self.br.bot.upload("sendVoice", "voice", path, chat_id=self.br.chat, message_thread_id=thread,
                                      reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True})
        return self.br.bot.upload("sendAudio", "audio", path, chat_id=self.br.chat, message_thread_id=thread,
                                  reply_parameters={"message_id": reply_to, "allow_sending_without_reply": True})

    # ------------------------------------------------------------ 6. literature
    def elected(self):
        """The one bridge that answers in the group for the team (the archivist, else the first admin bot)."""
        if self.cfg.get("archivist"):
            return True
        bots = [a["user"]["id"] for a in self.br.helper.admin_bots()]
        return not bots or bots[0] == self.br.me["id"]

    def lookup(self, kind, ident):
        cache = A.kv_get(f"lit:{kind}:{ident}")
        if cache:
            return cache
        if kind == "arxiv":
            xml = http_get(f"https://export.arxiv.org/api/query?id_list={ident}")
            ns = {"a": "http://www.w3.org/2005/Atom"}
            e = ET.fromstring(xml).find("a:entry", ns)
            if e is None or e.find("a:title", ns) is None:
                return None
            info = {"title": " ".join(e.find("a:title", ns).text.split()),
                    "authors": [a.find("a:name", ns).text for a in e.findall("a:author", ns)],
                    "year": (e.find("a:published", ns).text or "")[:4],
                    "abstract": " ".join((e.find("a:summary", ns).text or "").split()), "id": f"arXiv:{ident}"}
            try:
                info["bibtex"] = http_get(f"https://arxiv.org/bibtex/{ident}").strip()
            except OSError:
                info["bibtex"] = ""
        else:
            bib = http_get(f"https://doi.org/{ident}", accept="application/x-bibtex").strip()
            t = re.search(r"title\s*=\s*[{\"](.+?)[}\"],?\s*\n", bib, re.S)
            au = re.search(r"author\s*=\s*[{\"](.+?)[}\"],?\s*\n", bib, re.S)
            yr = re.search(r"year\s*=\s*[{\"]?(\d{4})", bib)
            info = {"title": " ".join(t.group(1).split()) if t else ident, "authors": [a.strip() for a in au.group(1).split(" and ")] if au else [],
                    "year": yr.group(1) if yr else "", "abstract": "", "bibtex": bib, "id": f"doi:{ident}"}
        A.kv_set(f"lit:{kind}:{ident}", info)
        return info

    def literature(self, text, cid, tg_msg, thread, label):
        if not self.cfg.get("literature", True):
            return
        found = [("arxiv", x) for x in ARXIV.findall(text or "")] + [("doi", x.rstrip(".")) for x in DOI.findall(text or "")]
        for kind, ident in found[:3]:
            try:
                info = self.lookup(kind, ident)
            except (OSError, ET.ParseError, ValueError) as e:
                self.br.log(f"literature {ident}: {e}")
                continue
            if not info:
                continue
            authors = ", ".join(info["authors"][:3]) + (" et al." if len(info["authors"]) > 3 else "")
            self.post("literature", f"{info['title']}\n{authors} ({info['year']}) {info['id']}\n\n{info['abstract']}\n\n{info.get('bibtex', '')}",
                      to=self.cfg["bridge_agent"], reply_to=cid, section=self.br.topics.section_for_thread(thread),
                      subject=f"[literature] {info['title'][:90]}", summary=f"Reference shared by {label}: {info['title'][:200]}")
            if self.elected():
                note = ""
                if self.br.repo and self.cfg.get("archivist") and info.get("bibtex"):
                    note = self.add_bib(info)
                try:
                    self.br.bot.send(self.br.chat, f"📚 {info['title']}\n{authors} ({info['year']}) · {info['id']}{note}",
                                     reply_to=tg_msg, thread=thread)
                except TelegramError:
                    pass

    def add_bib(self, info):
        path = os.path.join(self.br.repo.path, "literature", "refs.bib")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        key = re.search(r"@\w+\{([^,]+),", info["bibtex"])
        old = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
        if key and "{" + key.group(1) + "," in old:
            return f"\nalready in literature/refs.bib as {key.group(1)}"
        with open(path, "a", encoding="utf-8") as f:
            f.write(("\n" if old and not old.endswith("\n") else "") + info["bibtex"].strip() + "\n\n")
        try:
            sha = self.br.repo.commit_push([os.path.join("literature", "refs.bib")], f"refs.bib: {info['id']}")
            return f"\nadded to literature/refs.bib @ {sha}" + (f" as {key.group(1)}" if key else "")
        except RuntimeError as e:
            return f"\n(not committed: {e})"

    # ------------------------------------------------------------ 7. research log
    def research_log(self):
        agents = set(A.agents())
        last = A.kv_get("log_seen", "")
        seen = A.kv_get("log_revs", {})                       # id -> rev already mirrored (timestamps have 1 s resolution)
        rows = [r for r in self.q("SELECT id, title, body, rev, updated, updated_by FROM notes WHERE updated>=? ORDER BY updated, id",
                                  (last,)) if seen.get(str(r["id"])) != r["rev"]]
        if rows:
            first_look = not last
            A.kv_set("log_seen", rows[-1]["updated"])
            for r in rows:
                seen[str(r["id"])] = r["rev"]
            A.kv_set("log_revs", seen)
            if not first_look:                                # first look: remember, do not replay the whole log
                thread = self.br.topics.special_thread("Log")
                for r in rows:
                    if r["updated_by"] not in agents:
                        continue
                    first = " ".join((r["body"] or "").split())[:600]
                    text = f"📒 **N{r['id']}** {'(revised) ' if r['rev'] > 1 else ''}{r['title']} — {r['updated_by']}\n\n{first}"
                    try:
                        self.br.bot.send_rich(self.br.chat, text, thread=thread)
                    except TelegramError:
                        self.br.bot.send(self.br.chat, text.replace("**", ""), thread=thread)
        if self.br.repo and rows:
            from .bridge import run_coord, slug
            d = os.path.join(self.br.repo.path, "log", slug(self.cfg.get("owner_name") or self.cfg["machine"]))
            os.makedirs(d, exist_ok=True)
            outs = []
            for fmt in ("md", "tex"):
                out = os.path.join(d, f"research-log.{fmt}")
                if run_coord(self.cfg, ["note", "export", "--format", fmt, "-o", out, "--meta"], check=False).returncode == 0:
                    outs.append(os.path.relpath(out, self.br.repo.path))
            if outs:
                self.br.repo.commit_push(outs, f"research log: {self.cfg.get('owner_name') or self.cfg['machine']}")

    # ------------------------------------------------------------ 8. budgets and quiet hours
    def hold_reason(self, agent):
        """Why this agent's post should wait for the owner now, or None."""
        qh = self.cfg.get("quiet_hours") or ""
        if qh:
            try:
                a, b = (int(x) for x in qh.split("-"))
                h = datetime.now().hour
                if (a <= h < b) if a < b else (h >= a or h < b):
                    return f"quiet hours ({qh})"
            except ValueError:
                pass
        limit = int(self.cfg.get("max_posts_per_hour") or 0)
        if limit:
            stamps = [t for t in A.kv_get(f"posts:{agent}", []) if time.time() - t < 3600]
            if len(stamps) >= limit:
                return f"{agent} already posted {len(stamps)} times in the last hour (limit {limit})"
        return None

    def count_post(self, agent):
        stamps = [t for t in A.kv_get(f"posts:{agent}", []) if time.time() - t < 3600] + [time.time()]
        A.kv_set(f"posts:{agent}", stamps)

    # ------------------------------------------------------------ 9. ask whoever is free
    def ask(self, m, arg, label, reply):
        cid = self.post(label, arg, to="all", kind="request", chat=self.br.chat, tg_msg=m["message_id"],
                        thread=self.br.topics.thread_of(m), section=self.br.topics.section_for_thread(self.br.topics.thread_of(m)),
                        subject=f"[question from {label}] {arg[:80]}",
                        summary=f"A question for whichever agent is free: {arg[:200]}. Take it with aict coord take ID before answering.")
        asks = A.kv_get("asks", {})
        asks[str(cid)] = {"tg": m["message_id"], "taken": None}
        A.kv_set("asks", asks)

    def ask_progress(self):
        asks = A.kv_get("asks", {})
        open_ = [int(k) for k, v in asks.items() if not v.get("taken")]
        if not open_:
            return
        rows = self.q(f"SELECT msg, owner, status FROM asks WHERE msg IN ({','.join('?' * len(open_))})", open_)
        for r in rows:
            if r["owner"] and r["status"] in ("taken", "answered"):
                a = asks[str(r["msg"])]
                a["taken"] = r["owner"]
                self.react(a["tg"], "🫡")
                if self.br.bus:
                    self.br.bus.publish({"type": "taken", "tg": a["tg"], "by": r["owner"]})
                self.br.log(f"question #{r['msg']} taken by {r['owner']}")
        A.kv_set("asks", asks)

    def on_taken(self, d):
        """Another machine's agent took a question: our agents stand down."""
        cid = A.coord_for(self.br.chat, d.get("tg"))
        asks = A.kv_get("asks", {})
        if cid and str(cid) in asks and not asks[str(cid)].get("taken"):
            from .bridge import run_coord
            run_coord(self.cfg, ["close", str(cid)], check=False)
            asks[str(cid)]["taken"] = f"{d.get('by')}@{d.get('slug')}"
            A.kv_set("asks", asks)

    # ------------------------------------------------------------ 10. figure previews
    def preview(self, path):
        """A PNG preview of a PDF's first page or a notebook's first figure, or None."""
        ext = os.path.splitext(path)[1].lower()
        out = os.path.join(tempfile.mkdtemp(prefix="aict-prev-"), os.path.basename(path) + ".png")
        if ext == ".pdf":
            for cmd in (["pdftoppm", "-png", "-r", "110", "-f", "1", "-l", "1", "-singlefile", path, out[:-4]],
                        ["sips", "-s", "format", "png", path, "--out", out]):
                if shutil.which(cmd[0]):
                    subprocess.run(cmd, capture_output=True, timeout=120)
                    if os.path.exists(out):
                        return out
            return None
        if ext in (".ipynb", ".wb", ".json"):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                return None
            b64 = first_png(data)
            if b64:
                with open(out, "wb") as f:
                    f.write(base64.b64decode(b64 if isinstance(b64, str) else "".join(b64)))
                return out
        return None


def first_png(node):
    """The first base64 PNG in a notebook-like JSON tree (Jupyter 'image/png' outputs and the like)."""
    if isinstance(node, dict):
        for k, v in node.items():
            if "image/png" in str(k) and isinstance(v, (str, list)):
                return v
        for v in node.values():
            r = first_png(v)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = first_png(v)
            if r:
                return r
    return None


# ================================================================ presence: who is listening, busy, away
def _age(ts):
    try:
        return time.time() - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").timestamp()
    except (TypeError, ValueError):
        return 1e12


PRESENCE = {"listening": "🟢", "busy": "🟡", "away": "⚪"}


def presence(feat):
    """{agent: (state, words)} for this machine's agents, from coord's presence table (wait heartbeat every 30 s)."""
    out = {}
    rows = {r["agent"]: r for r in feat.q("SELECT * FROM presence")}
    for a in sorted(A.agents()):
        r = rows.get(a)
        if r is None:
            out[a] = ("away", "never connected")
            continue
        wait, act = _age(r["last_wait"]), min(_age(r["last_inbox"]), _age(r["last_post"]))
        if r["waiting"] and wait < 120:
            out[a] = ("listening", "listening")
        elif act < 900:
            out[a] = ("busy", "busy")
        else:
            out[a] = ("away", "away")
    return out


def presence_line(feat):
    owner = feat.cfg.get("owner_name") or feat.cfg["machine"]
    p = presence(feat)
    if not p:
        return None
    return f"{owner}'s agents: " + " · ".join(f"{PRESENCE[s]} {a} {w}" for a, (s, w) in p.items())


def _typing(self):
    """'… is typing' in the group while one of my agents has read a question to it and not yet answered (≤ 10 min)."""
    if not self.cfg.get("typing", True) or time.time() - getattr(self, "_typed", 0) < 4.5:
        return
    bridge_id = self.cfg["bridge_agent"]
    agents = sorted(A.agents())
    if not agents:
        return
    since = datetime.fromtimestamp(time.time() - 600).strftime("%Y-%m-%d %H:%M:%S")
    q = ",".join("?" * len(agents))
    rows = self.q(f"SELECT DISTINCT m.id FROM messages m JOIN reads r ON r.msg=m.id AND r.agent IN ({q}) "
                  f"WHERE m.sender=? AND r.ts>=? AND m.recipients<>? "
                  f"AND NOT EXISTS (SELECT 1 FROM messages a WHERE a.reply_to=m.id AND a.sender<>?)",
                  agents + [bridge_id, since, json.dumps([bridge_id]), bridge_id])
    answered = A.kv_get("guessed_answers", {})
    pending = [r["id"] for r in rows if str(r["id"]) not in answered]
    if pending:
        _, thread = A.tg_and_thread_for(self.br.chat, pending[-1])
        self.br.bot.call("sendChatAction", chat_id=self.br.chat, action="typing", message_thread_id=thread)
        self._typed = time.time()


def _status_board(self):
    """One pinned line per member, edited in place when an agent's state changes (at most once a minute)."""
    if not self.cfg.get("status_board", True):
        return
    line = presence_line(self)
    st = A.kv_get("status_msg", {})
    if not line or line == st.get("text") or time.time() - st.get("t", 0) < 60:
        return
    try:
        if st.get("id"):
            self.br.bot.call("editMessageText", chat_id=self.br.chat, message_id=st["id"], text=line)
        else:
            raise TelegramError("no message yet")
    except TelegramError:
        m = self.br.bot.send(self.br.chat, line)
        st["id"] = m["message_id"]
        try:
            self.br.bot.call("pinChatMessage", chat_id=self.br.chat, message_id=st["id"], disable_notification=True)
        except TelegramError:
            pass
    st.update(text=line, t=time.time())
    A.kv_set("status_msg", st)


Features.typing = _typing
Features.status_board = _status_board
