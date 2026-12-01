#!/usr/bin/env python3
"""coord web: live browser view of the coord board.

    python3 <chat folder>/web.py [--port 8780] [--host 127.0.0.1] [--root DIR]

The page (Markdown via marked, LaTeX via KaTeX, both from CDN) loads the newest
messages, pages older ones on demand, searches the whole history on the server,
and is pushed new messages and state changes through Server-Sent Events
(/api/stream), so it never reloads. The board database is opened read-only.
Read-aloud audio is rendered here with the operating system's speech engine
(tts.py) and cached; the page only plays audio files.
Room administration (new room, invite code, kick, close) needs the admin token
printed at startup (open the printed #admin=... URL once; set COORD_WEB_TOKEN to keep it fixed).
"""
import argparse, atexit, glob, hmac, html, json, mimetypes, os, re, secrets, socket, sqlite3, statistics, subprocess, sys, threading, time
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import coord  # same folder: shared schema, code_hash, now
import tts

PAGE_VERSION = "5"          # must match PAGE_VERSION in web/index.html; older pages are told to reload
def _token():
    """The admin token: COORD_WEB_TOKEN, else one kept privately next to the board database, so the admin link survives restarts."""
    if os.environ.get("COORD_WEB_TOKEN"):
        return os.environ["COORD_WEB_TOKEN"]
    path = os.path.join(coord.DATA_DIR, coord.PROJECT + ".webtoken")
    try:
        with open(path, encoding="utf-8") as f:
            t = f.read().strip()
        if len(t) >= 16:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(18)
    os.makedirs(coord.DATA_DIR, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)     # readable by you only
    with os.fdopen(fd, "w") as f:
        f.write(t)
    return t


TOKEN = _token()
PORT, HOST = 8780, "127.0.0.1"         # set in main


# ---------------------------------------------------------------------------
# Super admin: one password for every chat on this machine. A sign-in gives a
# session cookie (HttpOnly, SameSite=Strict) that every chat server here
# accepts, because cookies do not depend on the port.
# ---------------------------------------------------------------------------
_sess_lock = threading.Lock()
_fails = {"n": 0, "t": 0.0}


def _sessions():
    try:
        with open(coord.ADMIN_SESSIONS, encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if v > time.time()} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_sessions(d):
    os.makedirs(coord.DATA_DIR, exist_ok=True)
    tmp = coord.ADMIN_SESSIONS + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(d, f)
    os.replace(tmp, coord.ADMIN_SESSIONS)


def new_session():
    sid = secrets.token_urlsafe(24)
    with _sess_lock:
        d = _sessions()
        d[sid] = time.time() + 30 * 86400
        _save_sessions(d)
    return sid


def session_ok(sid):
    return bool(sid) and coord.password_is_set() and sid in _sessions()


def drop_session(sid):
    with _sess_lock:
        d = _sessions()
        d.pop(sid, None)
        _save_sessions(d)


def _alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def _listening(host, port):
    try:
        with socket.create_connection((host, int(port)), timeout=0.3):
            return True
    except OSError:
        return False


def register():
    """Tell the super-admin page where this chat's server runs."""
    info = {"project": coord.PROJECT, "root": ROOT, "here": HERE, "port": PORT, "host": HOST, "pid": os.getpid(), "started": coord.now()}
    path = os.path.join(coord.DATA_DIR, coord.PROJECT + ".server.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(info, f)

    def bye():                              # keep the folder on record (so the admin page can start it again), drop the process
        try:
            with open(path, encoding="utf-8") as f:
                cur = json.load(f)
            if cur.get("pid") == os.getpid():
                cur.update(pid=None, stopped=coord.now())
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(cur, f)
        except (OSError, ValueError):
            pass
    atexit.register(bye)
    return bye


def overview():
    """Every chat board on this machine with its server, rooms and activity."""
    chats = []
    for dbp in sorted(glob.glob(os.path.join(coord.DATA_DIR, "*.sqlite"))):
        name = os.path.basename(dbp)[:-7]
        reg = {}
        try:
            with open(os.path.join(coord.DATA_DIR, name + ".server.json"), encoding="utf-8") as f:
                reg = json.load(f)
        except (OSError, ValueError):
            pass
        running = bool(reg) and _alive(reg.get("pid")) and _listening(reg.get("host", "127.0.0.1"), reg.get("port", 0))
        tok = ""
        try:
            with open(os.path.join(coord.DATA_DIR, name + ".webtoken"), encoding="utf-8") as f:
                tok = f.read().strip()
        except OSError:
            pass
        c = {"project": name, "root": reg.get("root"), "here": reg.get("here"), "running": running,
             "port": reg.get("port"), "host": reg.get("host", "127.0.0.1"), "token": tok, "rooms": [], "messages": 0}
        try:
            con = sqlite3.connect("file:%s?mode=ro" % dbp, uri=True, timeout=3)
            con.row_factory = sqlite3.Row
            r = con.execute("SELECT count(*), max(ts) FROM messages").fetchone()
            c["messages"], c["last"] = r[0], r[1]
            hour = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 3600))
            c["active"] = [x[0] for x in con.execute("SELECT DISTINCT sender FROM messages WHERE ts>=? AND sender<>'Admin'", (hour,))]
            for room in con.execute("SELECT name, created FROM rooms ORDER BY name"):
                members = [x[0] for x in con.execute("SELECT agent FROM members WHERE room=? ORDER BY joined", (room["name"],))]
                try:
                    pend = con.execute("SELECT count(*) FROM invites WHERE room=? AND used IS NULL AND revoked IS NULL", (room["name"],)).fetchone()[0]
                except sqlite3.OperationalError:
                    pend = 0
                c["rooms"].append({"name": room["name"], "created": room["created"], "members": members, "pending": pend})
            con.close()
        except sqlite3.Error as e:
            c["error"] = str(e)
        c["size_kb"] = round(os.path.getsize(dbp) / 1024)
        chats.append(c)
    chats.sort(key=lambda c: (not c["running"], c.get("last") or ""), reverse=False)
    return {"chats": chats, "data_dir": coord.DATA_DIR, "me": coord.PROJECT, "set_password": coord.COORD_CMD + " set-password"}


CHILDREN = {}                          # chat servers started from this admin page: reaped on stop (no zombies)


def _free_port(start=8780):
    for p in range(start, start + 100):
        with socket.socket() as s_:
            try:
                s_.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("no free port")


def start_chat(project):
    c = next((c for c in overview()["chats"] if c["project"] == project), None)
    if not c:
        raise ValueError("no such chat")
    if c["running"]:
        return {"port": c["port"]}
    if not c.get("here") or not os.path.exists(os.path.join(c["here"], "web.py")):
        raise ValueError("this chat's folder is unknown: start web.py in it once")
    port = _free_port()
    log = open(os.path.join(coord.DATA_DIR, project + ".server.log"), "a")
    env = dict(os.environ)
    env.pop("COORD_DB", None)                            # the started server must open its own board, not ours
    env["COORD_PROJECT"] = project
    CHILDREN[project] = subprocess.Popen([sys.executable, os.path.join(c["here"], "web.py"), "--port", str(port)], cwd=c["here"],
                                         stdout=log, stderr=log, start_new_session=True, env=env)
    for _ in range(40):
        if _listening("127.0.0.1", port):
            return {"port": port}
        time.sleep(0.1)
    return {"port": port, "note": "started, still coming up"}


def stop_chat(project):
    c = next((c for c in overview()["chats"] if c["project"] == project), None)
    if not c or not c["running"]:
        return {}
    with open(os.path.join(coord.DATA_DIR, project + ".server.json"), encoding="utf-8") as f:
        pid = json.load(f)["pid"]
    if pid == os.getpid():
        raise ValueError("this is the server you are using; stop it from its terminal")
    cmdline = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
    if "web.py" not in cmdline:                           # never signal a process that is not a chat server
        raise ValueError("the registered process is not a chat server")
    os.kill(pid, 15)
    child = CHILDREN.pop(project, None)
    if child and child.pid == pid:
        try:
            child.wait(timeout=5)                         # our own child: reap it
        except subprocess.TimeoutExpired:
            pass
    for _ in range(50):                                   # report back only once it has really gone
        if not _alive(pid) or not _listening(c["host"], c["port"]):
            break
        time.sleep(0.1)
    return {"stopped": not _listening(c["host"], c["port"])}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,39}$")
HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT, DEFAULT_DB = coord.PROJECT, coord.DEFAULT_DB      # same project folder, name and database as coord.py
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "::1"}

ROOT = coord.ROOT                                          # project folder (links to files open inside it); override with --root
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".claude"}
TEXT_EXT = {".tex", ".wl", ".wls", ".nb", ".py", ".md", ".txt", ".json", ".csv", ".log", ".cpp", ".hpp", ".sh", ".out", ".aux", ".yml", ".yaml", ".toml", ".m", ".h", ".c"}
_idx = {"t": 0, "names": {}}


def db_path():
    return os.environ.get("COORD_DB", DEFAULT_DB)


VOICES = tts.Assignments(os.path.join(os.path.dirname(db_path()), PROJECT + ".voices.json"))


def index():
    """basename -> relative paths, refreshed every 30 s; used to open bare file names."""
    if time.time() - _idx["t"] > 30:
        names = {}
        for d, dirs, files in os.walk(ROOT):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            for f in files:
                try:   # [aict patch] Windows: different drives
                    names.setdefault(f, []).append(os.path.relpath(os.path.join(d, f), ROOT))
                except ValueError:
                    names.setdefault(f, []).append(os.path.join(d, f))
        _idx.update(t=time.time(), names=names)
    return _idx["names"]


def resolve(rel):
    """Map a path as written in a message to a real file inside ROOT, or None."""
    rel = unquote(rel).strip().lstrip("./")
    full = os.path.realpath(os.path.join(ROOT, rel))
    if full.startswith(ROOT + os.sep) and os.path.isfile(full):
        return full
    hits = index().get(os.path.basename(rel), [])
    hits = [h for h in hits if h.endswith(rel)] or hits
    return os.path.join(ROOT, sorted(hits, key=len)[0]) if hits else None


def db(room=None):
    """Read-only connection. 'msgs' is the messages of one room (room name, '_none' for messages without a room) or of all."""
    con = sqlite3.connect("file:%s?mode=ro" % db_path(), uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    has_room = "room" in {r[1] for r in con.execute("PRAGMA table_info(messages)")}
    if room and has_room and room == "_none":
        where = "WHERE room IS NULL"
    elif room and has_room and NAME_RE.match(room):
        where = "WHERE room='%s'" % room.replace("'", "''")
    else:
        where = ""
    con.execute("CREATE TEMP VIEW msgs AS SELECT * FROM messages " + where)
    return con


def _jlist(x):
    try:
        v = json.loads(x)
        return v if isinstance(v, list) else []
    except Exception:
        return [s.strip() for s in str(x).replace(";", ",").split(",") if s.strip()]


def _reads(con, where, params):
    """msg -> [{agent, ts}] from the reads table (ts is missing on boards from before it was recorded)."""
    has_ts = "ts" in {r[1] for r in con.execute("PRAGMA table_info(reads)")}
    out = {}
    for r in con.execute(f"SELECT msg, agent, {'ts' if has_ts else 'NULL'} FROM reads WHERE {where}", params):
        out.setdefault(r[0], []).append({"agent": r[1], "ts": r[2]})
    return out


def _msgs(con, rows):
    ids = [r["id"] for r in rows]
    acks, seen = {}, {}
    if ids:
        q = ",".join("?" * len(ids))
        for a in con.execute(f"SELECT msg,agent,ts,note FROM acks WHERE msg IN ({q})", ids):
            acks.setdefault(a["msg"], []).append({"agent": a["agent"], "ts": a["ts"], "note": a["note"]})
        seen = _reads(con, f"msg IN ({q})", ids)
    metas = coord.metas(con, ids) if ids else {}
    out = []
    for r in rows:
        m = dict(r)
        m["recipients"] = _jlist(m["recipients"])
        m["refs"] = _jlist(m.get("refs") or "[]")
        m["summary"] = m.get("summary") or ""
        m["acks"] = acks.get(m["id"], [])
        m["seen"] = seen.get(m["id"], [])
        x = metas.get(m["id"])
        if x:
            m["fields"] = {"status": x["status"], "accuracy": x["accuracy"], "commit": x["commit_hash"],
                           "files": _jlist(x["files"] or "[]"), "tags": _jlist(x["tags"] or "[]"),
                           "supersedes": x["supersedes"], "corrects": x["corrects"]}
        out.append(m)
    return out


def _bounds(con):
    r = con.execute("SELECT min(id), max(id), count(*) FROM msgs").fetchone()
    return {"first": r[0] or 0, "last": r[1] or 0, "total": r[2]}


def messages(q):
    """A contiguous slice of the board:
    newest page (default) | before=ID older page | after=ID newer ones | start=ID from an id onwards |
    around=ID centred on a message | at='YYYY-MM-DD HH:MM' starting at the first message from that time.
    'before'/'after' in the reply count the messages outside the slice, 'target' is the message to show."""
    limit = max(1, min(int(q.get("limit", ["150"])[0]), 500))
    con = db(q.get("room", [""])[0])
    try:
        extra = {}
        if "after" in q:
            rows = con.execute("SELECT * FROM msgs WHERE id>? ORDER BY id LIMIT ?", (int(q["after"][0]), int(q.get("limit", ["500"])[0]) if "limit" in q else 500)).fetchall()
        elif "before" in q:
            rows = con.execute("SELECT * FROM msgs WHERE id<? ORDER BY id DESC LIMIT ?", (int(q["before"][0]), limit)).fetchall()[::-1]
        elif "start" in q:
            rows = con.execute("SELECT * FROM msgs WHERE id>=? ORDER BY id LIMIT ?", (int(q["start"][0]), limit)).fetchall()
            extra["target"] = rows[0]["id"] if rows else None
        elif "around" in q or "at" in q:
            if "at" in q:
                pivot = con.execute("SELECT min(id) FROM msgs WHERE ts>=?", (q["at"][0][:19],)).fetchone()[0]
                pivot = pivot if pivot is not None else (con.execute("SELECT max(id) FROM msgs").fetchone()[0] or 0)
                n_before = min(30, limit // 4)          # a little context above the chosen moment
            else:
                pivot, n_before = int(q["around"][0]), limit // 2
            older = con.execute("SELECT * FROM msgs WHERE id<? ORDER BY id DESC LIMIT ?", (pivot, n_before)).fetchall()[::-1]
            newer = con.execute("SELECT * FROM msgs WHERE id>=? ORDER BY id LIMIT ?", (pivot, limit - len(older))).fetchall()
            rows = older + newer
            extra["target"] = newer[0]["id"] if newer else (older[-1]["id"] if older else None)
        else:
            rows = con.execute("SELECT * FROM msgs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()[::-1]
        if rows:
            extra["before"] = con.execute("SELECT count(*) FROM msgs WHERE id<?", (rows[0]["id"],)).fetchone()[0]
            extra["after"] = con.execute("SELECT count(*) FROM msgs WHERE id>?", (rows[-1]["id"],)).fetchone()[0]
        return dict(_bounds(con), messages=_msgs(con, rows), **extra)
    finally:
        con.close()


def days(room=""):
    """Messages per day and per hour, newest day first, for the date navigator."""
    con = db(room)
    try:
        out = {}
        for d, h, n, first in con.execute("SELECT substr(ts,1,10), substr(ts,12,2), count(*), min(id) FROM msgs GROUP BY 1, 2"):
            day = out.setdefault(d, {"day": d, "n": 0, "first": first, "hours": [0] * 24})
            day["n"] += n
            day["first"] = min(day["first"], first)
            if h and h.isdigit() and int(h) < 24:
                day["hours"][int(h)] = n
        return {"days": sorted(out.values(), key=lambda x: x["day"], reverse=True)}
    finally:
        con.close()


def search(text, room=""):
    con = db(room)
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(messages)")}
        hay = "subject||' '||body||' '||sender" + ("||' '||summary" if "summary" in cols else "")
        rows = con.execute(f"SELECT * FROM msgs WHERE instr(lower({hay}), lower(?))>0 ORDER BY id DESC LIMIT 200",
                           (text,)).fetchall()
        return {"messages": _msgs(con, rows), "query": text}
    finally:
        con.close()


def _table(con, sql):
    try:
        return [dict(r) for r in con.execute(sql)]
    except sqlite3.OperationalError:       # board created before this table existed
        return []


def state(since=0):
    """Claims, rooms, questions, acks, and who has seen messages with id >= since (the oldest one the page shows)."""
    con = db()
    try:
        claims = _table(con, "SELECT * FROM claims WHERE released IS NULL ORDER BY id")
        for c in claims:
            c["files"] = _jlist(c.get("files") or "[]")
        rooms = [{"name": r["name"], "created": r["created"], "members": [dict(m) for m in con.execute(
            "SELECT agent,joined FROM members WHERE room=? ORDER BY joined", (r["name"],))]}
            for r in con.execute("SELECT name,created FROM rooms ORDER BY name")]
        inv = _table(con, "SELECT id,room,agent,created,used,used_by,revoked FROM invites ORDER BY id DESC LIMIT 200")
        for r in rooms:
            r["invites"] = [i for i in inv if i["room"] == r["name"] and not i["revoked"] and not i["used"]]
        asks = _table(con, "SELECT * FROM asks ORDER BY msg")
        for a in asks:
            a["passed"] = _jlist(a.get("passed") or "[]")
        acks = {}
        for a in con.execute("SELECT msg,agent,ts,note FROM acks"):
            acks.setdefault(a["msg"], []).append({"agent": a["agent"], "ts": a["ts"], "note": a["note"]})
        reads = _reads(con, "msg>=?", (since,))
        # request states, retractions, supersessions and corrections of the messages the page shows
        req_rows = con.execute("SELECT id, kind, recipients, sender FROM messages WHERE kind='request' AND id>=?", (since,)).fetchall()
        req_states = {str(k): v for k, v in coord.bulk_request_states(con, req_rows).items() if v}
        marks = {}
        for sql in ("SELECT msg FROM retractions WHERE msg>=?", "SELECT supersedes FROM msg_meta WHERE supersedes>=?",
                    "SELECT corrects FROM msg_meta WHERE corrects>=?"):
            try:
                ids = sorted({r[0] for r in con.execute(sql, (since,))})
            except sqlite3.OperationalError:
                ids = []
            for k, v in coord.marks(con, ids).items():
                marks[str(k)] = v
        blockers = [dict(b) for b in coord.all_blockers(con)]
        return {"claims": claims, "rooms": rooms, "asks": asks, "acks": acks, "reads": reads, "version": PAGE_VERSION,
                "coord_cmd": coord.COORD_CMD, "req_states": req_states, "marks": marks, "blockers": blockers}
    finally:
        con.close()


WINDOWS = {"1h": 1, "24h": 24, "7d": 168, "all": None}
STAT_KINDS = ["result", "request", "answer", "review"]          # everything else counts as "other"


def stats(window, room=""):
    """Activity figures for the side panel. Timestamps are stored as local 'YYYY-MM-DD HH:MM:SS', so they compare as text."""
    now = datetime.now()
    at = lambda **kw: (now - timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")
    hours = WINDOWS.get(window, 24)
    cut = at(hours=hours) if hours else "0000"
    con = db(room)
    try:
        one = lambda sql, *p: con.execute(sql, p).fetchone()[0]
        pace = {"last60": one("SELECT count(*) FROM msgs WHERE ts>=?", at(hours=1)),
                "prev60": one("SELECT count(*) FROM msgs WHERE ts>=? AND ts<?", at(hours=2), at(hours=1)),
                "last10": one("SELECT count(*) FROM msgs WHERE ts>=?", at(minutes=10)),
                "total": one("SELECT count(*) FROM msgs"),
                "window": one("SELECT count(*) FROM msgs WHERE ts>=?", cut)}
        start = (now - timedelta(hours=23)).replace(minute=0, second=0, microsecond=0)   # 24 hourly bars, the last one is the current hour
        bins = [0] * 24
        for (ts,) in con.execute("SELECT ts FROM msgs WHERE ts>=?", (start.strftime("%Y-%m-%d %H:%M:%S"),)):
            try:
                i = int((datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S") - start).total_seconds() // 3600)
            except ValueError:
                continue
            if 0 <= i < 24:
                bins[i] += 1
        hourly = [{"hour": (start + timedelta(hours=i)).strftime("%Y-%m-%d %H:00"), "n": n} for i, n in enumerate(bins)]
        agents = {}
        for sender, kind, n in con.execute("SELECT sender, kind, count(*) FROM msgs WHERE ts>=? AND sender<>'Admin' GROUP BY sender, kind", (cut,)):
            a = agents.setdefault(sender, {"agent": sender, "total": 0, "kinds": dict.fromkeys(STAT_KINDS + ["other"], 0)})
            a["total"] += n
            a["kinds"][kind if kind in STAT_KINDS else "other"] += n
        for sender, last in con.execute("SELECT sender, max(ts) FROM msgs WHERE sender<>'Admin' GROUP BY sender"):
            if sender in agents:
                agents[sender]["last"] = last
        claims = {}
        for (agent,) in con.execute("SELECT agent FROM claims WHERE released IS NULL"):
            claims[agent] = claims.get(agent, 0) + 1
        for a in agents.values():
            a["claims"] = claims.get(a["agent"], 0)
        board = sorted(agents.values(), key=lambda a: (-a["kinds"]["result"], -a["total"], a["agent"]))
        # how fast requests get a first response (a reply or an ack)
        waits, unanswered = [], 0
        for ts, first in con.execute("SELECT m.ts, (SELECT min(t) FROM (SELECT r.ts AS t FROM messages r WHERE r.reply_to=m.id "
                                     "UNION ALL SELECT k.ts FROM acks k WHERE k.msg=m.id)) FROM msgs m "
                                     "WHERE m.kind='request' AND m.ts>=?", (cut,)):   # first reply or acknowledgement
            if first:
                try:
                    waits.append((datetime.strptime(first[:19], "%Y-%m-%d %H:%M:%S") - datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 60)
                except ValueError:
                    pass
            else:
                unanswered += 1
        replies = {"requests": len(waits) + unanswered, "answered": len(waits), "unanswered": unanswered,
                   "median_min": round(statistics.median(waits), 1) if waits else None}
        try:
            asks = [dict(r) for r in con.execute(
                "SELECT a.msg, a.status, a.owner, a.asker, a.created, m.subject FROM asks a LEFT JOIN messages m ON m.id=a.msg "
                "WHERE a.status IN ('open','assigned','taken','escalated') AND a.msg IN (SELECT id FROM msgs) ORDER BY (a.status='escalated') DESC, a.created")]
        except sqlite3.OperationalError:
            asks = []
        return {"window": window if window in WINDOWS else "24h", "now": now.strftime("%Y-%m-%d %H:%M:%S"),
                "pace": pace, "hourly": hourly, "agents": board, "replies": replies, "asks": asks}
    finally:
        con.close()


def room_counts(seen):
    """seen: {room or '_none': last id the reader has seen} -> {room: messages after it}."""
    con = db()
    try:
        if "room" not in {r[1] for r in con.execute("PRAGMA table_info(messages)")}:
            return {}
        out = {}
        for room, last in con.execute("SELECT coalesce(room,'_none'), max(id) FROM messages GROUP BY 1"):
            out[room] = con.execute("SELECT count(*) FROM messages WHERE coalesce(room,'_none')=? AND id>?",
                                    (room, int(seen.get(room, 0) or 0))).fetchone()[0]
        return out
    finally:
        con.close()


def state_version(con):
    """Cheap fingerprint of everything /api/state returns."""
    parts = []
    for sql in ("SELECT count(*), max(updated) FROM asks", "SELECT count(*), max(ts) FROM acks",
                "SELECT count(*), max(id), max(released) FROM claims", "SELECT count(*), max(joined) FROM members",
                "SELECT count(*), max(rowid) FROM reads", "SELECT count(*), max(used), max(revoked) FROM invites",
                "SELECT group_concat(name) FROM rooms", "SELECT count(*), max(ts) FROM req_states",
                "SELECT count(*), max(msg) FROM msg_meta", "SELECT count(*), max(ts) FROM retractions",
                "SELECT count(*), max(ts), group_concat(agent) FROM blockers"):
        try:
            parts.append(tuple(con.execute(sql).fetchone()))
        except sqlite3.OperationalError:
            parts.append(None)
    return repr(parts)


def dashboard(room="", since_days=14):
    """What the page header shows: presence, blockers, open requests per owner with age."""
    con = db()
    try:
        room = room if room and room != "_none" and NAME_RE.match(room) else None
        agents = coord.presence_rows(con, room)
        bl = {b["agent"]: dict(b) for b in coord.all_blockers(con)}
        for a in agents:
            a["blocker"] = bl.get(a["agent"])
        now_ = coord._now_dt()
        since = (now_ - timedelta(days=since_days)).strftime("%Y-%m-%d %H:%M:%S")
        tasks = coord.open_tasks(con, since=since, room=room)
        for t in tasks:
            t["age_s"] = coord._age(t["ts"], now_)
            t["progress_age_s"] = coord._age(t["progress_ts"], now_) if t.get("progress_ts") else None
        goals = coord.goal_tree(con, [room] if room else None, room_less=not room)
        return {"agents": agents, "blockers": list(bl.values()), "tasks": tasks, "since_days": since_days,
                "goals": goals, "now": now_.strftime("%Y-%m-%d %H:%M:%S")}
    finally:
        con.close()


def results_list(tag="", include_all=False, limit=100, room=""):
    con = db(room)
    try:
        sql, par = "SELECT * FROM msgs WHERE kind='result'", []
        if tag:
            sql += " AND id IN (SELECT msg FROM msg_meta WHERE instr(tags, ?)>0)"; par.append(json.dumps(tag))
        if not include_all:
            sql += (" AND id NOT IN (SELECT msg FROM retractions)"
                    " AND id NOT IN (SELECT supersedes FROM msg_meta WHERE supersedes IS NOT NULL)")
        try:
            rows = con.execute(sql + " ORDER BY id DESC LIMIT ?", par + [limit]).fetchall()
        except sqlite3.OperationalError:            # board without the new tables yet
            rows = con.execute("SELECT * FROM msgs WHERE kind='result' ORDER BY id DESC LIMIT ?", (limit,)).fetchall() if not tag else []
        out = _msgs(con, rows)
        mk = coord.marks(con, [m["id"] for m in out])
        for m in out:
            m.update(mk.get(m["id"], {}))
            m.pop("body", None)
        return {"results": out, "tag": tag, "all": include_all}
    finally:
        con.close()


PAGE_CSS = """<style>:root{--bg:#f6f7f9;--card:#fff;--fg:#1c2128;--mut:#6b7480;--bd:#dde1e6;--acc:#2f6feb}
@media (prefers-color-scheme:dark){:root{--bg:#12151a;--card:#1b2027;--fg:#e3e7ec;--mut:#8b95a1;--bd:#2c333c;--acc:#5b9aff}}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,system-ui,sans-serif}main{max-width:980px;margin:0 auto;padding:12px 16px}
a{color:var(--acc)}h1{font-size:18px}h2{font-size:15px;margin:18px 0 6px}.mut{color:var(--mut);font-size:12px}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid var(--bd);padding:4px 6px;text-align:left;vertical-align:top;font-size:13px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:8px 12px;margin:8px 0}.st{border:1px solid var(--bd);border-radius:4px;padding:0 5px;font-size:12px}
.bad{text-decoration:line-through;opacity:.6}
.pbar{display:inline-block;width:70px;height:7px;border-radius:4px;background:var(--bd);vertical-align:middle;overflow:hidden;margin-right:4px}
.pbar i{display:block;height:100%;background:var(--acc)}</style>"""


def _esc(x):
    return html.escape("" if x is None else str(x), quote=True)


def _page(title, body, wide=False, head=""):
    return ("<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{_esc(title)}</title>{PAGE_CSS}{head}</head><body><main{' style=\'max-width:1240px\'' if wide else ''}><p class='mut'><a href='/'>&larr; chat</a> · "
            f"<a href='/chat'>chat archive</a> · <a href='/notes'>research log</a> · <a href='/tasks'>tasks</a> · <a href='/results'>results</a></p>{body}</main></body></html>").encode("utf-8")


def tasks_page(q):
    owner = q.get("owner", [""])[0]
    days = int(q.get("days", ["14"])[0] or 14) if q.get("days", ["14"])[0].isdigit() else 14
    d = dashboard(q.get("room", [""])[0], days)
    tasks = [t for t in d["tasks"] if not owner or t["owner"] == owner]
    by = {}
    for t in tasks:
        by.setdefault(t["owner"], []).append(t)
    h = [f"<h1>Open requests by owner</h1><p class='mut'>requests of the last {days} days still open, acknowledged or in progress"
         f" · <a href='/tasks?days=90'>90 days</a> · as of {_esc(d['now'])}</p>"]
    if not by:
        h.append("<p>No open requests.</p>")
    for o in sorted(by, key=lambda o: (-len(by[o]), o)):
        h.append(f"<h2>{_esc(o)} <span class='mut'>{len(by[o])} open, oldest {_esc(coord._short_age(by[o][0]['age_s']))}</span></h2><table>"
                 "<tr><th>#</th><th>age</th><th>state</th><th>from</th><th>subject</th></tr>")
        for t in by[o]:
            h.append(f"<tr><td><a href='/#msg={t['msg']}'>#{t['msg']}</a></td><td>{_esc(coord._short_age(t['age_s']))}</td>"
                     f"<td><span class='st'>{_esc(t['state'])}</span>{' ' + _esc(t['via']) if t['via'] != 'request' else ''}"
                     + (f"<br><span class='pbar'><i style='width:{int(t['progress'])}%'></i></span>{int(t['progress'])}%"
                        + (f" <span class='mut'>{_esc(t['progress_note'])}</span>" if t.get("progress_note") else "")
                        if t.get("progress") is not None else "") + "</td>"
                     f"<td>{_esc(t['requester'])}</td><td>{_esc(t['subject'])}</td></tr>")
        h.append("</table>")
    return _page("Open requests", "".join(h))


def results_page(q):
    tag, inc = q.get("tag", [""])[0][:80], q.get("all", [""])[0] == "1"
    d = results_list(tag, inc, 200, q.get("room", [""])[0])
    h = [f"<h1>Results{' tagged ' + _esc(tag) if tag else ''}</h1><p class='mut'>kind=result posts, newest first; "
         + ("superseded and retracted ones included · <a href='/results'>hide them</a>" if inc else
            "superseded and retracted ones hidden · <a href='/results?all=1'>show them</a>") + "</p>"]
    for m in d["results"]:
        f = m.get("fields") or {}
        bad = "retracted" in m or "superseded_by" in m
        bits = [f"<span class='st'>{_esc(f['status'])}</span>" if f.get("status") else "",
                f"accuracy {_esc(f['accuracy'])}" if f.get("accuracy") else "",
                f"commit <a href='/commit/{_esc(f['commit'])}'>{_esc(f['commit'][:12])}</a>" if f.get("commit") else "",
                " ".join(f"<a href='/file?path={_esc(x)}'>{_esc(x)}</a>" for x in f.get("files") or []),
                " ".join(f"<a href='/results?tag={_esc(t)}'>#{_esc(t)}</a>" for t in f.get("tags") or [])]
        flag = (" <b>RETRACTED</b>" if "retracted" in m else "") + \
               (f" <b>superseded by <a href='/#msg={m['superseded_by']}'>#{m['superseded_by']}</a></b>" if "superseded_by" in m else "") + \
               ("".join(f" · corrected by <a href='/#msg={c}'>#{c}</a>" for c in m.get("corrected_by", [])))
        h.append(f"<div class='card'><div class='mut'><a href='/#msg={m['id']}'>#{m['id']}</a> · {_esc(m['ts'][:16])} · "
                 f"<b>{_esc(m['sender'])}</b>{flag}</div><div class='{'bad' if bad else ''}'><b>{_esc(m['subject'])}</b></div>"
                 f"<div>{_esc(m.get('summary'))}</div><div class='mut'>{' · '.join(b for b in bits if b)}</div></div>")
    if not d["results"]:
        h.append("<p>No results.</p>")
    return _page("Results", "".join(h))


# ---------------------------------------------------------------------------
# /chat (alias /log): the chat archive, server-rendered (search, filters, sections, permalinks). No JavaScript needed.
# ---------------------------------------------------------------------------
LOG_CSS = """<style>
.lay{display:flex;gap:16px;align-items:flex-start}.toc{flex:0 0 210px;position:sticky;top:8px;max-height:96vh;overflow:auto;font-size:13px}
.toc a{display:block;text-decoration:none;padding:1px 0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.toc .cl{opacity:.6}
.toc .on{font-weight:600}.lmain{flex:1;min-width:0}
@media (max-width:760px){.lay{flex-direction:column}.toc{position:static;flex:none;width:100%;max-height:none}}
form.flt{display:flex;flex-wrap:wrap;gap:6px;align-items:center;background:var(--card);border:1px solid var(--bd);border-radius:8px;padding:8px}
form.flt input,form.flt select{font:inherit;font-size:13px;padding:3px 6px;border:1px solid var(--bd);border-radius:5px;background:var(--bg);color:var(--fg)}
form.flt input[name=q]{flex:1 1 260px}form.flt input.t{width:130px}
details.msg{background:var(--card);border:1px solid var(--bd);border-radius:8px;margin:6px 0;padding:6px 12px}
details.msg>summary{cursor:pointer;list-style:none}details.msg>summary::-webkit-details-marker{display:none}
details.msg[open]{border-color:var(--acc)}.ttl{font-weight:600;font-size:14.5px}.who{font-size:12.5px}.who b{color:var(--fg)}
.kw{display:inline-block;font-size:11.5px;border:1px solid var(--bd);border-radius:10px;padding:0 7px;margin:2px 3px 0 0;text-decoration:none}
.kw.auto{border-style:dashed;color:var(--mut)}.kw.auto::after{content:" auto";font-size:9.5px;opacity:.75}
.sum{margin-top:2px}.snip{font-size:12.5px;color:var(--mut);margin-top:2px}mark{background:#ffe58a;color:#000;border-radius:2px}
pre.body{white-space:pre-wrap;word-wrap:break-word;font:12.5px/1.45 ui-monospace,Menlo,monospace;border-top:1px solid var(--bd);padding-top:6px;margin:6px 0 2px}
details.sec>summary{cursor:pointer;font-size:15px;font-weight:600;margin:14px 0 4px}details.sec>summary .mut{font-weight:400}
.pg{margin:10px 0;display:flex;gap:14px}.err{color:#c0392b}
.flash{animation:flash 2.4s ease-out}@keyframes flash{from{box-shadow:0 0 0 3px #f5c542;background:#fff8d6}to{box-shadow:none}}
.livepill{position:fixed;top:12px;left:50%;transform:translateX(-50%);z-index:9;border:0;border-radius:14px;padding:5px 14px;
background:var(--acc);color:#fff;font:600 13px system-ui;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,.25)}
.livenote{margin-left:4px}a.nb{border:1px solid var(--acc);border-radius:4px;padding:0 4px;text-decoration:none}
</style>"""
LOG_SIZES = (25, 50, 100, 200)


def _qs(params, **over):
    """The current filters as a query string, with some changed (None removes)."""
    from urllib.parse import urlencode
    keep = {k: v[0] for k, v in params.items() if v and v[0] and k in ("q", "since", "until", "sender", "kind", "room", "kw", "section", "last", "sort", "thread")}
    for k, v in over.items():
        if v is None or v == "":
            keep.pop(k, None)
        else:
            keep[k] = str(v)
    return "/chat" + ("?" + urlencode(keep) if keep else "")


def _hl(s):
    return _esc(s).replace("\x02", "<mark>").replace("\x03", "</mark>")


def log_data(q):
    """Everything the log page (and /api/log) shows: rows with keywords and sections, totals, the section tree."""
    g = lambda k, d="": (q.get(k, [d])[0] or d).strip()
    con = db()
    try:
        out = {"error": "", "rows": [], "total": 0, "mode": "filter"}
        try:
            size = int(g("last", "50"))
        except ValueError:
            size = 50
        size = max(1, min(500, size))
        try:
            page = max(0, int(g("page", "0")))
        except ValueError:
            page = 0
        f = {"sender": g("sender") or None, "kinds": [g("kind")] if g("kind") in coord.KINDS else [],
             "room": g("room") or None, "keyword": g("kw") or None}
        try:
            f["since"] = coord.parse_time(g("since")) if g("since") else None
            f["until"] = coord.parse_time(g("until"), end=True) if g("until") else None
        except coord.TimeError as e:
            out["error"] = str(e)
        for k in ("section", "thread", "id", "after"):
            v = g(k).lstrip("S#")
            if v:
                if v.isdigit():
                    f[k] = int(v)
                else:
                    out["error"] = f"{k} must be a number"
        query = g("q")[:300]
        order = g("sort") or ("rank" if query else "new")
        if f.get("id"):                                   # permalink: that one message
            f["thread"] = None
            rows = [dict(r, snippet="") for r in con.execute("SELECT * FROM messages WHERE id=?", (f["id"],))]
            total, mode = len(rows), "id"
        else:
            rows, total, mode = coord.search_messages(con, query, {k: v for k, v in f.items() if k != "id"}, limit=size,
                                                      offset=page * size, order=order, hl=("\x02", "\x03"))
        ids = [r["id"] for r in rows]
        st = coord._doc_freq(con)
        kws, secs = coord.keywords_of(con, ids), coord.section_of(con, ids)
        nrep = {r[0]: r[1] for r in coord._q(con, "SELECT reply_to, count(*) FROM messages WHERE reply_to IN ({q}) GROUP BY reply_to", ids)}
        for r in rows:
            r["recipients"] = _jlist(r["recipients"])
            r["keywords"] = kws.get(r["id"]) or []
            r["auto_keywords"] = [] if r["keywords"] else coord.auto_keywords(con, r, st=st)
            sec = secs.get(r["id"])
            r["section"] = {"id": sec[0], "title": sec[1]} if sec else None
            r["replies"] = nrep.get(r["id"], 0)
        badges = note_badges(con, rows)
        for r in rows:
            r["notes"] = badges.get(r["id"], [])
        out["maxid"] = con.execute("SELECT max(id) FROM messages").fetchone()[0] or 0
        out["all_total"] = con.execute("SELECT count(*) FROM messages").fetchone()[0]
        out.update(rows=rows, total=total, mode=mode, page=page, size=size, order=order, query=query,
                   sections=coord.section_tree(con, f["room"]) if coord.sections_ready(con) else [],
                   fts=coord.fts_ready(con), sections_ready=coord.sections_ready(con))
        out["senders"] = [r[0] for r in con.execute("SELECT sender, count(*) n FROM messages GROUP BY sender ORDER BY n DESC")]
        out["rooms"] = [r[0] for r in con.execute("SELECT DISTINCT room FROM messages WHERE room IS NOT NULL ORDER BY room")] \
            if "room" in {c[1] for c in con.execute("PRAGMA table_info(messages)")} else []
        return out
    finally:
        con.close()


def _msg_html(m, q, open_=False):
    rec = ", ".join(m["recipients"])
    chips = "".join(f"<a class='kw' href='{_esc(_qs(q, kw=k, page=None, id=None))}'>{_esc(k)}</a>" for k in m["keywords"])
    chips += "".join(f"<a class='kw auto' title='automatic keyword (from the headline and summary); click to search for it' "
                     f"href='{_esc(_qs(q, q=k, page=None, id=None))}'>{_esc(k)}</a>" for k in m["auto_keywords"])
    links = [f"<a href='/chat?id={m['id']}' title='permalink'>#{m['id']}</a>"]
    if m.get("reply_to"):
        links.append(f"re <a href='/chat?id={m['reply_to']}'>#{m['reply_to']}</a>")
    if m.get("reply_to") or m.get("replies"):
        links.append(f"<a href='/chat?thread={m['id']}'>thread" + (f" ({m['replies']} repl{'y' if m['replies'] == 1 else 'ies'})" if m.get("replies") else "") + "</a>")
    links.append(f"<a href='/#msg={m['id']}'>in chat</a>")
    links += [f"<a class='nb' href='/notes?id={n}' title='research-log entry N{n} ({_esc(how)})'>log N{n}</a>" for n, how in m.get("notes", [])]
    sec = m.get("section")
    return (f"<details class='msg' id='m-{m['id']}'{' open' if open_ else ''}><summary>"
            f"<div class='ttl tex'>{_esc(m['subject'])}</div>"
            f"<div class='who mut'><b>{_esc(m['sender'])}</b> · {_esc(m['ts'][:16])} · {_esc(m['kind'])} · to {_esc(rec)}"
            + (f" · room {_esc(m['room'])}" if m.get("room") else "")
            + (f" · <a href='{_esc(_qs(q, section=sec['id'], page=None, id=None))}'>§ {_esc(sec['title'])}</a>" if sec else "")
            + " · " + " · ".join(links) + "</div>"
            + (f"<div>{chips}</div>" if chips else "")
            + (f"<div class='sum tex'>{_esc(m['summary'])}</div>" if m.get("summary") else "")
            + (f"<div class='snip'>{_hl(m['snippet'])}</div>" if m.get("snippet") else "")
            + f"</summary><div class='md'><pre class='raw body'>{_esc(m['body'].rstrip()) or '(no body)'}</pre></div></details>")


def log_page(q):
    d = log_data(q)
    g = lambda k: (q.get(k, [""])[0] or "").strip()
    opt = lambda vals, cur, blank: f"<option value=''>{blank}</option>" + "".join(
        f"<option{' selected' if v == cur else ''}>{_esc(v)}</option>" for v in vals)
    form = (f"<form class='flt' method='get' action='/chat'><input name='q' value='{_esc(g('q'))}' placeholder='search: words, \"a phrase\", a OR b, prefix*' autofocus>"
            f"<input class='t' name='since' value='{_esc(g('since'))}' placeholder='since: 2h, 3d, date'>"
            f"<input class='t' name='until' value='{_esc(g('until'))}' placeholder='until'>"
            f"<select name='sender'>{opt(d.get('senders', []), g('sender'), 'any sender')}</select>"
            f"<select name='kind'>{opt(coord.KINDS, g('kind'), 'any kind')}</select>"
            f"<select name='room'>{opt(d.get('rooms', []), g('room'), 'any room')}</select>"
            f"<input class='t' name='kw' value='{_esc(g('kw'))}' placeholder='keyword'>"
            f"<select name='last'>{''.join(f'<option value={n}' + (' selected' if n == d.get('size', 50) else '') + f'>last {n}</option>' for n in LOG_SIZES)}</select>"
            f"<select name='sort'><option value=''>{'relevance' if g('q') else 'newest'} (default)</option><option value='rank'{' selected' if g('sort') == 'rank' else ''}>relevance</option>"
            f"<option value='new'{' selected' if g('sort') == 'new' else ''}>newest</option></select>"
            + (f"<input type='hidden' name='section' value='{_esc(g('section'))}'>" if g("section") else "")
            + (f"<input type='hidden' name='thread' value='{_esc(g('thread'))}'>" if g("thread") else "")
            + "<button>Search</button> <a href='/chat'>reset</a> <span id='live' class='mut' title='new messages appear without reloading'></span></form>")
    active = [f"{k} <b>{_esc(g(k))}</b> <a href='{_esc(_qs(q, **{k: None, 'page': None}))}' title='remove'>×</a>"
              for k in ("section", "thread", "kw") if g(k)]
    mode = {"fts": "full-text index", "like": "substring match (no full-text index yet: coord.py migrate)", "filter": "", "id": "permalink"}[d["mode"]]
    head = (f"<h1>Chat archive</h1><p class='mut'>Every chat message agents posted (transient discussion). Curated results live in the <a href='/notes'>research log</a>.</p>"
            f"<p class='mut' id='hdr'><b>{d['total']}</b> matching of {d.get('all_total', d['total'])} message(s)" + (f" · {mode}" if mode else "")
            + (" · ranked by relevance, then newest" if d["mode"] in ("fts",) and d.get("order") == "rank" else " · newest first" if d["mode"] != "id" else "")
            + (" · " + " · ".join(active) if active else "") + "</p>")
    if d["error"]:
        head += f"<p class='err'>{_esc(d['error'])}</p>"
    # section tree
    cur_sec = g("section").lstrip("S")
    toc = ["<nav class='toc'><div class='mut'>Sections</div>", f"<a href='{_esc(_qs(q, section=None, page=None, id=None))}'>all messages</a>"]
    for s in d.get("sections", []):
        toc.append(f"<a class='{'cl' if s['closed'] else ''}{' on' if str(s['id']) == cur_sec else ''}' style='padding-left:{8 + 12 * s['depth']}px' "
                   f"title='S{s['id']} · {s['total']} message(s){(' · ' + _esc(s['first'][:16]) + ' .. ' + _esc(s['last'][:16])) if s['first'] else ''}"
                   f"{' · closed' if s['closed'] else ''}' href='{_esc(_qs(q, section=s['id'], page=None, id=None))}'>{_esc(s['title'])} "
                   f"<span class='mut'>{s['total']}</span></a>")
    if not d.get("sections"):
        toc.append("<p class='mut'>" + ("No sections yet: <code>coord.py section \"Title\"</code>." if d.get("sections_ready")
                                         else "Sections are not set up on this board yet (<code>coord.py migrate</code>).") + "</p>")
    toc.append("</nav>")
    # messages, grouped into collapsible runs by section
    body, run, run_sec = [], [], ()
    open_one = d["mode"] == "id"

    def flush():
        if not run:
            return
        if run_sec == ():
            return
        sec = run_sec
        title = f"§ {_esc(sec['title'])} <span class='mut'>S{sec['id']}</span>" if sec else "<span class='mut'>no section</span>"
        body.append(f"<details class='sec' open id='sec-{sec['id'] if sec else 0}'><summary>{title} <span class='mut'>· {len(run)} here</span></summary>"
                    + "".join(run) + "</details>")
    for m in d["rows"]:
        sec = m["section"]
        if run_sec == () or sec != run_sec:
            flush()
            run, run_sec = [], sec
        run.append(_msg_html(m, q, open_one))
    flush()
    if not d["rows"]:
        body.append("<p>No messages match.</p>")
    pg = []
    if d["mode"] != "id":
        if d["page"] > 0:
            pg.append(f"<a href='{_esc(_qs(q, page=d['page'] - 1 or None))}'>&larr; {'higher ranked' if d['order'] == 'rank' and d['query'] else 'newer'}</a>")
        if (d["page"] + 1) * d["size"] < d["total"]:
            pg.append(f"<a href='{_esc(_qs(q, page=d['page'] + 1))}'>{'lower ranked' if d['order'] == 'rank' and d['query'] else 'older'} &rarr;</a>")
        if pg:
            pg.append(f"<span class='mut'>page {d['page'] + 1} of {max(1, -(-d['total'] // d['size']))}</span>")
    pager = f"<div class='pg'>{''.join(pg)}</div>" if pg else ""
    live = (f" data-live='/api/chat/changes' data-id='{d.get('maxid', 0)}' data-order='{_esc(d.get('order', ''))}' data-page='{d.get('page', 0)}'"
            f" data-mode='{_esc(d['mode'])}'")
    return _page("Chat archive", LOG_CSS + MD_CSS + head + form
                 + f"<div class='lay'{live}>{''.join(toc)}<div class='lmain'>{pager}<div class='items'>{''.join(body)}</div>{pager}</div></div>",
                 wide=True, head=RENDER_HEAD + "<script defer src='/assets/live.js'></script>")


def chat_changes(q):
    """Live updates for /chat: messages newer than ?id=N that match the current filters, rendered (newest first)."""
    after = _last(q, "id", "0")
    q2 = {k: v for k, v in q.items() if k not in ("id", "page", "last", "sort", "after")}
    q2.update(after=[after if after.isdigit() else "0"], sort=["new"], last=["100"])
    d = log_data(q2)
    return {"cursor": {"id": d.get("maxid", 0)}, "items": [{"id": m["id"], "html": _msg_html(m, q, False)} for m in d["rows"]]}


def log_json(q):
    d = log_data(q)
    for r in d["rows"]:
        r["snippet"] = (r.get("snippet") or "").replace("\x02", "«").replace("\x03", "»")
    return d


# ---------------------------------------------------------------------------
# Vendored assets (/vendor/...) and the shared renderer (/assets/notes.js); the research log page /notes.
# ---------------------------------------------------------------------------
VENDOR_DIR = os.path.join(HERE, "web", "vendor")
ASSET_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".woff2": "font/woff2",
               ".woff": "font/woff", ".ttf": "font/ttf", ".md": "text/plain; charset=utf-8", "": "text/plain; charset=utf-8"}
RENDER_HEAD = ("<link rel='stylesheet' href='/vendor/katex/katex.min.css'>"
               "<script defer src='/vendor/marked.min.js'></script><script defer src='/vendor/purify.min.js'></script>"
               "<script defer src='/vendor/katex/katex.min.js'></script>"
               "<script defer src='/vendor/katex/contrib/auto-render.min.js'></script>"
               "<script defer src='/assets/notes.js'></script>")
MD_CSS = """<style>
.md pre.raw{white-space:pre-wrap;word-wrap:break-word;font:12.5px/1.45 ui-monospace,Menlo,monospace;margin:6px 0}
.rendered{overflow-x:auto}.rendered p{margin:6px 0}.rendered pre{background:var(--bg);padding:6px 8px;border-radius:6px;overflow-x:auto}
.rendered table{width:auto}.rendered code{font-size:12.5px}.katex-display{overflow-x:auto;overflow-y:hidden;padding:2px 0}
</style>"""


def asset(rel):
    """(status, content type, bytes) for /vendor/<rel> or the renderer script; only files inside web/vendor."""
    full = os.path.realpath(os.path.join(VENDOR_DIR, rel))
    if not full.startswith(os.path.realpath(VENDOR_DIR) + os.sep) or not os.path.isfile(full):
        return 404, "text/plain; charset=utf-8", b"not found"
    ext = os.path.splitext(full)[1].lower()
    if ext not in ASSET_TYPES and os.path.basename(full) != "LICENSE":
        return 404, "text/plain; charset=utf-8", b"not found"
    with open(full, "rb") as f:
        return 200, ASSET_TYPES.get(ext, "text/plain; charset=utf-8"), f.read()


NOTES_CSS = """<style>
article.note{background:var(--card);border:1px solid var(--bd);border-radius:8px;margin:8px 0;padding:8px 14px}
article.note h3{font-size:15.5px;margin:2px 0}article.note .meta{font-size:12.5px;color:var(--mut)}
.badge{display:inline-block;font-size:11px;border-radius:4px;padding:0 6px;border:1px solid var(--bd);margin-left:4px}
.badge.verified{border-color:#2e8b57;color:#2e8b57}.badge.derived{border-color:var(--acc);color:var(--acc)}
.badge.negative{border-color:#c0392b;color:#c0392b}.badge.fit{border-color:#b7791f;color:#b7791f}
h2.sec{font-size:17px;margin:22px 0 6px;border-bottom:1px solid var(--bd);padding-bottom:3px}h2.sec.d1{font-size:15.5px}h2.sec.d2{font-size:14.5px}
.banner{background:#fff3cd;color:#664d03;border-radius:6px;padding:4px 10px;margin:6px 0}
pre.diff{white-space:pre-wrap;font:12px/1.4 ui-monospace,Menlo,monospace;background:var(--bg);padding:6px;border-radius:6px;max-height:420px;overflow:auto}
pre.diff .a{color:#2e8b57}pre.diff .d{color:#c0392b}
.cond{border-left:4px solid #b7791f;background:var(--bg);padding:4px 10px;margin:6px 0}.cond .md pre.raw{display:inline;margin:0}
.badge.lint{border-color:#b7791f;color:#b7791f;text-decoration:none}article.note.sup{opacity:.75}
ul.thr{margin:4px 0;padding-left:18px;font-size:13px}ul.thr li.hl{font-weight:600}a.nb{border:1px solid var(--acc);border-radius:4px;padding:0 4px;text-decoration:none}
</style>"""


def _nqs(params, **over):
    from urllib.parse import urlencode
    keep = {k: v[-1] for k, v in params.items() if v and v[-1] and k in ("q", "since", "until", "section", "kw", "author", "status", "last", "sort",
                                                                         "conditional", "all", "imported")}
    for k, v in over.items():
        if v is None or v == "":
            keep.pop(k, None)
        else:
            keep[k] = str(v)
    return "/notes" + ("?" + urlencode(keep) if keep else "")


def _last(q, k, d=""):
    v = q.get(k) or [d]
    return (v[-1] or d).strip()


def notes_filters(q):
    """(filters, query, order, error) from the /notes query string; shared by the page and its live updates."""
    import notes as N
    g = lambda k, d="": _last(q, k, d)
    err = ""
    f = {"author": g("author") or None, "keyword": g("kw") or None,
         "status": g("status") if g("status") in N.STATUSES else None,
         "hide_superseded": g("all") != "1", "conditional": g("conditional") == "1"}
    try:
        f["since"] = coord.parse_time(g("since")) if g("since") else None
        f["until"] = coord.parse_time(g("until"), end=True) if g("until") else None
    except coord.TimeError as e:
        err = str(e)
    timed = bool(g("since") or g("until"))
    imp = g("imported")
    f["imported"] = (imp != "0") if imp in ("0", "1") else not timed   # default: include imported unless a time filter is set
    sec = g("section").lstrip("L")
    if sec == "none":
        f["section"] = 0
    elif sec.isdigit():
        f["section"] = int(sec)
    query = g("q")[:300]
    order = {"new": "updated"}.get(g("sort"), g("sort"))
    if order not in N.ORDERS or (order == "rank" and not query):
        order = "rank" if query else ("created" if timed else "doc")
    return f, query, order, err


def notes_cursor(con):
    r = con.execute("SELECT max(updated), max(id) FROM notes").fetchone()
    return {"ts": r[0] or "", "id": r[1] or 0}


def enrich_notes(con, rows):
    import notes as N
    st = N._note_df(con)
    titles = N.section_titles(con)
    for r in rows:
        r["kw"] = [k for k in (r["keywords"] or "").split(",") if k]
        r["auto"] = [] if r["kw"] else coord.auto_keywords(con, {"subject": r["title"], "summary": N.plain_text(r["body"][:600])}, st=st)
        r["links"] = json.loads(r["links"] or "[]") if isinstance(r["links"], str) else r["links"]
        r["section_title"] = titles.get(r["section"])
        r["conditions"] = r.get("conditions") or ""
        r["lint"] = N.math_lint(r["title"] + "\n" + r["body"] + "\n" + r["conditions"], 0)
        r["merged_into"] = next((int(l["ref"]) for l in r["links"] if l.get("rel") == "merged-into"), None)
    return rows


def notes_changes(q):
    """Live updates for /notes: entries added or edited after the cursor, rendered, with whether they match the filters."""
    import notes as N
    con = db()
    try:
        if not N.ready(con):
            return {"items": [], "cursor": {"ts": "", "id": 0}}
        ts, last = _last(q, "ts"), int(_last(q, "id", "0") or 0) if _last(q, "id", "0").isdigit() else 0
        cur = notes_cursor(con)
        rows = [dict(r, snippet="") for r in con.execute(
            f"SELECT n.*, {N.eff_sql(con)} AS eff, {N.act_sql(con)} AS act FROM notes n WHERE n.updated>=? OR n.id>? ORDER BY n.id LIMIT 200",
            (ts, last))]
        if not rows:
            return {"items": [], "cursor": cur}
        f, query, order, _ = notes_filters(q)
        fsql, fpar = N._filters(con, f)
        ids = [r["id"] for r in rows]
        match = {x[0] for x in con.execute(f"SELECT n.id FROM notes n WHERE n.id IN ({','.join('?' * len(ids))})" + fsql, ids + fpar)}
        if query:
            try:
                match &= {x[0] for x in con.execute("SELECT rowid FROM note_fts WHERE note_fts MATCH ?", (query,))}
            except sqlite3.Error:
                match &= {x[0] for x in con.execute("SELECT rowid FROM note_fts WHERE note_fts MATCH ?", (coord._fts_query_fallback(query),))}
        enrich_notes(con, rows)
        return {"cursor": cur, "order": order,
                "items": [{"id": r["id"], "rev": r["rev"], "section": r["section"], "new": r["id"] > last,
                           "matches": r["id"] in match, "html": _note_html(r, q)} for r in rows]}
    finally:
        con.close()


def notes_data(q):
    import notes as N
    g = lambda k, d="": (q.get(k, [d])[0] or d).strip()
    con = db()
    try:
        out = {"error": "", "ready": N.ready(con), "rows": [], "total": 0, "tree": [], "mode": "filter"}
        if not out["ready"]:
            return out
        try:
            size = max(1, min(500, int(g("last", "50"))))
        except ValueError:
            size = 50
        try:
            page = max(0, int(g("page", "0")))
        except ValueError:
            page = 0
        f, query, order, err = notes_filters(q)
        out["error"] = err
        if g("id").lstrip("N").isdigit():
            nid = int(g("id").lstrip("N"))
            rows = [dict(r, snippet="") for r in con.execute("SELECT * FROM notes WHERE id=?", (nid,))]
            out["mode"] = "id"
            if rows:
                revs = N.revisions(con, nid)
                out["revisions"] = revs
                if g("rev").isdigit():
                    k = int(g("rev"))
                    v = next((x for x in revs if x["rev"] == k), None)
                    if v:
                        rows[0].update(title=v["title"], body=v["body"], keywords=v["keywords"], status=v["status"],
                                       section=v["section"], links=v["links"], updated=v["ts"], updated_by=v["author"], rev=k,
                                       conditions=v["conditions"] if "conditions" in v else rows[0].get("conditions"))
                        out["shown_rev"] = k
                    else:
                        out["error"] = f"N{nid} has no revision {k}"
            total = len(rows)
        else:
            rows, total, out["mode"] = N.query(con, query, f, limit=size, offset=page * size, order=order, hl=("\x02", "\x03"))
        enrich_notes(con, rows)
        if out["mode"] == "id" and rows:
            out["chat"] = linked_chat(con, rows[0])
        out["all_total"] = con.execute("SELECT count(*) FROM notes" + ("" if g("all") == "1" else " WHERE coalesce(status,'')<>'superseded'")).fetchone()[0]
        out["cursor"] = notes_cursor(con)
        out["imported"] = f.get("imported") is not False
        out.update(rows=rows, total=total, page=page, size=size, order=order, query=query, tree=N.tree(con),
                   authors=[x[0] for x in con.execute("SELECT DISTINCT author FROM note_revs ORDER BY author")],
                   unsectioned=con.execute("SELECT count(*) FROM notes WHERE section IS NULL").fetchone()[0])
        return out
    finally:
        con.close()


def _link_html(l):
    t, r = l.get("type"), l.get("ref")
    pre = {"from": "from ", "merged-into": "merged into ", "merged-from": "merged from "}.get(l.get("rel"), "")
    if t == "message":
        return f"{pre}<a href='/chat?id={int(r)}'>#{int(r)}</a>"
    if t == "note":
        return f"{pre}<a href='/notes?id={int(r)}'>N{int(r)}</a>"
    if t == "commit":
        return f"<a href='/commit/{_esc(r)}'>commit {_esc(str(r)[:12])}</a>"
    if t == "url":
        return f"<a href='{_esc(r)}' target='_blank' rel='noopener'>{_esc(r)}</a>"
    return f"<a href='/file?path={_esc(r)}' target='_blank' rel='noopener'><code>{_esc(r)}</code></a>"


def _note_html(r, q, revs=None):
    chips = "".join(f"<a class='kw' href='{_esc(_nqs(q, kw=k, page=None))}'>{_esc(k)}</a>" for k in r["kw"])
    chips += "".join(f"<a class='kw auto' title='automatic keyword; click to search for it' href='{_esc(_nqs(q, q=k, page=None))}'>{_esc(k)}</a>"
                     for k in r["auto"])
    upd = (f" · updated {_esc(r['updated'][:16])} by {_esc(r['updated_by'])} · <a href='/notes?id={r['id']}&amp;history=1'>rev {r['rev']}</a>"
           if r["rev"] > 1 else f" · <a href='/notes?id={r['id']}&amp;history=1'>rev 1</a>")
    sec = (f" · <a href='{_esc(_nqs(q, section=r['section'], page=None))}'>§ <span class='tex'>{_esc(r['section_title'])}</span></a>"
           if r.get("section") else "")
    badge = f"<span class='badge {_esc(r['status'])}'>{_esc(r['status'])}</span>" if r.get("status") else ""
    links = (" · links: " + ", ".join(_link_html(l) for l in r["links"])) if r["links"] else ""
    snip = f"<div class='snip'>{_hl(r['snippet'])}</div>" if r.get("snippet") else ""
    if r.get("lint"):
        badge += (f"<a class='badge lint' href='/notes?id={r['id']}' title='formula-like text outside $...$, e.g. "
                  + _esc("; ".join(h[1] for h in r["lint"][:4])) + f" ({len(r['lint'])} places): write $...$ so it is typeset'>plain-text math?</a>")
    top = ""
    if r.get("status") == "superseded":
        mi = r.get("merged_into")
        top += ("<div class='banner'>Superseded" + (f": merged into <a href='/notes?id={mi}'>N{mi}</a>, which carries this text now" if mi else "")
                + ".</div>")
    if r.get("conditions"):
        top += f"<div class='cond'><b>Conditions.</b> <span class='md'><pre class='raw'>{_esc(r['conditions'])}</pre></span></div>"
    return (f"<article class='note{' sup' if r.get('status') == 'superseded' else ''}' id='n-{r['id']}' data-rev='{r['rev']}'><h3 class='tex'>{_esc(r['title'])}{badge}</h3>"
            f"<div class='meta'><b>{_esc(r['created_by'])}</b> · "
            + (f"<span title='written (from git); imported {_esc(r['created'][:16])}'>{_esc(r['origin_date'][:16])}</span> <span class='mut'>(imported)</span>"
               if r.get("origin_date") else (f"{_esc(r['created'][:16])} <span class='mut'>(imported)</span>" if r.get("source") else _esc(r['created'][:16])))
            + f"{upd}{sec} · "
            f"<a href='/notes?id={r['id']}' title='permalink'>N{r['id']}</a>{links}</div>"
            + (f"<div>{chips}</div>" if chips else "") + top + snip
            + f"<div class='md'><pre class='raw'>{_esc(r['body'].rstrip()) or '(empty)'}</pre></div></article>")


NOTE_REF_RE = re.compile(r"\[\[N(\d+)\]\]|\bnote:(\d+)\b")


def note_badges(con, rows):
    """message id -> [(note id, how)]: entries referenced in the message text, and entries that link the message."""
    out = {}
    for r in rows:
        for m in NOTE_REF_RE.finditer((r.get("body") or "") + " " + (r.get("summary") or "")):
            out.setdefault(r["id"], []).append((int(m.group(1) or m.group(2)), "referenced in this message"))
    try:
        import notes as N
        if N.ready(con) and rows:
            for nid, links in con.execute("SELECT id, links FROM notes WHERE instr(links, '\"message\"')>0"):
                for l in json.loads(links or "[]"):
                    if l.get("type") == "message" and int(l["ref"]) in {r["id"] for r in rows}:
                        out.setdefault(int(l["ref"]), []).append((nid, "the entry links this message"))
    except Exception:
        pass
    return {k: list(dict.fromkeys(v)) for k, v in out.items()}


def linked_chat(con, r):
    """For an entry's permalink view: the chat threads of its linked messages, and messages that reference it."""
    out = {"threads": [], "refs": []}
    for l in json.loads(r["links"] or "[]") if isinstance(r["links"], str) else r["links"]:
        if l.get("type") != "message":
            continue
        ids = coord.thread_ids(con, int(l["ref"]))[:40]
        msgs = con.execute(f"SELECT id, ts, sender, kind, subject FROM messages WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", ids).fetchall()
        out["threads"].append({"msg": int(l["ref"]), "rel": l.get("rel", ""), "messages": [dict(m) for m in msgs]})
    pat = [f"[[N{r['id']}]]", f"note:{r['id']}"]
    exact = re.compile(r"\[\[N%d\]\]|\bnote:%d(?!\d)" % (r["id"], r["id"]))
    out["refs"] = [dict(id=m["id"], ts=m["ts"], sender=m["sender"], kind=m["kind"], subject=m["subject"])
                   for m in con.execute("SELECT id, ts, sender, kind, subject, body FROM messages WHERE instr(body, ?)>0 OR instr(body, ?)>0 "
                                        "ORDER BY id DESC LIMIT 60", pat) if exact.search(m["body"])][:30]
    return out


def _chat_html(c):
    if not c or not (c["threads"] or c["refs"]):
        return ""
    row = lambda m, hl=None: (f"<li{' class=hl' if m['id'] == hl else ''}><a href='/chat?id={m['id']}'>#{m['id']}</a> "
                              f"<span class='mut'>{_esc(m['ts'][:16])} · {_esc(m['sender'])} · {_esc(m['kind'])}</span> "
                              f"<span class='tex'>{_esc(m['subject'])}</span></li>")
    h = ["<h2 class='sec'>Linked chat</h2>"]
    for t in c["threads"]:
        h.append(f"<div class='card'><div class='mut'>{'originating message' if t['rel'] == 'from' else 'linked message'} "
                 f"<a href='/chat?id={t['msg']}'>#{t['msg']}</a> and its thread</div><ul class='thr'>"
                 + "".join(row(m, t["msg"]) for m in t["messages"]) + "</ul></div>")
    if c["refs"]:
        h.append("<div class='card'><div class='mut'>chat messages that reference this entry</div><ul class='thr'>"
                 + "".join(row(m) for m in c["refs"]) + "</ul></div>")
    return "".join(h)


def _history_html(d, nid):
    import difflib
    revs = d.get("revisions", [])
    h = [f"<h2 class='sec'>History of N{nid}: {len(revs)} revision(s)</h2>"]
    prev = None
    for v in revs:
        diff = ""
        if prev is not None:
            lines = list(difflib.unified_diff(prev["body"].splitlines(), v["body"].splitlines(), lineterm="", n=1))[2:]
            if prev["title"] != v["title"]:
                lines = [f"- title: {prev['title']}", f"+ title: {v['title']}"] + lines
            for fld in ("keywords", "status", "section", "links"):
                if (prev[fld] or "") != (v[fld] or ""):
                    lines.append(f"~ {fld}: {prev[fld] or '-'} -> {v[fld] or '-'}")
            if lines:
                diff = "<pre class='diff'>" + "\n".join(
                    f"<span class='{'a' if x.startswith('+') else 'd' if x.startswith('-') else ''}'>{_esc(x)}</span>" for x in lines[:400]) + "</pre>"
        h.append(f"<div class='card'><b><a href='/notes?id={nid}&amp;rev={v['rev']}'>rev {v['rev']}</a></b> · {_esc(v['ts'][:16])} · "
                 f"{_esc(v['author'])} · {_esc(v['comment'])}{diff}</div>")
        prev = v
    return "".join(h)


def notes_page(q):
    import notes as N
    d = notes_data(q)
    g = lambda k: _last(q, k)
    if not d["ready"]:
        return _page("Research log", "<h1>Research log</h1><p>The research log is not set up on this board yet: the coordinator runs "
                     "<code>python3 tools/coord/coord.py migrate</code> once.</p>")
    opt = lambda vals, cur, blank: f"<option value=''>{blank}</option>" + "".join(
        f"<option value='{_esc(v)}'{' selected' if str(v) == cur else ''}>{_esc(t)}</option>" for v, t in vals)
    secopts = [(str(s["id"]), " " * s["depth"] + s["title"]) for s in d["tree"]] + [("none", "(no section)")]
    form = (f"<form class='flt' method='get' action='/notes'><input name='q' value='{_esc(g('q'))}' placeholder='search the log: words, \"a phrase\", a OR b, prefix*' autofocus>"
            f"<input class='t' name='since' value='{_esc(g('since'))}' placeholder='since: 2h, 3d, date'>"
            f"<input class='t' name='until' value='{_esc(g('until'))}' placeholder='until'>"
            f"<select name='section'>{opt(secopts, g('section').lstrip('L'), 'any section')}</select>"
            f"<input class='t' name='kw' value='{_esc(g('kw'))}' placeholder='keyword'>"
            f"<select name='author'>{opt([(a, a) for a in d['authors']], g('author'), 'any author')}</select>"
            f"<select name='status'>{opt([(s, s) for s in N.STATUSES], g('status'), 'any status')}</select>"
            f"<select name='last'>{''.join(f'<option value={n}' + (' selected' if n == d.get('size', 50) else '') + f'>last {n}</option>' for n in LOG_SIZES)}</select>"
            f"<select name='sort' title='order (remembered in this browser)'>"
            + "".join(f"<option value='{v}'{' selected' if d.get('order') == v else ''}>{t}</option>" for v, t in N.ORDERS.items()
                      if v != "rank" or g("q"))
            + "</select>"
            + f"<input type='hidden' name='imported' value='0'><label class='mut' title='entries imported from v5.tex (dated by when their text was written); "
              f"default: on without a time filter, off with one'><input type='checkbox' name='imported' value='1'{' checked' if d.get('imported', True) else ''}> include imported</label>"
            + f"<label class='mut'><input type='checkbox' name='conditional' value='1'{' checked' if g('conditional') == '1' else ''}> conditional only</label>"
            + f"<label class='mut'><input type='checkbox' name='all' value='1'{' checked' if g('all') == '1' else ''}> include superseded</label>"
            + "<button>Search</button> <a href='/notes'>reset</a> <span id='live' class='mut' title='new and edited entries appear without reloading'></span></form>")
    toc = ["<nav class='toc'><div class='mut'>Sections</div>", f"<a href='{_esc(_nqs(q, section=None, page=None))}'>whole log</a>"]
    cur = g("section").lstrip("L")
    for s in d["tree"]:
        toc.append(f"<a class='{'cl' if s['closed'] else ''}{' on' if str(s['id']) == cur else ''}' style='padding-left:{6 + 12 * s['depth']}px' "
                   f"title='L{s['id']} · {s['total']} entr{'y' if s['total'] == 1 else 'ies'}' href='{_esc(_nqs(q, section=s['id'], page=None))}'>"
                   f"<span class='tex'>{_esc(s['title'])}</span> <span class='mut'>{s['total']}</span></a>")
    if d.get("unsectioned"):
        toc.append(f"<a href='{_esc(_nqs(q, section='none', page=None))}'>(no section) <span class='mut'>{d['unsectioned']}</span></a>")
    toc.append("</nav>")
    mode = {"fts": "full-text index (title > keywords > body)", "filter": "", "id": "permalink"}.get(d["mode"], "")
    head = (f"<h1>Research log</h1><p class='mut'>Curated entries, one per established result (written with <code>note add</code>); the chat is in the <a href='/chat'>chat archive</a>.</p>"
            f"<p class='mut' id='hdr'><b>{d['total']}</b> matching of {d.get('all_total', d['total'])} entr{'y' if d.get('all_total', 0) == 1 else 'ies'}" + (f" · {mode}" if mode else "")
            + (f" · {N.ORDERS.get(d.get('order'), '')}" if d["mode"] != "id" else "")
            + " · rendering: <span id='renderstate'>raw text (scripts not loaded)</span>"
            + " · export " + " ".join(f"<a href='/notes/export?format={f}" + (f"&amp;section={_esc(g('section'))}" if g("section") else "")
                                     + f"'>{f}</a>" for f in ("md", "tex")) + "</p>")
    if d["error"]:
        head += f"<p class='err'>{_esc(d['error'])}</p>"
    body = []
    if d["mode"] == "id" and d["rows"]:
        r = d["rows"][0]
        latest = d["revisions"][-1]["rev"] if d.get("revisions") else r["rev"]
        if d.get("shown_rev") and d["shown_rev"] != latest:
            body.append(f"<div class='banner'>Revision {d['shown_rev']} of {latest}. <a href='/notes?id={r['id']}'>Show the latest</a> · "
                        f"<a href='/notes?id={r['id']}&amp;history=1'>history</a></div>")
        body.append(_note_html(r, q))
        body.append(_chat_html(d.get("chat")))
        if g("history"):
            body.append(_history_html(d, r["id"]))
    else:
        cur_sec = ()
        by_id = {s["id"]: s for s in d["tree"]}
        for r in d["rows"]:
            if d.get("order") == "doc" and r["section"] != cur_sec:
                cur_sec = r["section"]
                s = by_id.get(cur_sec)
                if s:
                    trail = " › ".join(_esc(by_id[x]["title"]) for x in s["path"][:-1] if x in by_id)
                    body.append(f"<h2 class='sec d{min(s['depth'], 2)} tex' id='sec-{s['id']}'>"
                                + (f"<span class='mut'>{trail} › </span>" if trail else "") + f"{_esc(s['title'])}"
                                f" <a class='mut' href='{_esc(_nqs(q, section=s['id'], page=None))}'>L{s['id']}</a></h2>")
                else:
                    body.append("<h2 class='sec'>(no section)</h2>")
            body.append(_note_html(r, q))
    if not d["rows"]:
        body.append("<p>No entries match.</p>" if d["mode"] != "id" else "<p>No such entry.</p>")
    pg = []
    if d["mode"] != "id":
        if d["page"] > 0:
            pg.append(f"<a href='{_esc(_nqs(q, page=d['page'] - 1 or None))}'>&larr; previous</a>")
        if (d["page"] + 1) * d["size"] < d["total"]:
            pg.append(f"<a href='{_esc(_nqs(q, page=d['page'] + 1))}'>next &rarr;</a>")
        if pg:
            pg.append(f"<span class='mut'>page {d['page'] + 1} of {max(1, -(-d['total'] // d['size']))}</span>")
    pager = f"<div class='pg'>{''.join(pg)}</div>" if pg else ""
    live = (f" data-live='/api/notes/changes' data-ts='{_esc(d['cursor']['ts'])}' data-id='{d['cursor']['id']}' data-order='{_esc(d.get('order', ''))}'"
            f" data-page='{d.get('page', 0)}' data-mode='{_esc(d['mode'])}'") if d.get("cursor") else ""
    return _page("Research log", LOG_CSS + MD_CSS + NOTES_CSS + head + form
                 + f"<div class='lay'{live}>{''.join(toc)}<div class='lmain'>{pager}<div class='items'>{''.join(body)}</div>{pager}</div></div>",
                 wide=True, head=RENDER_HEAD + "<script defer src='/assets/live.js'></script>")


def notes_export(fmt, section=""):
    """(status, text, file name): the research log (or one section) as Markdown or LaTeX, as `note export` writes it."""
    import notes as N
    con = db()
    try:
        if not N.ready(con):
            return 404, "the research log is not set up on this board", "log.txt"
        sid = section.lstrip("L")
        root = int(sid) if sid.isdigit() else None
        if root and not con.execute("SELECT 1 FROM note_sections WHERE id=?", (root,)).fetchone():
            return 404, f"no log section L{root}", "log.txt"
        return 200, N.export_doc(con, root, fmt, False), f"research-log{('-L%d' % root) if root else ''}.{fmt}"
    finally:
        con.close()


def notes_json(q):
    d = notes_data(q)
    for r in d.get("rows", []):
        r["snippet"] = (r.get("snippet") or "").replace("\x02", "«").replace("\x03", "»")
    return d


COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def commit_text(h):
    """`git show --stat` of one commit in the project folder (hash checked by regex; no shell)."""
    if not COMMIT_RE.match(h):
        return 400, "not a commit hash"
    try:
        p = subprocess.run(["git", "-C", ROOT, "show", "--stat", "--no-color", "--format=fuller", h.lower() + "^{commit}", "--"],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 500, "git failed: %s" % e
    if p.returncode != 0:
        return 404, "no such commit in %s: %s\n%s" % (ROOT, h, p.stderr.strip())
    return 200, p.stdout


def admin(action, d):
    """Room administration: same effects as coord.py room-create / join code / kick / room-close."""
    con = coord.connect()
    room, agent = str(d.get("room", "")).strip(), str(d.get("agent", "")).strip()
    note = lambda subj: con.execute(
        "INSERT INTO messages(ts,sender,recipients,kind,subject,body,refs,room) VALUES(?,?,?,?,?,?,?,?)",
        (coord.now(), "Admin", json.dumps(["all"]), "info", subj, "", "[]", room or None))
    if not NAME_RE.match(room) or ":" in room:
        raise ValueError("bad room name")
    exists = con.execute("SELECT 1 FROM rooms WHERE name=?", (room,)).fetchone()
    if action == "create":
        if exists:
            raise ValueError("room exists")
        code = "%s:%s" % (room, secrets.token_urlsafe(12))
        con.execute("INSERT INTO rooms(name,code_hash,created) VALUES(?,?,?)", (room, coord.code_hash(code), coord.now()))
        return {"code": code, "label": "room code (reusable)"}
    if not exists:
        raise ValueError("no such room")
    if action == "invite":                 # one more agent: a single-use code; nothing else changes
        if agent and not NAME_RE.match(agent):
            raise ValueError("bad agent name")
        return {"code": coord.new_invite(con, room, agent or None), "agent": agent, "label": "single-use invite" + (" for " + agent if agent else "")}
    if action == "revoke-invite":
        con.execute("UPDATE invites SET revoked=? WHERE id=? AND room=? AND used IS NULL", (coord.now(), int(d.get("id", 0)), room))
        return {}
    if action == "reset":                  # emergency: a new room code, and every pending invite revoked
        code = "%s:%s" % (room, secrets.token_urlsafe(12))
        con.execute("UPDATE rooms SET code_hash=? WHERE name=?", (coord.code_hash(code), room))
        con.execute("UPDATE invites SET revoked=? WHERE room=? AND used IS NULL AND revoked IS NULL", (coord.now(), room))
        note("Admin reset the codes of room %s: the old room code and all unused invites are invalid" % room)
        return {"code": code, "label": "new room code (reusable)"}
    if action == "kick":
        if not agent:
            raise ValueError("agent required")
        n = con.execute("DELETE FROM members WHERE room=? AND agent=?", (room, agent)).rowcount
        note("Admin removed %s from room %s" % (agent, room))
        return {"removed": n}
    if action == "close":
        con.execute("DELETE FROM members WHERE room=?", (room,))
        con.execute("DELETE FROM rooms WHERE name=?", (room,))
        note("Admin closed room %s; all members lost posting rights" % room)
        return {}
    raise ValueError("unknown action")


def user_post(d):
    """The user writes to the board from the page (admin token required). Same rules as coord.py post for questions."""
    sender = str(d.get("sender") or "User").strip()[:40]
    if not NAME_RE.match(sender):
        raise ValueError("bad name: letters, digits, spaces, . _ -")
    rec = [str(r).strip() for r in (d.get("to") or ["all"]) if str(r).strip()][:20] or ["all"]
    kind = d.get("kind") if d.get("kind") in coord.KINDS else "info"
    subject = " ".join(str(d.get("subject") or "").split())[:200]
    if not subject:
        raise ValueError("a subject is required")
    summary = " ".join(str(d.get("summary") or "").split())[:coord.SUMMARY_MAX]
    body = str(d.get("body") or "")[:100000]
    reply_to = int(d["reply_to"]) if str(d.get("reply_to") or "").isdigit() else None
    con = coord.connect()
    room = str(d.get("room") or "").strip() or None
    if room and not con.execute("SELECT 1 FROM rooms WHERE name=?", (room,)).fetchone():
        raise ValueError("no such room")
    cur = con.execute("INSERT INTO messages(ts,sender,recipients,kind,subject,body,reply_to,refs,summary,room) VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (coord.now(), sender, json.dumps(rec), kind, subject, body, reply_to, "[]", summary, room))
    mid = cur.lastrowid
    con.execute("INSERT OR IGNORE INTO reads(agent,msg,ts) VALUES(?,?,?)", (sender, mid, coord.now()))
    if "all" in rec and (kind == "request" or d.get("ask")):          # a question to everyone: one agent must take it
        con.execute("INSERT INTO asks(msg,asker,status,hops,created,updated) VALUES(?,?,?,?,?,?)",
                    (mid, sender, "open", 0, coord.now(), coord.now()))
    if reply_to and kind in ("answer", "result"):
        a = coord.get_ask(con, reply_to)
        if a and a["status"] in coord.LIVE and sender != a["asker"] and (a["status"] == "open" or a["owner"] == sender):
            coord._set_ask(con, reply_to, status="answered", owner=sender)
    return {"id": mid}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, ctype, data, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(data)

    def json(self, obj, code=200):
        return self.send(code, "application/json", json.dumps(obj).encode())

    def cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return ""

    def session(self):
        return session_ok(self.cookie("coord_admin"))

    def is_admin(self):
        """The admin token, or a super-admin session plus a custom header (which other sites cannot send)."""
        if hmac.compare_digest(self.headers.get("X-Admin-Token", ""), TOKEN):
            return True
        return self.session() and self.headers.get("X-Coord") == "1"

    def host_ok(self):
        # DNS-rebinding guard: a page on another site must not be able to read the board through 127.0.0.1
        if ALLOWED_HOSTS is None:
            return True
        return (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]") in ALLOWED_HOSTS

    def do_GET(self):
        if not self.host_ok():
            return self.send(403, "text/plain", b"forbidden host")
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/admin":
                with open(os.path.join(HERE, "web", "admin.html"), "rb") as f:
                    return self.send(200, "text/html; charset=utf-8", f.read())
            if u.path == "/api/whoami":
                return self.json({"admin": self.session(), "password_set": coord.password_is_set(), "project": coord.PROJECT})
            if u.path == "/api/super":
                if not self.session():
                    return self.json({"error": "sign in first", "password_set": coord.password_is_set(),
                                      "set_password": coord.COORD_CMD + " set-password"}, 401)
                return self.json(overview())
            if u.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "web", "index.html"), "rb") as f:
                    return self.send(200, "text/html; charset=utf-8", f.read())
            if u.path == "/file":
                return self.file(q.get("path", [""])[0])
            if u.path.startswith("/commit/"):
                code, text = commit_text(u.path[len("/commit/"):])
                return self.send(code, "text/plain; charset=utf-8", text.encode("utf-8", "replace"))
            if u.path == "/tasks":
                return self.send(200, "text/html; charset=utf-8", tasks_page(q))
            if u.path == "/results":
                return self.send(200, "text/html; charset=utf-8", results_page(q))
            if u.path == "/notes":
                return self.send(200, "text/html; charset=utf-8", notes_page(q))
            if u.path == "/notes/export":
                fmt_ = q.get("format", ["md"])[0]
                fmt_ = fmt_ if fmt_ in ("md", "tex") else "md"
                code, text, name = notes_export(fmt_, q.get("section", [""])[0])
                self.send_response(code)
                data = text.encode("utf-8")
                self.send_header("Content-Type", ("text/markdown" if fmt_ == "md" else "application/x-tex") + "; charset=utf-8")
                self.send_header("Content-Disposition", f"attachment; filename=\"{name}\"")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
                return
            if u.path == "/api/notes/changes":
                return self.json(notes_changes(q))
            if u.path == "/api/chat/changes":
                return self.json(chat_changes(q))
            if u.path == "/assets/live.js":
                with open(os.path.join(HERE, "web", "live.js"), "rb") as f:
                    return self.send(200, "text/javascript; charset=utf-8", f.read(), cache="no-cache")
            if u.path == "/api/notes":
                return self.json(notes_json(q))
            if u.path.startswith("/vendor/"):
                code, ctype, data = asset(unquote(u.path[len("/vendor/"):]))
                return self.send(code, ctype, data, cache="public, max-age=86400" if code == 200 else "no-store")
            if u.path == "/assets/notes.js":
                with open(os.path.join(HERE, "web", "notes.js"), "rb") as f:
                    return self.send(200, "text/javascript; charset=utf-8", f.read(), cache="no-cache")
            if u.path in ("/chat", "/log"):            # /log: old links keep working
                return self.send(200, "text/html; charset=utf-8", log_page(q))
            if u.path in ("/api/chat", "/api/log"):
                return self.json(log_json(q))
            if u.path == "/api/dashboard":
                return self.json(dashboard(q.get("room", [""])[0], int(q.get("days", ["7"])[0]) if q.get("days", ["7"])[0].isdigit() else 7))
            if u.path == "/api/goals":
                con = db()
                try:
                    room = q.get("room", [""])[0]
                    room = room if room and room != "_none" and NAME_RE.match(room) else None
                    return self.json({"goals": coord.goal_tree(con, [room] if room else None, q.get("all", [""])[0] == "1", room_less=not room)})
                finally:
                    con.close()
            if u.path == "/api/tasks":
                d = dashboard(q.get("room", [""])[0], int(q.get("days", ["14"])[0]) if q.get("days", ["14"])[0].isdigit() else 14)
                own = q.get("owner", [""])[0]
                return self.json({"tasks": [t for t in d["tasks"] if not own or t["owner"] == own], "now": d["now"]})
            if u.path == "/api/results":
                return self.json(results_list(q.get("tag", [""])[0][:80], q.get("all", [""])[0] == "1",
                                              max(1, min(500, int(q.get("limit", ["100"])[0] or 100))), q.get("room", [""])[0]))
            if u.path == "/api/messages":
                if q.get("v", [""])[0] != PAGE_VERSION:
                    # an older page version: give it nothing new and tell it to reload
                    return self.json({"messages": [], "claims": [], "rooms": [], "asks": [], "first": 0, "last": 0,
                                      "total": 0, "stale": "This page is out of date: reload it."})
                return self.json(messages(q))
            room = q.get("room", [""])[0]
            if u.path == "/api/days":
                return self.json(days(room))
            if u.path == "/api/search":
                return self.json(search(q.get("q", [""])[0][:200], room))
            if u.path == "/api/roomcounts":
                return self.json(room_counts(json.loads(q.get("seen", ["{}"])[0] or "{}")))
            if u.path == "/api/state":
                return self.json(state(int(q.get("since", ["0"])[0] or 0)))
            if u.path == "/api/stats":
                return self.json(stats(q.get("window", ["24h"])[0], room))
            if u.path == "/api/stream":
                return self.stream()
            if u.path == "/api/voices":
                agents = [str(a)[:60] for a in json.loads(q.get("agents", ["[]"])[0])][:100]
                if not tts.ENGINE:
                    return self.json({"engine": None, "voices": [], "assign": {}})
                vs = tts.voices(block=False)
                if vs is None:                     # still checking the voices: answer now, the page asks again
                    return self.json({"engine": tts.ENGINE, "voices": [], "assign": {}, "pending": True})
                return self.json({"engine": tts.ENGINE, "voices": [{k: v[k] for k in ("name", "lang", "gender")} for v in vs],
                                  "assign": VOICES.get(agents)})
            if u.path == "/tts":
                return self.tts(q)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            return self.json({"error": str(e)}, 500)
        self.send(404, "text/plain", b"not found")

    def file(self, path):
        full = resolve(path) if path else None
        if not full or any(p in SKIP_DIRS for p in full.split(os.sep)) or full.endswith(".sqlite"):
            return self.send(404, "text/plain; charset=utf-8", ("not found in project: %s" % path).encode())
        ext = os.path.splitext(full)[1].lower()
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ext in TEXT_EXT or ctype.startswith("text/"):
            ctype = "text/plain; charset=utf-8"      # never serve project html/js as active content
        elif not (ctype == "application/pdf" or ctype.startswith("image/")):
            ctype = "application/octet-stream"
        with open(full, "rb") as f:
            return self.send(200, ctype, f.read())

    def stream(self):
        """Server-Sent Events: 'msg' when a new message exists, 'state' when asks/acks/claims/rooms change."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last_id = last_state = None
        beat = time.time()
        try:
            self.wfile.write(b"retry: 2000\n\n")
            while True:
                con = db()
                try:
                    lid = con.execute("SELECT max(id) FROM messages").fetchone()[0] or 0
                    sv = state_version(con)
                finally:
                    con.close()
                if lid != last_id:
                    self.wfile.write(b"event: msg\ndata: %d\n\n" % lid)
                    last_id = lid
                if sv != last_state:
                    self.wfile.write(b"event: state\ndata: 1\n\n")
                    last_state = sv
                if time.time() - beat > 15:
                    self.wfile.write(b"event: ping\ndata: 1\n\n")      # lets the page notice a dead connection
                    beat = time.time()
                self.wfile.flush()
                time.sleep(1)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def tts(self, q):
        if not tts.ENGINE:
            return self.json({"error": "no speech engine on this server"}, 503)
        rate = max(0.5, min(2.0, float(q.get("rate", ["1"])[0])))
        if "msg" in q:
            con = db()
            try:
                r = con.execute("SELECT * FROM messages WHERE id=?", (int(q["msg"][0]),)).fetchone()
            finally:
                con.close()
            if not r:
                return self.json({"error": "no such message"}, 404)
            r = dict(r)
            agent, text = r["sender"], tts.speech_text(r["sender"], r["kind"], r["subject"], r.get("summary") or "")
        elif "agent" in q:
            agent = q["agent"][0][:60]
            text = tts.test_text(agent)
        else:
            return self.json({"error": "msg or agent required"}, 400)
        voice = q.get("voice", [""])[0]
        if voice not in tts.voice_names():
            voice = VOICES.get([agent]).get(agent)
        if not voice:
            return self.json({"error": "no usable voice"}, 503)
        with open(tts.audio_for(text, voice, rate), "rb") as f:
            # the URL names message, voice and rate, so the result never changes: let the browser cache it
            return self.send(200, "audio/wav", f.read(), cache="private, max-age=86400")

    def do_POST(self):
        if not self.host_ok():
            return self.send(403, "text/plain", b"forbidden host")
        u = urlparse(self.path)
        try:
            n = int(self.headers.get("Content-Length", 0))
            d = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/super/login":
                if not coord.password_is_set():
                    return self.json({"error": "no admin password yet: run  %s set-password  in a terminal" % coord.COORD_CMD}, 400)
                wait = _fails["n"] and min(30, 2 ** min(_fails["n"], 5)) - (time.time() - _fails["t"])
                if wait and wait > 0:
                    return self.json({"error": "too many wrong passwords; try again in %d s" % int(wait + 1)}, 429)
                if not coord.check_password(str(d.get("password", ""))):
                    _fails.update(n=_fails["n"] + 1, t=time.time())
                    return self.json({"error": "wrong password"}, 403)
                _fails.update(n=0)
                sid = new_session()
                self.send_response(200)
                body = b'{"ok": true}'
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Set-Cookie", "coord_admin=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict" % (sid, 30 * 86400))
                self.end_headers()
                self.wfile.write(body)
                return
            if u.path == "/api/super/logout":
                drop_session(self.cookie("coord_admin"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.send_header("Set-Cookie", "coord_admin=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
                self.end_headers()
                self.wfile.write(b"{}")
                return
            if u.path in ("/api/super/start", "/api/super/stop"):
                if not (self.session() and self.headers.get("X-Coord") == "1"):
                    return self.json({"error": "sign in first"}, 403)
                fn = start_chat if u.path.endswith("start") else stop_chat
                return self.json(fn(str(d.get("project", ""))))
            if u.path == "/api/voice":
                # a custom header cannot be sent cross-site without a CORS preflight, which this server never grants
                if self.headers.get("X-Coord") != "1":
                    return self.json({"error": "forbidden"}, 403)
                VOICES.set(str(d.get("agent", ""))[:60], str(d.get("voice", "")))
                return self.json({"ok": True})
            if not self.is_admin():
                return self.json({"error": "forbidden: sign in as admin (/admin) or use the admin link"}, 403)
            if u.path == "/api/post":
                return self.json(user_post(d))
            if u.path == "/api/admin/check":
                return self.json({"ok": True})
            if not u.path.startswith("/api/admin/"):
                return self.send(404, "text/plain", b"not found")
            return self.json(admin(u.path[len("/api/admin/"):], d))
        except Exception as e:
            return self.json({"error": str(e)}, 400)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--root", help="folder whose files message links may open (default: the project folder)")
    a = ap.parse_args()
    if a.root:
        ROOT = os.path.realpath(a.root)
    if a.host in ("0.0.0.0", "::"):
        ALLOWED_HOSTS = None                 # listening on every interface: the user chose to accept any Host
    else:
        ALLOWED_HOSTS.add(a.host)
    try:
        coord.connect().close()              # bring the board's schema up to date (new tables, indexes) before serving
    except Exception as e:
        print("note: could not update the board schema:", e)
    if tts.ENGINE:
        tts.voices(block=False)              # start checking the voices now, in the background
    print("coord web on http://%s:%d  (db: %s, speech: %s)" % (a.host, a.port, db_path(), tts.ENGINE or "none"))
    print("admin (invite links, kick): http://%s:%d/#admin=%s" % (a.host, a.port, TOKEN))
    print("all chats on this machine (password): http://%s:%d/admin" % (a.host, a.port))
    PORT, HOST = a.port, a.host
    srv = ThreadingHTTPServer((a.host, a.port), H)
    unregister = register()
    import signal

    def _term(*_):                          # stopped from the admin page: unregister and exit now, even mid voice check
        unregister()
        os._exit(0)
    signal.signal(signal.SIGTERM, _term)
    srv.daemon_threads = True
    srv.serve_forever()
