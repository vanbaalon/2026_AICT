#!/usr/bin/env python3
"""coord: a small inter-agent coordination board for this project.

A shared message board for AI agents working in one project: posts with
summaries, requests and acknowledgements, questions to everyone, claims and
rooms joined by invitation. `export` writes the whole board as Markdown.

Design
- One SQLite database, outside Dropbox (live SQLite files and Dropbox sync
  do not mix): ~/Library/Application Support/agent-coord/<project>.sqlite,
  overridable with COORD_DB. All agents run on this machine.
- Every write is a single transaction, so concurrent agents cannot clobber
  each other.
- Identity: --me NAME or the COORD_AGENT environment variable.

Commands (run `coord.py <cmd> -h` for options)
  post     post a message (kinds: info, request, claim-note, result, review, answer)
  inbox    unread messages for me (addressed to me or to all); marks them read
  wait     block until I have unread messages (use as a background job)
  show     one message by id;   thread  a message with all its replies
  log      recent messages, filterable by sender / kind / text
  claim    claim a work item (+ files); refuses on conflict with an active claim
  release  release a claim;  claims  list active claims
  ack      acknowledge a request;  pending  requests addressed to me not yet acked
  export   write the whole board as Markdown (human-readable record)
"""
import argparse, json, os, re, shlex, sqlite3, sys, time, textwrap
from datetime import datetime, timedelta, timezone

# Where am I? The chat lives in a folder inside a project (e.g. <project>/agent-chat). The project folder is
# that folder's parent unless agent-chat.json next to this file says otherwise ({"root": "..", "project": "name"}),
# or COORD_ROOT / COORD_PROJECT are set. The project name picks the board database, so each project has its own.
HERE = os.path.dirname(os.path.abspath(__file__))
try:
    with open(os.path.join(HERE, "agent-chat.json"), encoding="utf-8") as _f:
        _CFG = json.load(_f)
except (OSError, ValueError):
    _CFG = {}
ROOT = os.path.realpath(os.environ.get("COORD_ROOT") or os.path.join(HERE, _CFG.get("root", "..")))
PROJECT = os.environ.get("COORD_PROJECT") or _CFG.get("project") or re.sub(r"[^a-z0-9]+", "-", os.path.basename(ROOT).lower()).strip("-") or "project"
DATA_DIR = os.environ.get("COORD_DATA_DIR") or (os.path.expanduser("~/Library/Application Support/agent-coord") if sys.platform == "darwin" else
    os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "agent-coord"))
DEFAULT_DB = os.path.join(DATA_DIR, PROJECT + ".sqlite")
try:   # [aict patch] on Windows relpath fails when coord.py and the project are on different drives
    COORD_CMD = "python3 " + shlex.quote(os.path.relpath(os.path.join(HERE, "coord.py"), ROOT))   # how to run me from the project folder
except ValueError:
    COORD_CMD = "python3 " + shlex.quote(os.path.join(HERE, "coord.py"))
KINDS = ["info", "request", "claim-note", "result", "review", "answer"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, sender TEXT NOT NULL,
  recipients TEXT NOT NULL, kind TEXT NOT NULL, subject TEXT NOT NULL,
  body TEXT NOT NULL, reply_to INTEGER, refs TEXT NOT NULL DEFAULT '[]', summary TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS reads(agent TEXT NOT NULL, msg INTEGER NOT NULL, ts TEXT, PRIMARY KEY(agent,msg));
CREATE TABLE IF NOT EXISTS acks(agent TEXT NOT NULL, msg INTEGER NOT NULL, ts TEXT NOT NULL, note TEXT, PRIMARY KEY(agent,msg));
CREATE TABLE IF NOT EXISTS claims(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, agent TEXT NOT NULL,
  item TEXT NOT NULL, files TEXT NOT NULL DEFAULT '[]', note TEXT NOT NULL DEFAULT '',
  released TEXT);
CREATE TABLE IF NOT EXISTS asks(
  msg INTEGER PRIMARY KEY, asker TEXT NOT NULL, status TEXT NOT NULL, owner TEXT,
  hops INTEGER NOT NULL DEFAULT 0, passed TEXT NOT NULL DEFAULT '[]',
  created TEXT NOT NULL, updated TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS messages_reply_to ON messages(reply_to);
CREATE INDEX IF NOT EXISTS messages_ts ON messages(ts);
CREATE INDEX IF NOT EXISTS reads_msg ON reads(msg);
CREATE INDEX IF NOT EXISTS acks_msg ON acks(msg);
CREATE TABLE IF NOT EXISTS invites(
  id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT NOT NULL, code_hash TEXT NOT NULL, agent TEXT,
  created TEXT NOT NULL, used TEXT, used_by TEXT, revoked TEXT);
CREATE TABLE IF NOT EXISTS rooms(name TEXT PRIMARY KEY, code_hash TEXT NOT NULL, created TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS members(room TEXT NOT NULL, agent TEXT NOT NULL, joined TEXT NOT NULL, PRIMARY KEY(room,agent));
CREATE TABLE IF NOT EXISTS presence(agent TEXT PRIMARY KEY, last_post TEXT, last_inbox TEXT, last_wait TEXT,
  waiting INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS req_states(msg INTEGER NOT NULL, agent TEXT NOT NULL, state TEXT NOT NULL, ts TEXT NOT NULL,
  by TEXT, note TEXT NOT NULL DEFAULT '', PRIMARY KEY(msg,agent));
CREATE TABLE IF NOT EXISTS msg_meta(msg INTEGER PRIMARY KEY, accuracy TEXT, status TEXT, commit_hash TEXT,
  files TEXT NOT NULL DEFAULT '[]', tags TEXT NOT NULL DEFAULT '[]', supersedes INTEGER, corrects INTEGER);
CREATE INDEX IF NOT EXISTS msg_meta_supersedes ON msg_meta(supersedes);
CREATE INDEX IF NOT EXISTS msg_meta_corrects ON msg_meta(corrects);
CREATE TABLE IF NOT EXISTS retractions(msg INTEGER PRIMARY KEY, agent TEXT NOT NULL, ts TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS goals(id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT, parent INTEGER, text TEXT NOT NULL,
  owner TEXT, progress INTEGER, status TEXT NOT NULL DEFAULT 'active', created TEXT NOT NULL, created_by TEXT,
  updated TEXT NOT NULL, updated_by TEXT, note TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS goals_parent ON goals(parent);
CREATE TABLE IF NOT EXISTS goal_history(id INTEGER PRIMARY KEY AUTOINCREMENT, goal INTEGER NOT NULL, ts TEXT NOT NULL,
  agent TEXT NOT NULL, event TEXT NOT NULL, progress INTEGER, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS goal_links(goal INTEGER NOT NULL, msg INTEGER NOT NULL, ts TEXT NOT NULL, agent TEXT, PRIMARY KEY(goal,msg));
CREATE TABLE IF NOT EXISTS task_progress(msg INTEGER NOT NULL, agent TEXT NOT NULL, progress INTEGER NOT NULL, note TEXT NOT NULL DEFAULT '',
  ts TEXT NOT NULL, PRIMARY KEY(msg,agent));
CREATE TABLE IF NOT EXISTS task_progress_history(id INTEGER PRIMARY KEY AUTOINCREMENT, msg INTEGER NOT NULL, agent TEXT NOT NULL,
  progress INTEGER NOT NULL, note TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reminders(agent TEXT PRIMARY KEY, last_full TEXT);
CREATE TABLE IF NOT EXISTS blockers(agent TEXT PRIMARY KEY, text TEXT NOT NULL, ts TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mutes(agent TEXT NOT NULL, what TEXT NOT NULL, value TEXT NOT NULL, ts TEXT NOT NULL,
  PRIMARY KEY(agent,what,value));
"""
# Later additions are only ever new tables or new columns (old and new versions of this file share one board).


def touch(con, agent, field, waiting=None):
    """Presence: record when an agent last posted / read its inbox / was waiting. Never fails the command."""
    if field not in ("last_post", "last_inbox", "last_wait"):
        return
    try:
        t = now()
        if waiting is None:
            con.execute(f"INSERT INTO presence(agent,{field}) VALUES(?,?) ON CONFLICT(agent) DO UPDATE SET {field}=excluded.{field}",
                        (agent, t))
        else:
            con.execute(f"INSERT INTO presence(agent,{field},waiting) VALUES(?,?,?) ON CONFLICT(agent) DO UPDATE SET "
                        f"{field}=excluded.{field}, waiting=excluded.waiting", (agent, t, 1 if waiting else 0))
    except sqlite3.Error:
        pass


def require_human_terminal(what):
    """Room administration is for the user only: refuse unless run interactively.

    Agents run commands without a terminal attached, so they cannot pass this.
    """
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit(f"coord: '{what}' must be run by the user in an interactive terminal.")


def _now_dt():
    """Local time now, or COORD_NOW ('YYYY-MM-DD HH:MM:SS') for tests."""
    t = os.environ.get("COORD_NOW")
    if t:
        try:
            return datetime.strptime(t.strip()[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return datetime.now()


def now():
    if os.environ.get("COORD_NOW"):
        return _now_dt().strftime("%Y-%m-%d %H:%M:%S")
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Authorization policy, configured manually by the user.
#
# Fail closed: without a policy file no agent can write anything (post, claim,
# release, ack). Reading is always allowed. The tool never writes the policy;
# there is deliberately no command for it. Format (JSON):
#   {"agents": {"Alice": {"may_address": ["Bob", "Carol"]},
#               "Bob":   {"may_address": ["all"]},
#               "Carol": {"may_address": ["Alice", "Bob"]}}}
# "all" in may_address permits broadcast; otherwise each recipient must be
# listed. Claims, releases and acks count as broadcast-free bookkeeping and
# need only that the agent itself is listed.
# ---------------------------------------------------------------------------
DEFAULT_POLICY = os.path.join(os.path.dirname(DEFAULT_DB), PROJECT + ".policy.json")


def policy_path():
    return os.environ.get("COORD_POLICY", DEFAULT_POLICY)


def load_policy():
    path = policy_path()
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def room_members(agent):
    """All agents sharing at least one room with `agent` (including itself), or None if in no room."""
    con = connect()
    rooms = [r["room"] for r in con.execute("SELECT room FROM members WHERE agent=?", (agent,))]
    if not rooms:
        return None
    q = ",".join("?" * len(rooms))
    return {r["agent"] for r in con.execute(f"SELECT agent FROM members WHERE room IN ({q})", rooms)}


def authorize(agent, recipients=None):
    # Route 1: membership of a room joined with a user-issued code.
    mates = room_members(agent)
    if mates is not None:
        for r in recipients or []:
            if r != "all" and r not in mates:
                sys.exit(f"coord: refused. '{r}' is not in a room with '{agent}'.")
        return True
    # Route 2: the manually written policy file.
    pol = load_policy()
    if pol is None:
        sys.exit(f"coord: refused. No policy file at {policy_path()}.\n"
                 "The user must create it manually, or give you a room invite (see README.md next to coord.py).")
    agents = pol.get("agents", {})
    if agent not in agents:
        sys.exit(f"coord: refused. Agent '{agent}' is not authorized in {policy_path()}.")
    if recipients is not None:
        allowed = set(agents[agent].get("may_address", []))
        for r in recipients:
            if r == "all" and "all" not in allowed:
                sys.exit(f"coord: refused. '{agent}' may not broadcast to all (allowed: {sorted(allowed)}).")
            if r != "all" and r not in allowed and "all" not in allowed:
                sys.exit(f"coord: refused. '{agent}' may not address '{r}' (allowed: {sorted(allowed)}).")
    return True


def connect():
    path = os.environ.get("COORD_DB", DEFAULT_DB)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=30, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(SCHEMA)
    if "ts" not in {r["name"] for r in con.execute("PRAGMA table_info(reads)")}:
        try:   # older boards: reads get a time so the web view can say when an agent saw a message
            con.execute("ALTER TABLE reads ADD COLUMN ts TEXT")
        except sqlite3.OperationalError:
            pass
    if "room" not in {r["name"] for r in con.execute("PRAGMA table_info(messages)")}:
        try:   # messages belong to a room; existing ones are assigned once from their senders' memberships
            con.execute("ALTER TABLE messages ADD COLUMN room TEXT")
            con.execute("CREATE INDEX IF NOT EXISTS messages_room ON messages(room, id)")
            backfill_rooms(con)
        except sqlite3.OperationalError:
            pass
    if "summary" not in {r["name"] for r in con.execute("PRAGMA table_info(messages)")}:
        try:   # older boards: add the column; old messages keep an empty summary
            con.execute("ALTER TABLE messages ADD COLUMN summary TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            pass
    return con


# ---------------------------------------------------------------------------
# Rooms. Every message belongs to one room (or none, on boards without rooms).
# "all" means everyone in that room.
# ---------------------------------------------------------------------------
def rooms_of(con, agent):
    return [r["room"] for r in con.execute("SELECT room FROM members WHERE agent=? ORDER BY joined", (agent,))]


def room_mates(con, room):
    return {r["agent"] for r in con.execute("SELECT agent FROM members WHERE room=?", (room,))}


def own_room(con, agent):
    """The agent's room if it has exactly one (for automatic notes such as claims)."""
    mine = rooms_of(con, agent)
    return mine[0] if len(mine) == 1 else None


def pick_room(con, agent, explicit, rec, reply_to):
    """The room a new message goes to: --room, else the agent's only room, else what the reply or recipients imply."""
    mine = rooms_of(con, agent)
    if explicit:
        if mine and explicit not in mine:
            sys.exit(f"coord: refused. You are not in room '{explicit}' (your rooms: {', '.join(mine)}).")
        return explicit
    if not mine:
        return None
    if len(mine) == 1:
        return mine[0]
    if reply_to:
        r = con.execute("SELECT room FROM messages WHERE id=?", (reply_to,)).fetchone()
        if r and r["room"] in mine:
            return r["room"]
    named = [x for x in rec if x != "all"]
    if named:
        fits = [rm for rm in mine if set(named) <= room_mates(con, rm)]
        if len(fits) == 1:
            return fits[0]
    sys.exit(f"coord: you are in several rooms ({', '.join(mine)}): add --room NAME to say which one this message is for.")


def backfill_rooms(con):
    """Assign a room to older messages: the sender's room at the time (none before they joined one);
    for agents in several rooms, the one the recipients or the replied-to message imply. Ambiguous ones stay without a room."""
    joins = {}
    for m in con.execute("SELECT room, agent, joined FROM members ORDER BY joined"):
        joins.setdefault(m["agent"], []).append((m["room"], m["joined"]))
    mates = {}
    for m in con.execute("SELECT room, agent FROM members"):
        mates.setdefault(m["room"], set()).add(m["agent"])
    known_rooms = {r["name"] for r in con.execute("SELECT name FROM rooms")}
    got = {}
    for r in con.execute("SELECT id, ts, sender, recipients, reply_to, subject FROM messages WHERE room IS NULL ORDER BY id").fetchall():
        m = re.search(r"\broom (\S+)", r["subject"] or "")
        if r["sender"] == "Admin" or re.search(r" joined room ", r["subject"] or ""):
            if m and m.group(1) in known_rooms:
                got[r["id"]] = m.group(1)
            continue
        js = joins.get(r["sender"]) or []
        if not js:
            continue
        cand = [rm for rm, j in js if j <= r["ts"]]       # before the sender joined any room: no room
        if len(cand) > 1:
            try:
                named = [x for x in json.loads(r["recipients"]) if x != "all"]
            except ValueError:
                named = []
            fit = [rm for rm in cand if named and set(named) <= mates.get(rm, set())]
            if len(fit) == 1:
                cand = fit
            elif r["reply_to"] in got and got[r["reply_to"]] in cand:
                cand = [got[r["reply_to"]]]
            else:                                         # still ambiguous: the room the sender joined most recently
                cand = [max(((rm, j) for rm, j in js if j <= r["ts"]), key=lambda x: x[1])[0]]
        if len(cand) == 1:
            got[r["id"]] = cand[0]
    con.executemany("UPDATE messages SET room=? WHERE id=?", [(v, k) for k, v in got.items()])
    return len(got)


def me(args):
    name = getattr(args, "me", None) or os.environ.get("COORD_AGENT")
    if not name:
        sys.exit("coord: give --me NAME or set COORD_AGENT")
    return name


def addressed(row, agent, con=None):
    rec = json.loads(row["recipients"])
    if agent in rec:
        return True
    if "all" not in rec:
        return False
    room = row["room"] if "room" in row.keys() else None
    if not room or con is None:
        return True
    return agent in room_mates(con, room)              # "all" means everyone in the message's room


_FCON = []


def _fcon():
    """One connection reused by fmt (formatting many messages must not reopen the board each time)."""
    if not _FCON:
        _FCON.append(connect())
    return _FCON[0]


STATUSES = ["derived", "verified", "fit", "negative", "observation"]
REQ_STATES = ["open", "acknowledged", "in_progress", "answered", "superseded", "declined", "outdated"]
REQ_DONE = ("answered", "superseded", "declined", "outdated")
HASH_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def get_meta(con, mid):
    try:
        m = con.execute("SELECT * FROM msg_meta WHERE msg=?", (mid,)).fetchone()
    except sqlite3.Error:
        return None
    return m


def meta_line(m):
    if not m:
        return ""
    parts = []
    if m["status"]:
        parts.append(f"status={m['status']}")
    if m["accuracy"]:
        parts.append(f"accuracy={m['accuracy']}")
    if m["commit_hash"]:
        parts.append(f"commit={m['commit_hash']}")
    files = json.loads(m["files"] or "[]")
    if files:
        parts.append("files=" + ", ".join(files))
    tags = json.loads(m["tags"] or "[]")
    if tags:
        parts.append("tags=" + ", ".join(tags))
    if m["supersedes"]:
        parts.append(f"supersedes #{m['supersedes']}")
    if m["corrects"]:
        parts.append(f"corrects #{m['corrects']}")
    return "; ".join(parts)


def superseded_by(con, mid):
    """The newest message that supersedes `mid`, or None."""
    try:
        return con.execute("SELECT m.id, m.sender, m.ts, m.subject FROM msg_meta x JOIN messages m ON m.id=x.msg "
                           "WHERE x.supersedes=? ORDER BY m.id DESC LIMIT 1", (mid,)).fetchone()
    except sqlite3.Error:
        return None


def retraction(con, mid):
    try:
        return con.execute("SELECT * FROM retractions WHERE msg=?", (mid,)).fetchone()
    except sqlite3.Error:
        return None


def corrections(con, mid):
    try:
        return con.execute("SELECT m.id, m.sender, m.ts, m.subject FROM msg_meta x JOIN messages m ON m.id=x.msg "
                           "WHERE x.corrects=? ORDER BY m.id", (mid,)).fetchall()
    except sqlite3.Error:
        return []


def banners(con, mid):
    out = []
    rt = retraction(con, mid)
    if rt:
        out.append(f"RETRACTED by {rt['agent']} ({rt['ts']})" + (f": {rt['reason']}" if rt["reason"] else ""))
    sb = superseded_by(con, mid)
    if sb:
        out.append(f"SUPERSEDED by #{sb['id']} ({sb['sender']}, {sb['ts']}): {sb['subject']}")
    for c in corrections(con, mid):
        out.append(f"CORRECTED by #{c['id']} ({c['sender']}, {c['ts']}): {c['subject']}")
    return out


def _q(con, sql, ids):
    """Run sql (with one IN ({q}) placeholder) over ids in chunks; missing tables give nothing."""
    out = []
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        try:
            out += con.execute(sql.format(q=",".join("?" * len(part))), part).fetchall()
        except sqlite3.Error:
            return out
    return out


def bulk_request_states(con, rows):
    """{msg id: {agent: state}} for the request messages among rows: each named recipient, plus anyone who set a
    state on a request to all. An explicit state (set by `state`, `ack`, a reply, `reopen`) wins, unless a later
    reply of kind result/answer from that agent (e.g. posted by an older coord.py) or a later ack says more."""
    reqs = [r for r in rows if r["kind"] == "request"]
    ids = [r["id"] for r in reqs]
    if not ids:
        return {}
    explicit, answered, acked = {}, {}, {}
    for r in _q(con, "SELECT msg, agent, state, ts FROM req_states WHERE msg IN ({q})", ids):
        explicit.setdefault(r[0], {})[r[1]] = (r[2], r[3])
    for r in _q(con, "SELECT reply_to, sender, max(ts) FROM messages WHERE reply_to IN ({q}) AND kind IN ('result','answer') "
                     "GROUP BY reply_to, sender", ids):
        answered.setdefault(r[0], {})[r[1]] = r[2]
    for r in _q(con, "SELECT msg, agent, ts FROM acks WHERE msg IN ({q})", ids):
        acked.setdefault(r[0], {})[r[1]] = r[2]
    dead = {r[0] for r in _q(con, "SELECT msg FROM retractions WHERE msg IN ({q})", ids)}
    dead |= {r[0] for r in _q(con, "SELECT supersedes FROM msg_meta WHERE supersedes IN ({q})", ids)}
    out = {}
    for row in reqs:
        mid = row["id"]
        ex, an, ak = explicit.get(mid, {}), answered.get(mid, {}), acked.get(mid, {})
        named = [r for r in json.loads(row["recipients"]) if r != "all" and r != row["sender"]]
        st_all = {}
        for a in named + [x for x in ex if x not in named]:
            if mid in dead:
                st_all[a] = "superseded"
                continue
            e = ex.get(a)
            st = e[0] if e else ("answered" if a in an else "acknowledged" if a in ak else "open")
            if e and st not in REQ_DONE:
                if a in an and an[a] > e[1]:
                    st = "answered"
                elif st == "open" and a in ak and ak[a] > e[1]:
                    st = "acknowledged"
            st_all[a] = st
        out[mid] = st_all
    return out


def request_states(con, row):
    """{agent: state} for one request message (see bulk_request_states)."""
    return bulk_request_states(con, [row]).get(row["id"], {})


REQ_LIVE = ("open", "acknowledged", "in_progress")


def open_tasks(con, owner=None, since=None, room=None, states=REQ_LIVE):
    """Open requests by owner: [{owner, msg, requester, state, ts, subject, room, via}], oldest first.
    Named recipients with a live state, plus questions to everyone (owner = taker, or '(unclaimed)')."""
    sql, par = "SELECT * FROM messages WHERE kind='request'", []
    if since:
        sql += " AND ts>=?"; par.append(since)
    if room:
        sql += " AND room=?"; par.append(room)
    rows = con.execute(sql + " ORDER BY id", par).fetchall()
    states_by = bulk_request_states(con, rows)
    asks = {}
    try:
        for a in con.execute("SELECT * FROM asks WHERE status IN ('open','assigned','taken')"):
            asks[a["msg"]] = a
    except sqlite3.Error:
        pass
    out = []
    for r in rows:
        for a, st in states_by.get(r["id"], {}).items():
            if st in states and (owner is None or a == owner):
                out.append({"owner": a, "msg": r["id"], "requester": r["sender"], "state": st, "ts": r["ts"],
                            "subject": r["subject"], "room": r["room"], "via": "request"})
        a = asks.get(r["id"])
        if a and not states_by.get(r["id"]):
            who = a["owner"] or "(unclaimed)"
            st = {"open": "open", "assigned": "open", "taken": "in_progress"}[a["status"]]
            if st in states and (owner is None or who == owner):
                out.append({"owner": who, "msg": r["id"], "requester": r["sender"], "state": st, "ts": r["ts"],
                            "subject": r["subject"], "room": r["room"], "via": "ask " + a["status"]})
    ids = sorted({t["msg"] for t in out})
    tp = task_progress_of(con, ids)
    st_ts = {(r[0], r[1]): r[2] for r in _q(con, "SELECT msg, agent, ts FROM req_states WHERE msg IN ({q})", ids)}
    for t in out:
        p = tp.get(t["msg"], {}).get(t["owner"])
        t["progress"] = p["progress"] if p else None
        t["progress_note"] = p["note"] if p else ""
        t["progress_ts"] = p["ts"] if p else None
        t["updated"] = max([x for x in (t["ts"], st_ts.get((t["msg"], t["owner"])), p and p["ts"]) if x])
    return out


def blocker_of(con, agent):
    try:
        return con.execute("SELECT * FROM blockers WHERE agent=?", (agent,)).fetchone()
    except sqlite3.Error:
        return None


def all_blockers(con, agents=None):
    try:
        rows = con.execute("SELECT * FROM blockers ORDER BY ts").fetchall()
    except sqlite3.Error:
        return []
    return [r for r in rows if agents is None or r["agent"] in agents]


def set_req_state(con, mid, agent, state, by, note=""):
    con.execute("INSERT INTO req_states(msg,agent,state,ts,by,note) VALUES(?,?,?,?,?,?) ON CONFLICT(msg,agent) DO UPDATE SET "
                "state=excluded.state, ts=excluded.ts, by=excluded.by, note=excluded.note", (mid, agent, state, now(), by, note or ""))


def state_line(con, row):
    st = request_states(con, row)
    return ("request state: " + "; ".join(f"{a} {s}" for a, s in st.items())) if st else ""


def fmt(row, full=True):
    rec = ",".join(json.loads(row["recipients"]))
    head = f"#{row['id']} [{row['kind']}] {row['sender']} -> {rec}  {row['ts']}"
    if row["reply_to"]:
        head += f"  (re #{row['reply_to']})"
    out = head + "\n  " + row["subject"]
    if row["summary"]:
        out += "\n  summary: " + row["summary"]
    try:
        kw = keywords_of(_fcon(), [row["id"]]).get(row["id"])
        if kw:
            out += "\n  keywords: " + ", ".join(kw)
    except Exception:
        pass
    refs = json.loads(row["refs"])
    if refs:
        out += "\n  refs: " + ", ".join(refs)
    try:
        con = _fcon()
        ml = meta_line(get_meta(con, row["id"]))
        if ml:
            out += "\n  fields: " + ml
        al = ask_line(con, row["id"])
    except Exception:
        con, al = None, ""
    if al:
        out += "\n  >> " + al
    if con is not None:
        try:
            sl = state_line(con, row)
            for b in banners(con, row["id"]):
                out += "\n  >> " + b
            if sl:
                out += "\n  >> " + sl
            for p in task_progress_of(con, [row["id"]]).get(row["id"], {}).values():
                out += "\n  >> progress: " + progress_text(p["agent"], p["progress"], p["ts"], p["note"])
        except Exception:
            pass
    if full:
        out += "\n" + textwrap.indent(row["body"].rstrip(), "    ")
    return out


def body_from(args):
    if args.body is not None:
        return args.body
    if args.body_file:
        with open(args.body_file, encoding="utf-8") as f:
            return f.read()
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


SUMMARY_MAX = 300

# ---------------------------------------------------------------------------
# Questions to everyone ("asks"): a request addressed to `all` must be answered.
#   open      nobody has it yet: any agent may `take` it or `propose` someone
#   assigned  proposed to one agent, who must take it, answer it or pass it on
#   taken     one agent owns it and owes an answer
#   answered  the owner (or the first answerer of an open ask) posted a reply
#   escalated the owner gave up (`release`): it goes to the user
#   closed    the asker withdrew it
# Ping-pong is impossible by construction: at most MAX_HOPS handovers per ask,
# nobody who already passed it (or the asker) may be proposed, and when the
# budget is spent the holder can only answer or `release` it to the user.
# ---------------------------------------------------------------------------
MAX_HOPS = 2
LIVE = ("open", "assigned", "taken")


def get_ask(con, mid):
    return con.execute("SELECT * FROM asks WHERE msg=?", (mid,)).fetchone()


def eligible_agents(con, asker, msg=None):
    """Agents that can be asked: the question's room, else room mates of the asker, else the policy list."""
    room = msg and (con.execute("SELECT room FROM messages WHERE id=?", (msg,)).fetchone() or [None])[0]
    if room:
        return sorted(room_mates(con, room) - {asker})
    mates = room_members(asker)
    if mates is None:
        pol = load_policy() or {}
        mates = set(pol.get("agents", {}))
    return sorted(mates - {asker})


def ask_line(con, mid, viewer=None):
    a = get_ask(con, mid)
    if not a:
        return ""
    left = MAX_HOPS - a["hops"]
    st = a["status"]
    if st == "open":
        t = (f"ANSWER NEEDED, unclaimed: run `coord take {mid}` to answer it yourself, or "
             f"`coord propose {mid} --agent NAME` to hand it to a better-placed agent ({left} handover(s) left)")
    elif st == "assigned":
        t = f"proposed to {a['owner']} (handover {a['hops']}/{MAX_HOPS}); {a['owner']} must take it, answer it or pass it on"
    elif st == "taken":
        t = f"taken by {a['owner']}, who owes the answer; no action needed from anyone else"
    elif st == "answered":
        t = f"answered by {a['owner']}"
    elif st == "escalated":
        t = f"ESCALATED to the user: {a['note'] or 'nobody could answer'}"
    else:
        t = "closed by the asker"
    return f"ask #{mid} [{st}]: {t}"


def _set_ask(con, mid, **kw):
    kw["updated"] = now()
    con.execute("UPDATE asks SET " + ",".join(f"{k}=?" for k in kw) + " WHERE msg=?", (*kw.values(), mid))


def _ask_note(con, sender, to, kind, subject, summary, reply_to, body=""):
    con.execute("INSERT INTO messages(ts,sender,recipients,kind,subject,body,reply_to,refs,summary,room) "
                "VALUES(?,?,?,?,?,?,?,?,?,(SELECT room FROM messages WHERE id=?))",   # same room as the question
                (now(), sender, json.dumps(to), kind, subject, body, reply_to, "[]", summary, reply_to))


def _load_live_ask(con, mid, agent):
    a = get_ask(con, mid)
    if not a:
        sys.exit(f"coord: #{mid} is not a question to everyone (no ask is attached to it).")
    if a["status"] not in LIVE:
        sys.exit(f"coord: ask #{mid} is already {a['status']}; nothing to do.")
    return a


def cmd_take(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    con.execute("BEGIN IMMEDIATE")          # first taker wins; concurrent takers are serialized
    try:
        a = _load_live_ask(con, args.id, agent)
        if agent == a["asker"]:
            sys.exit("coord: you asked this question; use `coord close` to withdraw it.")
        if a["status"] == "open" and agent not in eligible_agents(con, a["asker"], a["msg"]):
            sys.exit("coord: you are not in a room with the asker.")
        if a["status"] in ("assigned", "taken") and a["owner"] != agent:
            sys.exit(f"coord: ask #{args.id} belongs to {a['owner']}; you cannot take it.")
        if a["status"] == "taken":
            print(f"you already own ask #{args.id}; post the answer with --reply-to {args.id}")
            con.execute("COMMIT"); return
        _set_ask(con, args.id, status="taken", owner=agent)
        _ask_note(con, agent, [a["asker"]], "claim-note", f"{agent} will answer #{args.id}",
                  f"{agent} has taken your question and will reply.", args.id)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK"); raise
    print(f"you own ask #{args.id}: post your answer with  coord post --reply-to {args.id} --kind answer --to {a['asker']} --subject ... --summary ...")


def cmd_propose(args):
    agent = me(args)
    target = args.agent.strip()
    authorize(agent, [target])
    con = connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        a = _load_live_ask(con, args.id, agent)
        passed = json.loads(a["passed"])
        if a["status"] in ("assigned", "taken") and a["owner"] != agent:
            sys.exit(f"coord: ask #{args.id} belongs to {a['owner']}; only the owner may hand it over.")
        if a["status"] == "open" and agent == a["asker"]:
            sys.exit("coord: you asked this question; you cannot hand it over.")
        if a["hops"] >= MAX_HOPS:
            sys.exit(f"coord: refused. Ask #{args.id} has already been handed over {a['hops']} times (the limit). "
                     f"Answer it yourself, or run `coord escalate {args.id} --reason ...` to send it to the user.")
        if target == agent:
            sys.exit("coord: you cannot propose yourself; use `coord take`.")
        if target == a["asker"]:
            sys.exit("coord: the asker cannot be asked to answer their own question.")
        if target in passed:
            sys.exit(f"coord: refused. {target} already handed this question on; handing it back would be ping-pong. "
                     "Choose someone else, or answer it yourself.")
        if target not in eligible_agents(con, a["asker"], a["msg"]):
            sys.exit(f"coord: {target} is not an agent in the asker's room. Eligible: {', '.join(eligible_agents(con, a['asker'], a['msg']))}.")
        _set_ask(con, args.id, status="assigned", owner=target, hops=a["hops"] + 1, passed=json.dumps(passed + [agent]))
        left = MAX_HOPS - a["hops"] - 1
        _ask_note(con, agent, [target], "request", f"Please answer #{args.id} (proposed by {agent})",
                  f"{agent} thinks you are best placed to answer question {args.id} from {a['asker']}."
                  + (" This is the last handover: you must answer it yourself." if left == 0 else ""),
                  args.id, body=(args.reason or "") + f"\n\nRun `coord take {args.id}` to accept it, then post your answer with --reply-to {args.id}."
                  + ("" if left == 0 else f" You may hand it on once more ({left} handover left) with `coord propose`.")
                  + f" If you cannot answer it at all: `coord escalate {args.id} --reason ...` sends it to the user.")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK"); raise
    print(f"ask #{args.id} proposed to {target} (handover {a['hops'] + 1}/{MAX_HOPS})")


def cmd_escalate(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        a = _load_live_ask(con, args.id, agent)
        if a["owner"] != agent:
            sys.exit(f"coord: only the owner ({a['owner'] or 'nobody yet'}) can escalate ask #{args.id}.")
        _set_ask(con, args.id, status="escalated", note=f"{agent}: {args.reason}")
        _ask_note(con, agent, ["all"], "info", f"Question #{args.id} needs the user",
                  f"{agent} could not answer question {args.id} and sent it to the user: {args.reason}", args.id)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK"); raise
    print(f"ask #{args.id} escalated to the user")


def cmd_close(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    con.execute("BEGIN IMMEDIATE")
    try:
        a = _load_live_ask(con, args.id, agent)
        if a["asker"] != agent:
            sys.exit("coord: only the asker can close an ask.")
        _set_ask(con, args.id, status="closed")
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK"); raise
    print(f"ask #{args.id} closed")


def cmd_asks(args):
    con = connect()
    rows = con.execute("SELECT * FROM asks ORDER BY msg").fetchall()
    if not args.all:
        rows = [r for r in rows if r["status"] in LIVE + ("escalated",)]
    if not rows:
        print("no open questions")
    for r in rows:
        m = con.execute("SELECT subject FROM messages WHERE id=?", (r["msg"],)).fetchone()
        print(f"#{r['msg']} from {r['asker']} ({r['created']}): {m['subject'] if m else ''}\n  {ask_line(con, r['msg'])}")
        full = con.execute("SELECT * FROM messages WHERE id=?", (r["msg"],)).fetchone()
        sl = state_line(con, full) if full else ""
        if sl:
            print("  " + sl)


def owed_asks(con, agent):
    """Asks the agent must still act on: assigned/taken to it, plus unclaimed ones it could take."""
    mine = con.execute("SELECT * FROM asks WHERE owner=? AND status IN ('assigned','taken')", (agent,)).fetchall()
    openq = [r for r in con.execute("SELECT * FROM asks WHERE status='open' AND asker<>?", (agent,))
             if agent in eligible_agents(con, r["asker"], r["msg"])]
    return mine, openq


def fit_summary(summary, limit=SUMMARY_MAX):
    """Cut a too-long summary at a word boundary (with an ellipsis, within the limit); return (summary, excess)."""
    if len(summary) <= limit:
        return summary, ""
    head = summary[:limit - 1]
    if summary[limit - 1] != " " and " " in head:
        head = head[:head.rfind(" ")]
    head = head.rstrip()
    return head + "\u2026", summary[len(head):].strip()


def cmd_post(args):
    summary = " ".join((args.summary or "").split())
    if args.ask and "all" not in [r.strip() for r in args.to.split(",")]:
        sys.exit("coord: --ask only makes sense with --to all.")
    if not summary:
        sys.exit("coord: refused. Add --summary \"one or two plain sentences\" (at most %d characters): the "
                 "gist of this message in words that can be read aloud, with no formulas, paths or file names. "
                 "The subject is the headline; the body can stay as long as it needs." % SUMMARY_MAX)
    excess = ""
    if len(summary) > SUMMARY_MAX:
        if not args.summary_fit:
            tail = summary[SUMMARY_MAX:]
            sys.exit("coord: refused. --summary is %d characters; shorten it to at most %d.\n"
                     "  It is %d character(s) over; the part past the limit is: %r\n"
                     "  (or add --summary-fit: the summary is cut at a word boundary and the rest moves to the top of the body)"
                     % (len(summary), SUMMARY_MAX, len(summary) - SUMMARY_MAX, tail))
        summary, excess = fit_summary(summary)
    rec = [r.strip() for r in args.to.split(",") if r.strip()] or ["all"]
    authorize(me(args), rec)
    con = connect()
    room = pick_room(con, me(args), args.room, rec, args.reply_to)
    if room:
        outside = [r for r in rec if r != "all" and r not in room_mates(con, room)]
        if outside:
            sys.exit(f"coord: refused. {', '.join(outside)} not in room '{room}'.")
    body = body_from(args)
    note_refs = []
    for x in getattr(args, "note", None) or []:
        for y in str(x).split(","):
            m = re.fullmatch(r"\s*(?:N|note:)?(\d+)\s*", y, re.I)
            if not m:
                sys.exit(f"coord: --note takes log entry ids such as N12 or 12, not {y!r}")
            note_refs.append(int(m.group(1)))
    if note_refs:
        try:
            missing = [n for n in note_refs if not con.execute("SELECT 1 FROM notes WHERE id=?", (n,)).fetchone()]
        except sqlite3.Error:
            missing = []
        if missing:
            print("note: no log entr" + ("y " if len(missing) == 1 else "ies ") + ", ".join(f"N{n}" for n in missing)
                  + " on this board (referenced anyway)", file=sys.stderr)
        body = body.rstrip("\n") + ("\n\n" if body.strip() else "") + "Log entr" + ("y" if len(note_refs) == 1 else "ies") + ": " \
            + ", ".join(f"[[N{n}]]" for n in note_refs) + "\n"
    try:                                                 # light, never blocking: $ that do not pair, formulas outside $...$
        import notes as _notes
        for _what, _t in (("subject", args.subject), ("summary", summary), ("body", body)):
            for _w in (_notes.dollar_warning(_t, _what), _notes.lint_warning(_t, _what)):
                if _w:
                    print(_w, file=sys.stderr)
    except Exception:
        pass
    if excess:
        body = "(summary, continued) \u2026" + excess + ("\n\n" + body if body.strip() else "\n")
    if args.reply_to and not con.execute("SELECT 1 FROM messages WHERE id=?", (args.reply_to,)).fetchone():
        print(f"note: --reply-to #{args.reply_to} does not exist on this board", file=sys.stderr)
    if args.commit and not HASH_RE.match(args.commit):
        sys.exit("coord: refused. --commit must be a git hash (7 to 40 hex digits).")
    if args.supersedes:
        old = con.execute("SELECT sender FROM messages WHERE id=?", (args.supersedes,)).fetchone()
        if not old:
            sys.exit(f"coord: refused. --supersedes #{args.supersedes}: no such message.")
        if old["sender"] != me(args):
            sys.exit(f"coord: refused. #{args.supersedes} was posted by {old['sender']}; you can only supersede your own messages "
                     f"(use --corrects {args.supersedes} to flag a correction to someone else's).")
    if args.corrects and not con.execute("SELECT 1 FROM messages WHERE id=?", (args.corrects,)).fetchone():
        sys.exit(f"coord: refused. --corrects #{args.corrects}: no such message.")
    files = [f.strip() for x in (args.files or []) for f in x.split(",") if f.strip()]
    tags = [t.strip() for t in (getattr(args, "tag", None) or []) if t.strip()]
    has_meta = any([args.accuracy, args.status, args.commit, files, tags, args.supersedes, args.corrects])
    goal = load_goal(con, args.goal) if getattr(args, "goal", None) else None
    keywords = norm_keywords(getattr(args, "keywords", None))
    section = None
    if getattr(args, "section", None):
        _need_sections(con)
        section = _load_section(con, _section_id(args.section))
        if section["room"] != room:
            sys.exit(f"coord: refused. section S{section['id']} belongs to room {section['room']!r}, this message to {room!r}.")
    if args.dry_run:
        print("DRY RUN: nothing was posted. This message would be:")
        print(f"  from {me(args)} to {', '.join(rec)}" + (f" in room {room}" if room else "") + f", kind {args.kind}"
              + (f", reply to #{args.reply_to}" if args.reply_to else ""))
        print(f"  subject: {args.subject}")
        print(f"  summary ({len(summary)}/{SUMMARY_MAX} chars): {summary}")
        for r in args.ref or []:
            print(f"  ref: {r}")
        if keywords:
            print("  keywords: " + ", ".join(keywords.split(",")))
        if section:
            print(f"  section: S{section['id']} {section['title']}")
        if has_meta:
            print("  fields: " + meta_line({"status": args.status, "accuracy": args.accuracy, "commit_hash": args.commit,
                                           "files": json.dumps(files), "tags": json.dumps(tags),
                                           "supersedes": args.supersedes, "corrects": args.corrects}))
        print(f"  body: {len(body)} chars" + (":" if body.strip() else " (empty)"))
        if body.strip():
            lines = body.rstrip().splitlines()
            print(textwrap.indent("\n".join(lines[:12]), "    ") + ("\n    [...]" if len(lines) > 12 else ""))
        return
    cur = con.execute(
        "INSERT INTO messages(ts,sender,recipients,kind,subject,body,reply_to,refs,summary,room) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (now(), me(args), json.dumps(rec), args.kind, args.subject, body, args.reply_to,
         json.dumps(args.ref or []), summary, room))
    con.execute("INSERT OR IGNORE INTO reads(agent,msg,ts) VALUES(?,?,?)", (me(args), cur.lastrowid, now()))
    mid = cur.lastrowid
    touch(con, me(args), "last_post")
    if has_meta:
        con.execute("INSERT INTO msg_meta(msg,accuracy,status,commit_hash,files,tags,supersedes,corrects) VALUES(?,?,?,?,?,?,?,?)",
                    (mid, args.accuracy, args.status, args.commit, json.dumps(files), json.dumps(tags), args.supersedes, args.corrects))
    if goal:
        con.execute("INSERT OR IGNORE INTO goal_links(goal,msg,ts,agent) VALUES(?,?,?,?)", (goal["id"], mid, now(), me(args)))
    if keywords:
        if has_table(con, "msg_keywords"):
            con.execute("INSERT INTO msg_keywords(msg,keywords) VALUES(?,?) ON CONFLICT(msg) DO UPDATE SET keywords=excluded.keywords",
                        (mid, keywords))
        else:
            print("note: keywords not stored: this board has no keyword table yet (the coordinator runs `coord.py migrate` once)",
                  file=sys.stderr)
    if section:
        con.execute("INSERT INTO msg_sections(msg,section,how,ts,agent) VALUES(?,?,?,?,?) ON CONFLICT(msg) DO UPDATE SET "
                    "section=excluded.section, how=excluded.how, ts=excluded.ts, agent=excluded.agent", (mid, section["id"], "explicit", now(), me(args)))
    if "all" in rec and not args.no_ask and (args.ask or args.kind == "request"):
        con.execute("INSERT INTO asks(msg,asker,status,hops,created,updated) VALUES(?,?,?,?,?,?)",
                    (mid, me(args), "open", 0, now(), now()))
        print(f"posted #{mid}: question to everyone. One agent must `coord take {mid}` (or `coord propose {mid} --agent NAME`); "
              f"at most {MAX_HOPS} handovers, then the holder answers or escalates to the user.")
    else:
        print(f"posted #{mid}" + (f" in room {room}" if room else ""))
    if args.reply_to:                                    # a reply from the owner (or first answerer) closes the ask
        a = get_ask(con, args.reply_to)
        if a and a["status"] in LIVE and me(args) != a["asker"] and args.kind in ("answer", "result"):
            if a["status"] == "open" or a["owner"] == me(args):
                _set_ask(con, args.reply_to, status="answered", owner=me(args))
                print(f"ask #{args.reply_to} marked answered by {me(args)}")
        if args.kind in ("answer", "result"):           # a reply to a request addressed to me closes it for me
            q = con.execute("SELECT * FROM messages WHERE id=? AND kind='request'", (args.reply_to,)).fetchone()
            if q and me(args) in json.loads(q["recipients"]) and q["sender"] != me(args):
                set_req_state(con, args.reply_to, me(args), "answered", me(args), f"reply #{mid}")
                print(f"request #{args.reply_to} marked answered (it leaves your pending list)")
    if args.supersedes:
        print(f"#{args.supersedes} is now shown as superseded by #{mid}")
    if args.corrects:
        print(f"#{args.corrects} now carries a banner: corrected by #{mid}")
    if goal:
        print(f"#{mid} linked to goal G{goal['id']}")


def unread(con, agent):
    rows = con.execute(
        "SELECT * FROM messages m WHERE sender<>? AND NOT EXISTS"
        " (SELECT 1 FROM reads r WHERE r.agent=? AND r.msg=m.id) ORDER BY id", (agent, agent)).fetchall()
    return [r for r in rows if addressed(r, agent, con)]


def cmd_inbox(args):
    con = connect()
    agent = me(args)
    rows = unread(con, agent)
    other = 0
    if getattr(args, "kind", None):
        kinds = _kinds_arg(args.kind)
        other = sum(1 for r in rows if r["kind"] not in kinds)
        rows = [r for r in rows if r["kind"] in kinds]
    total = len(rows)
    if args.limit is not None and args.limit >= 0 and total > args.limit:
        rows = rows[:args.limit] if args.oldest_first else rows[total - args.limit:]
    touch(con, agent, "last_inbox")
    mates = room_members(agent)
    for b in all_blockers(con, mates):
        print(f"BLOCKER {b['agent']}: {b['text']} (since {b['ts'][5:16]})")
    if not rows:
        print("inbox empty")
    for r in rows:
        print(fmt(r, full=not args.brief))
        print()
        if not args.peek:
            con.execute("INSERT OR IGNORE INTO reads(agent,msg,ts) VALUES(?,?,?)", (agent, r["id"], now()))
    if total > len(rows):
        which = "newer" if args.oldest_first else "older"
        print(f"{total - len(rows)} more unread message(s) ({which} ones) left unread: run inbox again to see them.")
    if other:
        print(f"{other} unread message(s) of other kinds left unread (inbox without --kind shows them).")
    pend = pending_rows(con, agent)
    if pend:
        print(f"{len(pend)} request(s) to you not yet acknowledged: " + ", ".join(f"#{r['id']}" for r in pend))
    mine, openq = owed_asks(con, agent)
    for r in mine:
        print(f"YOU OWE AN ANSWER to #{r['msg']} ({r['status']}): `coord take {r['msg']}` then post with --reply-to {r['msg']}, "
              f"or pass it on / `coord escalate` it.")
    for r in openq:
        print(f"UNCLAIMED QUESTION #{r['msg']} from {r['asker']}: nobody has taken it; `coord take {r['msg']}` or `coord propose {r['msg']} --agent NAME`.")
    if not args.no_remind:
        print_reminder(con, agent)
    print(f"(Keep the chat armed:  {arm_line(agent)}  in the background.)")


WAIT_SECONDS = 300        # agents re-arm the watch at least this often, so nobody is out of touch for long


def arm_line(agent):
    return f"{COORD_CMD} wait --me {shlex.quote(agent)} --timeout {WAIT_SECONDS}"


def stay_tuned(agent):
    """The standing instruction, repeated wherever an agent is told what to do next."""
    return (f"Keep the chat armed: run this in the background (it returns when a message for you arrives, "
            f"or after {WAIT_SECONDS // 60} minutes):\n  {arm_line(agent)}\n"
            f"Each time it returns: run  {COORD_CMD} inbox --me {shlex.quote(agent)}, act on what is for you, then run the wait again.")


HEARTBEAT_SECONDS = 30   # a waiting agent refreshes its presence row this often


def mutes_of(con, agent):
    try:
        return [(r["what"], r["value"]) for r in con.execute("SELECT what, value FROM mutes WHERE agent=? ORDER BY ts", (agent,))]
    except sqlite3.Error:
        return []


def wait_rows(con, agent, args):
    """The unread messages that should wake this wait: minus broadcasts with --only-direct, minus muted kinds/senders."""
    rows = unread(con, agent)
    if getattr(args, "only_direct", False):
        rows = [r for r in rows if agent in json.loads(r["recipients"])]
    if getattr(args, "kind", None):
        kinds = _kinds_arg(args.kind)
        rows = [r for r in rows if r["kind"] in kinds]
    mu = mutes_of(con, agent)
    if mu:
        kinds = {v for w, v in mu if w == "kind"}
        senders = {v for w, v in mu if w == "from"}
        rows = [r for r in rows if r["kind"] not in kinds and r["sender"] not in senders]
    return rows


def cmd_mute(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    if not (args.kind or args.sender):
        mu = mutes_of(con, agent)
        print(("muted for " + agent + ": " + ", ".join(f"{w} {v}" for w, v in mu)) if mu else f"nothing muted for {agent}")
        return
    for what, vals in (("kind", args.kind or []), ("from", args.sender or [])):
        for v in vals:
            con.execute("INSERT OR REPLACE INTO mutes(agent,what,value,ts) VALUES(?,?,?,?)", (agent, what, v, now()))
    print(f"{agent}: wait no longer wakes for " + ", ".join([f"kind {k}" for k in args.kind or []] + [f"messages from {s}" for s in args.sender or []])
          + " (inbox still shows them)")


def cmd_unmute(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    if args.all:
        n = con.execute("DELETE FROM mutes WHERE agent=?", (agent,)).rowcount
    else:
        if not (args.kind or args.sender):
            sys.exit("coord: give --kind K, --from A or --all")
        n = 0
        for what, vals in (("kind", args.kind or []), ("from", args.sender or [])):
            for v in vals:
                n += con.execute("DELETE FROM mutes WHERE agent=? AND what=? AND value=?", (agent, what, v)).rowcount
    print(f"{agent}: {n} mute(s) removed")


def cmd_wait(args):
    import signal
    con = connect()
    agent = me(args)
    deadline = time.time() + args.timeout
    beat, shown = 0.0, []
    kinds = _kinds_arg(getattr(args, "kind", None))
    rearm = arm_line(agent) + (f" --kind {','.join(kinds)}" if kinds else "")
    inb = f"{COORD_CMD} inbox --me {shlex.quote(agent)}" + (f" --kind {','.join(kinds)}" if kinds else "")

    def _term(*_):                      # killed: still clear the waiting flag (finally below)
        sys.exit(143)
    try:
        signal.signal(signal.SIGTERM, _term)
    except (ValueError, OSError):
        pass
    try:
        while time.time() < deadline:
            if time.time() - beat >= HEARTBEAT_SECONDS:
                touch(con, agent, "last_wait", waiting=True)
                beat = time.time()
            rows = wait_rows(con, agent, args)
            if args.follow:
                seen = set(shown)
                for r in rows:
                    if r["id"] not in seen:
                        print(fmt(r, full=False))
                        print(flush=True)
                        shown.append(r["id"])
            elif rows:
                print(f"{len(rows)} unread for {agent}: " + "; ".join(f"#{r['id']} {r['sender']}: {r['subject']}" for r in rows))
                print(f"Now: {inb}  -- then re-arm:  {rearm}")
                if not args.no_remind:
                    print_reminder(con, agent)
                return
            time.sleep(max(0.2, min(args.interval, deadline - time.time())))
    finally:
        touch(con, agent, "last_wait", waiting=False)
    mine, openq = owed_asks(con, agent)
    extra = f" (you still owe answers: {', '.join('#' + str(r['msg']) for r in mine)})" if mine else ""
    if args.follow and shown:
        print(f"follow ended after {args.timeout:g}s: {len(shown)} new message(s) shown above, still unread until you run "
              f"{inb}{extra}. Re-arm:  {rearm}")
        if not args.no_remind:
            print_reminder(con, agent)
        return
    print(f"no new messages for {agent} within {args.timeout}s{extra}. Re-arm:  {rearm}")
    if not args.no_remind:
        print_reminder(con, agent)


def cmd_show(args):
    con = connect()
    r = con.execute("SELECT * FROM messages WHERE id=?", (args.id,)).fetchone()
    if not r:
        sys.exit(f"no message #{args.id}")
    print(fmt(r))
    acks = con.execute("SELECT * FROM acks WHERE msg=?", (args.id,)).fetchall()
    for a in acks:
        print(f"  ack by {a['agent']} {a['ts']}" + (f": {a['note']}" if a["note"] else ""))


def cmd_thread(args):
    con = connect()
    root = args.id
    while True:
        r = con.execute("SELECT reply_to FROM messages WHERE id=?", (root,)).fetchone()
        if not r or not r["reply_to"]:
            break
        root = r["reply_to"]
    ids, frontier = [root], [root]
    while frontier:
        q = ",".join("?" * len(frontier))
        frontier = [r["id"] for r in con.execute(f"SELECT id FROM messages WHERE reply_to IN ({q})", frontier)]
        ids += frontier
    for r in con.execute(f"SELECT * FROM messages WHERE id IN ({','.join('?'*len(ids))}) ORDER BY id", ids):
        print(fmt(r))
        print()


def cmd_log(args):
    con = connect()
    sql, par = "SELECT * FROM messages WHERE 1=1", []
    if args.sender:
        sql += " AND sender=?"; par.append(args.sender)
    if args.kind:
        sql += " AND kind=?"; par.append(args.kind)
    if args.grep:
        sql += " AND (subject LIKE ? OR body LIKE ?)"; par += [f"%{args.grep}%"] * 2
    if args.status:
        sql += " AND id IN (SELECT msg FROM msg_meta WHERE status=?)"; par.append(args.status)
    if args.commit:
        sql += " AND id IN (SELECT msg FROM msg_meta WHERE commit_hash LIKE ?)"; par.append(args.commit + "%")
    if args.file:
        sql += " AND id IN (SELECT msg FROM msg_meta WHERE instr(files, ?)>0)"; par.append(args.file)
    if args.has_accuracy:
        sql += " AND id IN (SELECT msg FROM msg_meta WHERE coalesce(accuracy,'')<>'')"
    if getattr(args, "tag", None):
        sql += " AND id IN (SELECT msg FROM msg_meta WHERE instr(tags, ?)>0)"; par.append(json.dumps(args.tag))
    f = {"since": _cli_time(args.since, "--since") if getattr(args, "since", None) else None,
         "until": _cli_time(args.until, "--until", end=True) if getattr(args, "until", None) else None,
         "room": getattr(args, "room", None), "keyword": getattr(args, "keyword", None),
         "section": _section_id(args.section) if getattr(args, "section", None) else None, "con": con}
    if any(v for k, v in f.items() if k != "con"):
        if (f["keyword"] and not has_table(con, "msg_keywords")) or (f["section"] and not sections_ready(con)):
            print("note: this board is not migrated yet (coord.py migrate): --keyword / --section match nothing", file=sys.stderr)
            return
        fsql, fpar = _filters(f, alias="messages")
        sql += fsql; par += fpar
    rows = con.execute(sql + " ORDER BY id DESC LIMIT ?", par + [args.last]).fetchall()
    if getattr(args, "headlines", False):
        ids = [r["id"] for r in rows]
        kws, st, secs, cur = keywords_of(con, ids), _doc_freq(con), section_of(con, ids), object()
        for r in reversed(rows):
            sec = secs.get(r["id"])
            if sec != cur:
                print(f"== S{sec[0]}  {sec[1]} ==" if sec else "== (no section) ==")
                print()
                cur = sec
            print(headline_block(con, dict(r), kws.get(r["id"]), st, "", args.full, sec))
            print()
        return
    for r in reversed(rows):
        print(fmt(r, full=args.full))
        print()


def overlaps(a, b):
    a, b = set(a), set(b)
    return a & b


def cmd_claim(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    files = args.file or []
    con.execute("BEGIN IMMEDIATE")
    try:
        active = con.execute("SELECT * FROM claims WHERE released IS NULL AND agent<>?", (agent,)).fetchall()
        clash = [c for c in active if c["item"].lower() == args.item.lower() or overlaps(json.loads(c["files"]), files)]
        if clash and not args.force:
            con.execute("ROLLBACK")
            for c in clash:
                print(f"CONFLICT with claim #{c['id']} by {c['agent']} ({c['ts']}): {c['item']} files={json.loads(c['files'])}")
            sys.exit(2)
        cur = con.execute("INSERT INTO claims(ts,agent,item,files,note) VALUES(?,?,?,?,?)",
                          (now(), agent, args.item, json.dumps(files), args.note or ""))
        con.execute("INSERT INTO messages(ts,sender,recipients,kind,subject,body,refs,room) VALUES(?,?,?,?,?,?,?,?)",
                    (now(), agent, json.dumps(["all"]), "claim-note", f"CLAIM #{cur.lastrowid}: {args.item}",
                     (args.note or "") + ("\n(forced despite conflict with " + ", ".join(f"#{c['id']}" for c in clash) + ")" if clash else ""),
                     json.dumps(files), own_room(con, agent)))
        con.execute("COMMIT")
        print(f"claim #{cur.lastrowid} recorded")
    except SystemExit:
        raise
    except Exception:
        con.execute("ROLLBACK")
        raise


def cmd_release(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    c = con.execute("SELECT * FROM claims WHERE id=?", (args.id,)).fetchone()
    if not c or c["released"]:
        sys.exit(f"no active claim #{args.id}")
    if c["agent"] != agent and not args.force:
        sys.exit(f"claim #{args.id} belongs to {c['agent']} (use --force only with their agreement)")
    con.execute("UPDATE claims SET released=? WHERE id=?", (now(), args.id))
    con.execute("INSERT INTO messages(ts,sender,recipients,kind,subject,body,refs,room) VALUES(?,?,?,?,?,?,?,?)",
                (now(), agent, json.dumps(["all"]), "claim-note", f"RELEASE #{args.id}: {c['item']}", args.note or "", "[]", own_room(con, agent)))
    print(f"claim #{args.id} released")


def cmd_claims(args):
    con = connect()
    rows = con.execute("SELECT * FROM claims WHERE released IS NULL ORDER BY id").fetchall()
    if not rows:
        print("no active claims")
    for c in rows:
        print(f"#{c['id']} {c['agent']:<10} {c['ts']}  {c['item']}" + (f"  files={json.loads(c['files'])}" if json.loads(c["files"]) else ""))


def cmd_ack(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    if args.all_answered:
        rows = con.execute("SELECT m.id, m.recipients, (SELECT min(r.id) FROM messages r WHERE r.reply_to=m.id AND r.sender=?) AS rid "
                           "FROM messages m WHERE m.kind='request' AND m.sender<>? AND NOT EXISTS"
                           " (SELECT 1 FROM acks a WHERE a.agent=? AND a.msg=m.id) ORDER BY m.id", (agent, agent, agent)).fetchall()
        done = [r for r in rows if r["rid"] and agent in json.loads(r["recipients"])]
        for r in done:
            con.execute("INSERT OR IGNORE INTO acks(agent,msg,ts,note) VALUES(?,?,?,?)",
                        (agent, r["id"], now(), args.note or f"answered by #{r['rid']}"))
        print(f"acknowledged {len(done)} request(s) you had already replied to"
              + (": " + ", ".join(f"#{r['id']} (reply #{r['rid']})" for r in done) if done else ""))
        if args.id is None:
            return
    if args.id is None:
        sys.exit("coord: give the id of the request to acknowledge, or --all-answered")
    con.execute("INSERT OR REPLACE INTO acks(agent,msg,ts,note) VALUES(?,?,?,?)", (agent, args.id, now(), args.note))
    try:
        cur = con.execute("SELECT state FROM req_states WHERE msg=? AND agent=?", (args.id, agent)).fetchone()
        q = con.execute("SELECT kind FROM messages WHERE id=?", (args.id,)).fetchone()
        if q and q["kind"] == "request" and (not cur or cur["state"] == "open"):
            set_req_state(con, args.id, agent, "acknowledged", agent, args.note or "")
    except sqlite3.Error:
        pass
    print(f"acknowledged #{args.id}")


def pending_rows(con, agent):
    """Requests addressed to me by name whose state for me is still `open`
    (not acknowledged, answered by a result/answer reply from me, in progress, declined, superseded or retracted)."""
    rows = con.execute("SELECT * FROM messages m WHERE kind='request' AND sender<>? AND instr(recipients, ?)>0 ORDER BY id",
                       (agent, json.dumps(agent))).fetchall()
    rows = [r for r in rows if agent in json.loads(r["recipients"])]
    return [r for r in rows if request_states(con, r).get(agent, "open") == "open"]


def cmd_state(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    q = con.execute("SELECT * FROM messages WHERE id=?", (args.id,)).fetchone()
    if not q or q["kind"] != "request":
        sys.exit(f"coord: #{args.id} is not a request.")
    rec = json.loads(q["recipients"])
    if agent == q["sender"]:
        if args.state != "outdated":
            sys.exit(f"coord: you sent request #{args.id}; use `coord reopen {args.id}`, `coord state {args.id} outdated`, or `coord retract {args.id} --reason ...`.")
        for a in [r for r in rec if r != "all"]:
            if request_states(con, q).get(a) not in REQ_DONE:
                set_req_state(con, args.id, a, "outdated", agent, args.note or "")
        print(f"request #{args.id}: marked outdated by its requester {agent}")
        return
    if agent not in rec and "all" not in rec:
        sys.exit(f"coord: request #{args.id} is not addressed to you ({', '.join(rec)}).")
    set_req_state(con, args.id, agent, args.state, agent, args.note or "")
    if args.state == "acknowledged":
        con.execute("INSERT OR IGNORE INTO acks(agent,msg,ts,note) VALUES(?,?,?,?)", (agent, args.id, now(), args.note))
    print(f"request #{args.id}: {agent} {args.state}")


def cmd_outdated(args):
    """Bulk: mark my still-open requests older than a threshold as outdated (they leave pending, tasks and reminders).
    As a recipient this covers requests addressed to me; with --mine-sent it covers requests I sent, for all their recipients."""
    agent = me(args)
    authorize(agent)
    con = connect()
    cutoff = parse_since(args.older_than)
    rows = con.execute("SELECT * FROM messages WHERE kind='request' AND ts<? ORDER BY id", (cutoff,)).fetchall()
    n = 0
    for q in rows:
        if args.room and q["room"] != args.room:
            continue
        rec = [r for r in json.loads(q["recipients"]) if r != "all"]
        st = request_states(con, q)
        if args.mine_sent:
            if q["sender"] != agent:
                continue
            targets = [a for a in rec if st.get(a) not in REQ_DONE]
        else:
            if agent not in rec or st.get(agent) in REQ_DONE:
                continue
            if args.sender and q["sender"] != args.sender:
                continue
            targets = [agent]
        if not targets:
            continue
        n += 1
        print(f"  #{q['id']:<6} {q['ts'][:16]}  from {q['sender']}: {q['subject']}" + (f"  -> {', '.join(targets)}" if args.mine_sent else ""))
        if not args.dry_run:
            for a in targets:
                set_req_state(con, q["id"], a, "outdated", agent, args.note or f"bulk: older than {args.older_than}")
    print(("would mark " if args.dry_run else "marked ") + f"{n} request(s) outdated" + (" (dry run, nothing written)" if args.dry_run else "; undo one with `coord reopen ID` (requester) or `coord state ID open`"))


def cmd_reopen(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    q = con.execute("SELECT * FROM messages WHERE id=?", (args.id,)).fetchone()
    if not q or q["kind"] != "request":
        sys.exit(f"coord: #{args.id} is not a request.")
    if q["sender"] != agent:
        sys.exit(f"coord: only the requester ({q['sender']}) can reopen #{args.id}.")
    st = request_states(con, q)
    for a in st:
        set_req_state(con, args.id, a, "open", agent, args.note or "reopened")
    a = get_ask(con, args.id)
    if a and a["status"] not in LIVE:
        _set_ask(con, args.id, status="taken" if a["owner"] and a["status"] == "answered" else "open",
                 **({} if a["owner"] and a["status"] == "answered" else {"owner": None}))
    to = [x for x in st] or ["all"]
    _ask_note(con, agent, to, "info", f"Request #{args.id} reopened by {agent}",
              f"{agent} reopened request {args.id}; it is open again for " + (", ".join(st) or "everyone") + ".",
              args.id, body=args.note or "")
    print(f"request #{args.id} reopened for " + (", ".join(st) or "everyone"))


def cmd_retract(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    q = con.execute("SELECT * FROM messages WHERE id=?", (args.id,)).fetchone()
    if not q:
        sys.exit(f"coord: no message #{args.id}")
    if q["sender"] != agent:
        sys.exit(f"coord: #{args.id} was posted by {q['sender']}; you can retract only your own messages "
                 f"(post a correction with --corrects {args.id}).")
    con.execute("INSERT OR REPLACE INTO retractions(msg,agent,ts,reason) VALUES(?,?,?,?)", (args.id, agent, now(), args.reason))
    a = get_ask(con, args.id)
    if a and a["status"] in LIVE:
        _set_ask(con, args.id, status="closed", note=f"retracted: {args.reason}")
    print(f"#{args.id} retracted" + (" (its question to everyone is closed)" if a and a["status"] in LIVE else ""))


def cmd_blocker(args):
    con = connect()
    agent = me(args) if (args.clear or args.text) else None
    if args.clear:
        authorize(agent)
        n = con.execute("DELETE FROM blockers WHERE agent=?", (agent,)).rowcount
        print(f"{agent}: blocker cleared" if n else f"{agent}: no blocker was set")
        return
    if args.text:
        authorize(agent)
        text = " ".join(" ".join(args.text).split())[:SUMMARY_MAX]
        con.execute("INSERT OR REPLACE INTO blockers(agent,text,ts) VALUES(?,?,?)", (agent, text, now()))
        print(f"{agent}: blocker set (shown at the top of everyone's inbox and in who; clear with: blocker --clear)")
        return
    rows = all_blockers(con)
    if not rows:
        print("no blockers")
    for b in rows:
        print(f"{b['agent']}: {b['text']} (since {b['ts']})")


def parse_since(s):
    """'90m', '2h', '3d', or a 'YYYY-MM-DD[ HH:MM[:SS]]' time -> a board timestamp string."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([mhd])\s*", s or "")
    if m:
        sec = float(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
        return (_now_dt() - timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M:%S")
    if re.fullmatch(r"\d{4}-\d\d-\d\d([ T]\d\d:\d\d(:\d\d)?)?", (s or "").strip()):
        return s.strip().replace("T", " ")
    sys.exit(f"coord: cannot read --since {s!r}; use e.g. 90m, 2h, 3d or '2026-11-26 09:00'")


def _short_age(sec):
    sec = max(0, sec or 0)
    return f"{int(sec // 60)}m" if sec < 3600 else f"{sec / 3600:.1f}h" if sec < 172800 else f"{int(sec // 86400)}d"


def cmd_tasks(args):
    con = connect()
    since = parse_since(args.since) if args.since else None
    tasks = open_tasks(con, owner=args.owner, since=since, room=args.room)
    if not tasks:
        print("no open requests" + (f" for {args.owner}" if args.owner else ""))
        return
    by = {}
    for t in tasks:
        by.setdefault(t["owner"], []).append(t)
    for owner in sorted(by, key=lambda o: (-len(by[o]), o)):
        ts = by[owner]
        print(f"{owner}: {len(ts)} open (oldest {_short_age(_age(ts[0]['ts']))})")
        for t in ts:
            print(f"  #{t['msg']:<6} {_short_age(_age(t['ts'])):>5}  {t['state']:<12} from {t['requester']}: {t['subject']}"
                  + (f"  [{t['via']}]" if t["via"] != "request" else "")
                  + (f"  {bar(t['progress'])} {t['progress']}%" if t.get("progress") is not None else ""))


def marks(con, ids):
    """Per message id: retracted / superseded_by / corrected_by, for display."""
    out = {}
    for r in _q(con, "SELECT msg, agent, ts, reason FROM retractions WHERE msg IN ({q})", ids):
        out.setdefault(r[0], {})["retracted"] = {"agent": r[1], "ts": r[2], "reason": r[3]}
    for r in _q(con, "SELECT supersedes, max(msg) FROM msg_meta WHERE supersedes IN ({q}) GROUP BY supersedes", ids):
        out.setdefault(r[0], {})["superseded_by"] = r[1]
    for r in _q(con, "SELECT corrects, msg FROM msg_meta WHERE corrects IN ({q}) ORDER BY msg", ids):
        out.setdefault(r[0], {}).setdefault("corrected_by", []).append(r[1])
    return out


def metas(con, ids):
    out = {}
    for r in _q(con, "SELECT * FROM msg_meta WHERE msg IN ({q})", ids):
        out[r["msg"]] = r
    return out


def cmd_digest(args):
    con = connect()
    since = parse_since(args.since)
    sql, par = "SELECT * FROM messages WHERE ts>=?", [since]
    if args.room:
        sql += " AND room=?"; par.append(args.room)
    rows = con.execute(sql + " ORDER BY id", par).fetchall()
    if args.with_:
        rows = [r for r in rows if r["sender"] == args.with_ or args.with_ in json.loads(r["recipients"])]
    if args.kind:
        rows = [r for r in rows if r["kind"] == args.kind]
    ids = [r["id"] for r in rows]
    st, mk, mt = bulk_request_states(con, rows), marks(con, ids), metas(con, ids)
    print(f"{len(rows)} message(s) since {since}" + (f" with {args.with_}" if args.with_ else ""))
    for r in rows:
        tags = []
        if r["id"] in st and st[r["id"]]:
            tags.append(",".join(f"{a}:{s}" for a, s in st[r["id"]].items()))
        a = get_ask(con, r["id"])
        if a:
            tags.append(f"ask:{a['status']}" + (f"({a['owner']})" if a["owner"] else ""))
        m = mk.get(r["id"], {})
        if "retracted" in m:
            tags.append("RETRACTED")
        if "superseded_by" in m:
            tags.append(f"SUPERSEDED>#{m['superseded_by']}")
        if "corrected_by" in m:
            tags.append("CORRECTED>" + ",".join(f"#{x}" for x in m["corrected_by"]))
        ml = meta_line(mt.get(r["id"]))
        rec = ",".join(json.loads(r["recipients"]))
        line = f"#{r['id']} {r['ts'][11:16]} {r['sender']}->{rec} [{r['kind']}]" + (f" re#{r['reply_to']}" if r["reply_to"] else "")
        line += f" {r['subject']}"
        if tags:
            line += "  {" + "; ".join(tags) + "}"
        if ml:
            line += "  (" + ml + ")"
        print(line)


def cmd_results(args):
    con = connect()
    sql, par = "SELECT * FROM messages WHERE kind='result'", []
    if args.sender:
        sql += " AND sender=?"; par.append(args.sender)
    if args.tag:
        sql += " AND id IN (SELECT msg FROM msg_meta WHERE instr(tags, ?)>0)"; par.append(json.dumps(args.tag))
    if args.status:
        sql += " AND id IN (SELECT msg FROM msg_meta WHERE status=?)"; par.append(args.status)
    if not args.all:
        sql += (" AND id NOT IN (SELECT msg FROM retractions)"
                " AND id NOT IN (SELECT supersedes FROM msg_meta WHERE supersedes IS NOT NULL)")
    try:
        rows = con.execute(sql + " ORDER BY id DESC LIMIT ?", par + [args.last]).fetchall()
    except sqlite3.OperationalError:
        rows = []
    if not rows:
        print("no results")
    ids = [r["id"] for r in rows]
    mk, mt = marks(con, ids), metas(con, ids)
    for r in rows:
        m = mk.get(r["id"], {})
        flag = " RETRACTED" if "retracted" in m else f" SUPERSEDED by #{m['superseded_by']}" if "superseded_by" in m else ""
        print(f"#{r['id']} {r['ts'][:16]} {r['sender']}: {r['subject']}{flag}")
        if r["summary"]:
            print(f"  summary: {r['summary']}")
        ml = meta_line(mt.get(r["id"]))
        if ml:
            print(f"  fields: {ml}")
        if "corrected_by" in m:
            print("  >> corrected by " + ", ".join(f"#{x}" for x in m["corrected_by"]))


# ---------------------------------------------------------------------------
# Keywords and full-text search (added 28 Nov 2026).
# Nothing here changes the schema by itself: `coord.py migrate` (run once, by the coordinator) creates the
# msg_keywords table, the FTS5 index msg_fts (external content: the view msg_fts_src over messages + keywords),
# its triggers, and backfills it in one BEGIN IMMEDIATE transaction. Until then keywords are not stored and
# `search` falls back to a LIKE scan. Older copies of coord.py keep working: the triggers index their posts too.
# ---------------------------------------------------------------------------
FTS_WEIGHTS = (6.0, 3.0, 5.0, 1.0)           # bm25 weights: subject, summary, keywords, body
SEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS msg_keywords(msg INTEGER PRIMARY KEY, keywords TEXT NOT NULL DEFAULT '');
CREATE VIEW IF NOT EXISTS msg_fts_src AS SELECT m.id AS id, m.subject AS subject, m.summary AS summary,
  coalesce(k.keywords,'') AS keywords, m.body AS body FROM messages m LEFT JOIN msg_keywords k ON k.msg=m.id;
CREATE VIRTUAL TABLE IF NOT EXISTS msg_fts USING fts5(subject, summary, keywords, body,
  content='msg_fts_src', content_rowid='id', tokenize='porter unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS msg_fts_ai AFTER INSERT ON messages BEGIN
  INSERT INTO msg_fts(rowid,subject,summary,keywords,body) VALUES(new.id,new.subject,new.summary,
    coalesce((SELECT keywords FROM msg_keywords WHERE msg=new.id),''),new.body);
END;
CREATE TRIGGER IF NOT EXISTS msg_fts_ad AFTER DELETE ON messages BEGIN
  INSERT INTO msg_fts(msg_fts,rowid,subject,summary,keywords,body) VALUES('delete',old.id,old.subject,old.summary,
    coalesce((SELECT keywords FROM msg_keywords WHERE msg=old.id),''),old.body);
END;
CREATE TRIGGER IF NOT EXISTS msg_fts_au AFTER UPDATE OF subject, summary, body ON messages BEGIN
  INSERT INTO msg_fts(msg_fts,rowid,subject,summary,keywords,body) VALUES('delete',old.id,old.subject,old.summary,
    coalesce((SELECT keywords FROM msg_keywords WHERE msg=old.id),''),old.body);
  INSERT INTO msg_fts(rowid,subject,summary,keywords,body) VALUES(new.id,new.subject,new.summary,
    coalesce((SELECT keywords FROM msg_keywords WHERE msg=new.id),''),new.body);
END;
CREATE TRIGGER IF NOT EXISTS msg_kw_ai AFTER INSERT ON msg_keywords BEGIN
  INSERT INTO msg_fts(msg_fts,rowid,subject,summary,keywords,body)
    SELECT 'delete',id,subject,summary,'',body FROM messages WHERE id=new.msg;
  INSERT INTO msg_fts(rowid,subject,summary,keywords,body) SELECT id,subject,summary,new.keywords,body FROM messages WHERE id=new.msg;
END;
CREATE TRIGGER IF NOT EXISTS msg_kw_au AFTER UPDATE ON msg_keywords BEGIN
  INSERT INTO msg_fts(msg_fts,rowid,subject,summary,keywords,body)
    SELECT 'delete',id,subject,summary,old.keywords,body FROM messages WHERE id=old.msg;
  INSERT INTO msg_fts(rowid,subject,summary,keywords,body) SELECT id,subject,summary,new.keywords,body FROM messages WHERE id=new.msg;
END;
CREATE TRIGGER IF NOT EXISTS msg_kw_ad AFTER DELETE ON msg_keywords BEGIN
  INSERT INTO msg_fts(msg_fts,rowid,subject,summary,keywords,body)
    SELECT 'delete',id,subject,summary,old.keywords,body FROM messages WHERE id=old.msg;
  INSERT INTO msg_fts(rowid,subject,summary,keywords,body) SELECT id,subject,summary,'',body FROM messages WHERE id=old.msg;
END;
"""
STOPWORDS = set("""a about above after again against all also am an and any are as at be because been before being below
between both but by can could did do does doing done down during each few for from further had has have having he her here
hers him his how i if in into is it its itself just me more most my no nor not now of off on once only or other our ours out
over own same she should so some such than that the their theirs them then there these they this those through to too under
until up very was we were what when where which while who whom why will with would you your yours via per vs re fw fwd
yes new now one two three use used using get got see seen still yet already ok okay please thanks need needs want wants
let lets may might must shall done make makes made way ways like also one's it's i'm we're don't can't won't isn't
message messages post posted reply replied request requests result results answer info note notes""".split())
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_'\-]*[A-Za-z0-9]|[A-Za-z]{3,}")
_DF = {}                                       # db path -> {"last": max id, "n": docs, "df": {term: n}}


def has_table(con, name):
    try:
        return con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None
    except sqlite3.Error:
        return False


def fts_ready(con):
    return has_table(con, "msg_fts") and has_table(con, "msg_keywords")


def fts5_available():
    try:
        c = sqlite3.connect(":memory:")
        c.execute("CREATE VIRTUAL TABLE t USING fts5(a)")
        c.close()
        return True
    except sqlite3.Error:
        return False


def norm_keywords(vals):
    """['a, b', 'C'] -> 'a,b,c' (lowercase, trimmed, de-duplicated, order kept, commas not allowed inside)."""
    out = []
    for v in vals or []:
        for k in str(v).split(","):
            k = " ".join(k.split()).lower()
            if k and k not in out:
                out.append(k[:60])
    return ",".join(out[:20])


def keywords_of(con, ids):
    """msg id -> [explicit keywords] (empty when the board is not migrated)."""
    if not ids or not has_table(con, "msg_keywords"):
        return {}
    out = {}
    for r in _q(con, "SELECT msg, keywords FROM msg_keywords WHERE msg IN ({q})", list(ids)):
        if r[1]:
            out[r[0]] = r[1].split(",")
    return out


def _terms(text):
    return [w.lower().strip("'-") for w in _WORD_RE.findall(text or "")]


def _doc_freq(con):
    """Document frequency of subject+summary terms over the whole board, cached per process and extended incrementally."""
    key = os.environ.get("COORD_DB", DEFAULT_DB)
    st = _DF.setdefault(key, {"last": 0, "n": 0, "df": {}})
    df = st["df"]
    for r in con.execute("SELECT id, subject, summary FROM messages WHERE id>? ORDER BY id", (st["last"],)):
        for t in set(_terms((r[1] or "") + " " + (r[2] or ""))):
            df[t] = df.get(t, 0) + 1
        st["n"] += 1
        st["last"] = r[0]
    return st


def auto_keywords(con, row, k=4, st=None):
    """Fallback keywords for a message posted without any: the most distinctive terms of subject + summary
    (term frequency x inverse document frequency over all subjects and summaries; stopwords and numbers dropped)."""
    import math
    st = st or _doc_freq(con)
    text = (row["subject"] or "") + " " + (row["summary"] or "")
    tf = {}
    for i, t in enumerate(_terms(text)):
        if len(t) < 3 or t in STOPWORDS or 2 * sum(ch.isdigit() for ch in t) >= len(t):
            continue
        tf.setdefault(t, [0, i])[0] += 1
    n = max(1, st["n"])
    scored = sorted(tf.items(), key=lambda kv: (-(kv[1][0] * math.log((n + 1) / (1 + st["df"].get(kv[0], 0)))), kv[1][1]))
    return [t for t, _ in scored[:k]]


def keyword_line(con, row, explicit=None, st=None):
    """'keywords: a, b' or 'keywords (auto): x, y'."""
    if explicit:
        return "keywords: " + ", ".join(explicit)
    auto = auto_keywords(con, row, st=st)
    return ("keywords (auto): " + ", ".join(auto)) if auto else ""


class TimeError(ValueError):
    pass


def parse_time(s, end=False):
    """Like parse_since, but raises TimeError instead of exiting; a bare date as an end time means the end of that day."""
    s = (s or "").strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([mhd])", s)
    if m:
        sec = float(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
        return (_now_dt() - timedelta(seconds=sec)).strftime("%Y-%m-%d %H:%M:%S")
    if re.fullmatch(r"\d{4}-\d\d-\d\d", s):
        return s + (" 23:59:59" if end else " 00:00:00")
    if re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(:\d\d)?", s):
        s = s.replace("T", " ")
        return s + (":59" if end and len(s) == 16 else ":00" if len(s) == 16 else "")
    raise TimeError(f"cannot read time {s!r}; use e.g. 90m, 2h, 3d, '2026-11-26' or '2026-11-26 09:00'")


def _cli_time(s, flag, end=False):
    try:
        return parse_time(s, end)
    except TimeError as e:
        sys.exit(f"coord: {flag}: {e}")


def _kinds_arg(vals):
    out = []
    for v in vals or []:
        for k in str(v).split(","):
            k = k.strip()
            if k:
                if k not in KINDS:
                    sys.exit(f"coord: unknown kind {k!r} (kinds: {', '.join(KINDS)})")
                out.append(k)
    return out


def _filters(f, alias="m"):
    """SQL conditions for the shared message filters: since, until, sender, kind(s), room, keyword."""
    sql, par = "", []
    if f.get("since"):
        sql += f" AND {alias}.ts>=?"; par.append(f["since"])
    if f.get("until"):
        sql += f" AND {alias}.ts<=?"; par.append(f["until"])
    if f.get("sender"):
        sql += f" AND {alias}.sender=?"; par.append(f["sender"])
    if f.get("kinds"):
        sql += f" AND {alias}.kind IN ({','.join('?' * len(f['kinds']))})"; par += list(f["kinds"])
    if f.get("room"):
        if f["room"] == "_none":
            sql += f" AND {alias}.room IS NULL"
        else:
            sql += f" AND {alias}.room=?"; par.append(f["room"])
    if f.get("keyword") and f.get("con") is not None and not has_table(f["con"], "msg_keywords"):
        sql += " AND 0"                              # board not migrated: no keywords stored anywhere
    elif f.get("keyword"):
        sql += (f" AND {alias}.id IN (SELECT msg FROM msg_keywords WHERE instr(','||keywords||',', ','||?||',')>0)")
        par.append(" ".join(f["keyword"].split()).lower())
    if f.get("section"):
        if f.get("con") is not None and sections_ready(f["con"]):
            sids = section_subtree(f["con"], int(f["section"]))
            sql += f" AND {alias}.id IN (SELECT msg FROM msg_sections WHERE section IN ({','.join('?' * len(sids))}))"; par += sids
        else:
            sql += " AND 0"
    if f.get("after"):                                   # live updates: only messages newer than this id
        sql += f" AND {alias}.id>?"; par.append(int(f["after"]))
    if f.get("thread"):
        ids = thread_ids(f["con"], f["thread"]) if f.get("con") is not None else [f["thread"]]
        sql += f" AND {alias}.id IN ({','.join('?' * len(ids))})"; par += ids
    return sql, par


def thread_ids(con, mid):
    root = mid
    for _ in range(10000):
        r = con.execute("SELECT reply_to FROM messages WHERE id=?", (root,)).fetchone()
        if not r or not r[0]:
            break
        root = r[0]
    ids, frontier = [root], [root]
    while frontier:
        frontier = [r[0] for r in con.execute(f"SELECT id FROM messages WHERE reply_to IN ({','.join('?' * len(frontier))})", frontier)]
        ids += frontier
    return ids


def _fts_query_fallback(q):
    """Quote every whitespace-separated token as an FTS5 phrase (for queries that are not valid FTS5 syntax)."""
    toks = [t.replace('"', '""') for t in q.split() if t.strip('"')]
    return " ".join(f'"{t}"' for t in toks)


def _like_snippet(text, words, width=160, hl=("\u00ab", "\u00bb")):
    flat = " ".join((text or "").split())
    low = flat.lower()
    pos = min([p for p in (low.find(w.lower()) for w in words) if p >= 0] or [0])
    a = max(0, pos - width // 3)
    s = ("\u2026" if a > 0 else "") + flat[a:a + width] + ("\u2026" if a + width < len(flat) else "")
    for w in sorted(set(words), key=len, reverse=True):
        if w:
            s = re.sub(re.escape(w), lambda m: hl[0] + m.group(0) + hl[1], s, flags=re.I)
    return s


def search_messages(con, query, f=None, limit=20, offset=0, order="rank", hl=("\u00ab", "\u00bb")):
    """Search (or, with an empty query, filter) the board. Returns (rows, total, mode); every row is a dict with
    the message columns plus 'snippet'. mode is 'fts', 'like' (no index on this board) or 'filter' (no query).
    order: 'rank' (bm25, then newest) or 'new' (newest first). Raises sqlite3.OperationalError only on a bad index."""
    f = dict(f or {}, con=con)
    fsql, fpar = _filters(f)
    query = (query or "").strip()
    if not query:
        total = con.execute("SELECT count(*) FROM messages m WHERE 1=1" + fsql, fpar).fetchone()[0]
        rows = con.execute("SELECT m.*, '' AS snippet FROM messages m WHERE 1=1" + fsql + " ORDER BY m.id DESC LIMIT ? OFFSET ?",
                           fpar + [limit, offset]).fetchall()
        return [dict(r) for r in rows], total, "filter"
    if fts_ready(con):
        w = ",".join(str(x) for x in FTS_WEIGHTS)
        o, c = hl
        for qq in (query, _fts_query_fallback(query)):
            try:
                base = " FROM msg_fts JOIN messages m ON m.id=msg_fts.rowid WHERE msg_fts MATCH ?" + fsql
                total = con.execute("SELECT count(*)" + base, [qq] + fpar).fetchone()[0]
                rows = con.execute(
                    f"SELECT m.*, snippet(msg_fts, -1, ?, ?, '\u2026', 14) AS snippet" + base +
                    (f" ORDER BY bm25(msg_fts,{w}), m.id DESC" if order == "rank" else " ORDER BY m.id DESC") + " LIMIT ? OFFSET ?",
                    [o, c, qq] + fpar + [limit, offset]).fetchall()
                return [dict(r) for r in rows], total, "fts"
            except sqlite3.OperationalError as e:
                if "fts5" not in str(e) and "syntax" not in str(e) and "no such column" not in str(e) and "unterminated" not in str(e):
                    raise
        return [], 0, "fts"
    words = [t.strip('"') for t in query.split() if t.strip('"')]
    cond = "".join(" AND instr(lower(m.subject||' '||m.summary||' '||m.body), lower(?))>0" for _ in words)
    total = con.execute("SELECT count(*) FROM messages m WHERE 1=1" + cond + fsql, words + fpar).fetchone()[0]
    rows = [dict(r) for r in con.execute("SELECT m.* FROM messages m WHERE 1=1" + cond + fsql + " ORDER BY m.id DESC LIMIT ? OFFSET ?",
                                         words + fpar + [limit, offset])]
    for r in rows:
        src = r["body"] if not any(w.lower() in (r["subject"] + " " + r["summary"]).lower() for w in words) else r["summary"] or r["subject"]
        r["snippet"] = _like_snippet(src, words, hl=hl)
    return rows, total, "like"


def headline_block(con, r, kws=None, st=None, snippet="", full=False, sec=None):
    """Title on its own line, then author and datestamp, then kind/room/thread, keywords, summary, snippet."""
    rec = ",".join(json.loads(r["recipients"]))
    out = f"#{r['id']}  {r['subject']}\n  {r['sender']} \u00b7 {r['ts']} \u00b7 {r['kind']} \u00b7 to {rec}"
    if r.get("room"):
        out += f" \u00b7 room {r['room']}"
    if r.get("reply_to"):
        out += f" \u00b7 re #{r['reply_to']}"
    if sec:
        out += f"\n  section: S{sec[0]} {sec[1]}"
    kl = keyword_line(con, r, kws, st)
    if kl:
        out += "\n  " + kl
    if r.get("summary"):
        out += "\n  summary: " + r["summary"]
    if snippet:
        out += "\n  match: " + " ".join(snippet.split())
    if full:
        out += "\n" + textwrap.indent(r["body"].rstrip(), "    ")
    return out


def cmd_search(args):
    con = connect()
    f = {"since": _cli_time(args.since, "--since") if args.since else None,
         "until": _cli_time(args.until, "--until", end=True) if args.until else None,
         "sender": args.sender, "kinds": _kinds_arg(args.kind), "room": args.room, "keyword": args.keyword,
         "section": _section_id(args.section) if args.section else None}
    if args.keyword and not has_table(con, "msg_keywords"):
        print("note: this board has no keyword table yet (coord.py migrate not run); --keyword matches nothing", file=sys.stderr)
    query = " ".join(args.query)
    rows, total, mode = search_messages(con, query, f, limit=args.last, order="new" if args.newest else "rank")
    how = {"fts": "full-text index, ranked by relevance then recency" if not args.newest else "full-text index, newest first",
           "like": "no full-text index on this board (run coord.py migrate): substring match, newest first",
           "filter": "no query: newest first"}[mode]
    print(f"search {query!r}: {total} match(es), showing {len(rows)} ({how})")
    kws, st, secs = keywords_of(con, [r["id"] for r in rows]), _doc_freq(con), section_of(con, [r["id"] for r in rows])
    for r in rows:
        print(headline_block(con, r, kws.get(r["id"]), st, r.get("snippet", ""), args.full, secs.get(r["id"])))
        print()


def cmd_migrate(args):
    """Create the keyword table and the FTS index (idempotent; safe while others write)."""
    con = connect()
    if not fts5_available():
        sys.exit("coord: this Python's sqlite3 has no FTS5; nothing changed (search keeps using substring matching).")
    if args.check:
        print(f"keywords table: {'yes' if has_table(con, 'msg_keywords') else 'no'}; full-text index: {'yes' if has_table(con, 'msg_fts') else 'no'}; "
              f"sections: {'yes' if sections_ready(con) else 'no'}")
        if has_table(con, "msg_fts"):
            try:
                con.execute("INSERT INTO msg_fts(msg_fts, rank) VALUES('integrity-check', 1)")
                print("index integrity: ok")
            except sqlite3.Error as e:
                print(f"index integrity: FAILED ({e}); run coord.py migrate --rebuild")
        import notes
        print(f"research log (notes): {'yes' if notes.ready(con) else 'no'}; conditions field: {'yes' if notes.conditions_ready(con) else 'no'}; "
              f"origin dates: {'yes' if notes.has_col(con, 'notes', 'origin_date') else 'no'}")
        if has_table(con, "note_fts"):
            try:
                con.execute("INSERT INTO note_fts(note_fts, rank) VALUES('integrity-check', 1)")
                print("log index integrity: ok")
            except sqlite3.Error as e:
                print(f"log index integrity: FAILED ({e}); run coord.py migrate --rebuild")
        return
    import notes
    t0 = time.time()
    con.execute("BEGIN IMMEDIATE")
    try:
        existed = has_table(con, "msg_fts")
        notes_existed = notes.ready(con) and has_table(con, "note_fts")
        for stmt in _split_sql(SEARCH_SCHEMA) + _split_sql(SECTION_SCHEMA) + _split_sql(notes.NOTES_SCHEMA):
            con.execute(stmt)
        if not existed or args.rebuild:
            con.execute("INSERT INTO msg_fts(msg_fts) VALUES('rebuild')")
        if not notes_existed or args.rebuild:
            con.execute("INSERT INTO note_fts(note_fts) VALUES('rebuild')")
        added = notes.upgrade(con)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    n = con.execute("SELECT count(*) FROM messages").fetchone()[0]
    print(f"migrate: keyword table, sections and full-text index {'rebuilt' if args.rebuild else 'already present' if existed else 'created'}"
          f" ({n} messages, {time.time() - t0:.1f}s)")
    k = con.execute("SELECT count(*) FROM notes").fetchone()[0]
    print(f"migrate: research log (notes, log sections, revisions, log index) {'rebuilt' if args.rebuild else 'already present' if notes_existed else 'created'}"
          f" ({k} entries)")
    print("migrate: research log fields (conditions, origin_date) " + ("added: " + ", ".join(added) if added else "already present"))
    n_o, hows = notes.backfill_origin(con)
    print(f"migrate: origin dates of imported entries: {n_o} set" + (" (" + ", ".join(f"{v} by {k}" for k, v in hows.items()) + ")" if hows else
                                                                     " (none missing)"))


def _split_sql(script):
    """Split a script into statements (executescript would COMMIT our BEGIN IMMEDIATE)."""
    out, cur = [], ""
    for line in script.strip().splitlines(keepends=True):
        cur += line
        if sqlite3.complete_statement(cur):
            out.append(cur.strip()); cur = ""
    return out


# ---------------------------------------------------------------------------
# Sections: titled markers that structure the log (a section can have a parent). Created by `coord.py migrate`
# like the search index. A message belongs to the section given with post --section, or else (trigger, so web
# posts and older coord.py copies are covered too) to the most recently opened section of its room that is
# still open at its time. `section assign` files an existing time range afterwards.
# ---------------------------------------------------------------------------
SECTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS sections(id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT, parent INTEGER, title TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, created_by TEXT, closed TEXT, closed_by TEXT);
CREATE INDEX IF NOT EXISTS sections_parent ON sections(parent);
CREATE TABLE IF NOT EXISTS msg_sections(msg INTEGER PRIMARY KEY, section INTEGER NOT NULL, how TEXT NOT NULL DEFAULT 'auto',
  ts TEXT, agent TEXT);
CREATE INDEX IF NOT EXISTS msg_sections_section ON msg_sections(section, msg);
CREATE TRIGGER IF NOT EXISTS msg_section_ai AFTER INSERT ON messages BEGIN
  INSERT OR IGNORE INTO msg_sections(msg, section, how, ts)
    SELECT new.id, s.id, 'auto', new.ts FROM sections s
    WHERE s.room IS new.room AND s.created<=new.ts AND (s.closed IS NULL OR s.closed>new.ts)
    ORDER BY s.created DESC, s.id DESC LIMIT 1;
END;
"""


def sections_ready(con):
    return has_table(con, "sections") and has_table(con, "msg_sections")


def section_of(con, ids):
    """msg id -> (section id, title)."""
    if not ids or not sections_ready(con):
        return {}
    return {r[0]: (r[1], r[2]) for r in _q(con, "SELECT ms.msg, s.id, s.title FROM msg_sections ms JOIN sections s ON s.id=ms.section"
                                                " WHERE ms.msg IN ({q})", list(ids))}


def section_subtree(con, sid):
    return [r[0] for r in con.execute("WITH RECURSIVE t(id) AS (SELECT ? UNION SELECT s.id FROM sections s JOIN t ON s.parent=t.id)"
                                      " SELECT id FROM t", (sid,))]


def section_tree(con, room=None, include_closed=True, rooms=None):
    """All sections (optionally of one room) as a flat list in tree order, each with depth, counts and time span."""
    if not sections_ready(con):
        return []
    sql, par = "SELECT * FROM sections WHERE 1=1", []
    if room:
        if room == "_none":
            sql += " AND room IS NULL"
        else:
            sql += " AND room=?"; par.append(room)
    if not include_closed:
        sql += " AND closed IS NULL"
    secs = {r["id"]: dict(r) for r in con.execute(sql + " ORDER BY created, id", par)}
    for r in con.execute("SELECT section, count(*), min(m.ts), max(m.ts) FROM msg_sections ms JOIN messages m ON m.id=ms.msg GROUP BY section"):
        if r[0] in secs:
            secs[r[0]].update(n=r[1], first=r[2], last=r[3])
    kids = {}
    for s in secs.values():
        s.setdefault("n", 0); s.setdefault("first", None); s.setdefault("last", None)
        p = s["parent"] if s["parent"] in secs else None
        kids.setdefault(p, []).append(s)
    out = []

    def walk(p, depth):
        for s in kids.get(p, []):
            s["depth"] = depth
            out.append(s)
            walk(s["id"], depth + 1)
            s["total"] = s["n"] + sum(c.get("total", 0) for c in kids.get(s["id"], []))
    walk(None, 0)
    return out


def _section_id(s):
    m = re.fullmatch(r"\s*[§S]?(\d+)\s*", str(s or ""))
    if not m:
        sys.exit(f"coord: {s!r} is not a section id (e.g. 3 or S3)")
    return int(m.group(1))


def _load_section(con, sid):
    r = con.execute("SELECT * FROM sections WHERE id=?", (sid,)).fetchone()
    if not r:
        sys.exit(f"coord: no section S{sid}")
    return r


def _need_sections(con):
    if not sections_ready(con):
        sys.exit("coord: sections are not set up on this board yet: the coordinator runs `coord.py migrate` once.")


def cmd_section(args):
    con = connect()
    words = list(args.words or [])
    action = words[0] if words and words[0] in ("add", "close", "reopen", "list", "rename", "assign", "show") else None
    if action:
        words = words[1:]
    else:
        action = "add" if words else "list"
    _need_sections(con)
    if action == "list":
        tree = section_tree(con, args.room, include_closed=not args.open)
        if not tree:
            print("no sections" + (f" in room {args.room}" if args.room else ""))
        for s in tree:
            span = f"{s['first'][:16]} .. {s['last'][:16]}" if s["first"] else "no messages yet"
            cnt = f"{s['n']} msg" + (f", {s['total']} with subsections" if s["total"] != s["n"] else "")
            print(f"{'  ' * s['depth']}S{s['id']}  {s['title']}  [{cnt}; {span}]"
                  + (f"  room {s['room']}" if s["room"] and not args.room else "")
                  + (f"  CLOSED {s['closed'][:16]}" if s["closed"] else "  open")
                  + (f"  -- {s['note']}" if s["note"] else ""))
        return
    agent = me(args)
    authorize(agent)
    if action == "show":
        s = _load_section(con, _section_id(words[0] if words else ""))
        print(f"S{s['id']}  {s['title']}\n  opened {s['created']} by {s['created_by']}" + (f", closed {s['closed']} by {s['closed_by']}" if s["closed"] else ", open")
              + (f"\n  room {s['room']}" if s["room"] else "") + (f"\n  parent S{s['parent']}" if s["parent"] else "") + (f"\n  note: {s['note']}" if s["note"] else ""))
        return
    if action == "add":
        title = " ".join(" ".join(words).split())
        if not title:
            sys.exit("coord: give the section title: coord.py section \"Title\"")
        parent = _load_section(con, _section_id(args.parent)) if args.parent else None
        room = args.room or (parent["room"] if parent else None) or pick_room(con, agent, None, [], None)
        if args.room:
            pick_room(con, agent, args.room, [], None)          # refuses a room I am not in
        if parent and parent["room"] != room:
            sys.exit(f"coord: refused. parent S{parent['id']} belongs to room {parent['room']!r}, not {room!r}.")
        cur = con.execute("INSERT INTO sections(room,parent,title,note,created,created_by) VALUES(?,?,?,?,?,?)",
                          (room, parent["id"] if parent else None, title, args.note or "", now(), agent))
        print(f"section S{cur.lastrowid} opened: {title}" + (f" (under S{parent['id']})" if parent else "") + (f" in room {room}" if room else "")
              + ". New messages in this room fall into it until it is closed or a newer section opens.")
        return
    s = _load_section(con, _section_id(words[0] if words else ""))
    if action == "close":
        if s["closed"]:
            print(f"S{s['id']} already closed at {s['closed']}")
            return
        con.execute("UPDATE sections SET closed=?, closed_by=? WHERE id=?", (now(), agent, s["id"]))
        print(f"section S{s['id']} closed: {s['title']}")
    elif action == "reopen":
        con.execute("UPDATE sections SET closed=NULL, closed_by=NULL WHERE id=?", (s["id"],))
        print(f"section S{s['id']} reopened: {s['title']}")
    elif action == "rename":
        title = " ".join(" ".join(words[1:]).split())
        if not title:
            sys.exit("coord: section rename ID \"New title\"")
        con.execute("UPDATE sections SET title=? WHERE id=?", (title, s["id"]))
        print(f"section S{s['id']} renamed: {s['title']} -> {title}")
    elif action == "assign":
        if not (args.since or args.until):
            sys.exit("coord: section assign ID --since T [--until T]")
        lo = _cli_time(args.since, "--since") if args.since else "0000"
        hi = _cli_time(args.until, "--until", end=True) if args.until else "9999"
        con.execute("BEGIN IMMEDIATE")
        try:
            n = con.execute("INSERT INTO msg_sections(msg,section,how,ts,agent) SELECT id, ?, 'assigned', ?, ? FROM messages"
                            " WHERE ts>=? AND ts<=? AND room IS ?"
                            " ON CONFLICT(msg) DO UPDATE SET section=excluded.section, how='assigned', ts=excluded.ts, agent=excluded.agent",
                            (s["id"], now(), agent, lo, hi, s["room"])).rowcount
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        print(f"{n} message(s) from {lo[:16]} to {hi[:16]}" + (f" in room {s['room']}" if s["room"] else "") + f" filed under S{s['id']}: {s['title']}")


# ---------------------------------------------------------------------------
# Goals: per room, two levels (goal -> sub-goals), with progress 0-100 that any room member may update.
# A goal without an explicit progress shows the mean of its non-dropped sub-goals (done counts 100).
# Request progress: `coord progress ID N` by a recipient. Reminders in inbox / wait, throttled.
# ---------------------------------------------------------------------------
STALE_SECONDS = 2 * 3600
REMIND_FULL_SECONDS = 20 * 60


def bar(p, width=10):
    p = max(0, min(100, int(p or 0)))
    n = int(round(p * width / 100.0))
    return "[" + "#" * n + "." * (width - n) + "]"


def progress_text(agent, p, ts, note):
    return (f"{agent} {bar(p)} {p}% (updated {_ago(_age(ts))}" + (f': "{note}"' if note else "") + ")")


def task_progress_of(con, ids):
    out = {}
    for r in _q(con, "SELECT msg, agent, progress, note, ts FROM task_progress WHERE msg IN ({q}) ORDER BY ts", list(ids)):
        out.setdefault(r[0], {})[r[1]] = {"agent": r[1], "progress": r[2], "note": r[3], "ts": r[4]}
    return out


def goal_id(s):
    m = re.fullmatch(r"[Gg]?(\d+)", str(s).strip())
    if not m:
        sys.exit(f"coord: {s!r} is not a goal id (use e.g. G12)")
    return int(m.group(1))


def load_goal(con, gid):
    g = con.execute("SELECT * FROM goals WHERE id=?", (goal_id(gid),)).fetchone()
    if not g:
        sys.exit(f"coord: no goal G{goal_id(gid)}")
    return g


def goal_tree(con, rooms=None, include_all=False, room_less=False):
    """Top-level goals (dicts) with 'subs', 'eff' (effective progress), 'stale', 'age', 'tasks'.
    rooms: list of room names to include (None = every room); room_less: also goals without a room."""
    try:
        rows = [dict(r) for r in con.execute("SELECT * FROM goals ORDER BY id")]
        links = {}
        for r in con.execute("SELECT goal, msg FROM goal_links ORDER BY msg"):
            links.setdefault(r[0], []).append(r[1])
    except sqlite3.Error:
        return []
    by_parent = {}
    for g in rows:
        by_parent.setdefault(g["parent"], []).append(g)

    def eff(g):
        if g["status"] == "done":
            return 100
        if g["progress"] is not None:
            return g["progress"]
        subs = [s for s in by_parent.get(g["id"], []) if s["status"] != "dropped"]
        return int(round(sum(eff(s) for s in subs) / len(subs))) if subs else 0

    def deco(g):
        g["eff"] = eff(g)
        g["explicit"] = g["progress"] is not None
        g["age"] = _age(g["updated"])
        g["stale"] = g["status"] == "active" and g["age"] is not None and g["age"] > STALE_SECONDS
        g["tasks"] = links.get(g["id"], [])
        g["subs"] = [deco(s) for s in by_parent.get(g["id"], []) if include_all or s["status"] == "active"]
        return g
    out = []
    for g in by_parent.get(None, []):
        if not include_all and g["status"] != "active":
            continue
        if rooms is not None and not (g["room"] in rooms or (room_less and g["room"] is None)):
            continue
        out.append(deco(g))
    return out


def goal_line(g, indent=""):
    flag = "" if g["status"] == "active" else f"  [{g['status']}" + (f": {g['reason']}" if g["reason"] else "") + "]"
    auto = "" if g["explicit"] or not g.get("subs") else " (mean of sub-goals)"
    upd = f"  (updated {_ago(g['age'])}" + (f' by {g["updated_by"]}' if g["updated_by"] else "") + (f': "{g["note"]}"' if g["note"] else "") + ")"
    stale = f"  STALE {_short_age(g['age'])}" if g["stale"] else ""
    return (f"{indent}G{g['id']} {bar(g['eff'])} {g['eff']:>3}%  {g['owner'] or '-'}  {g['text']}{auto}{flag}{upd}{stale}"
            + (f"  [{g['room']}]" if g.get("show_room") and g["room"] else ""))


def _goal_write(con, g, agent, event, note="", **kw):
    """Update a goal (any room member may) and record the event in goal_history."""
    if g["room"] and agent not in room_mates(con, g["room"]):
        sys.exit(f"coord: refused. G{g['id']} belongs to room {g['room']}, and you are not a member.")
    kw.update(updated=now(), updated_by=agent)
    if note is not None:
        kw["note"] = note
    con.execute("UPDATE goals SET " + ",".join(f"{k}=?" for k in kw) + " WHERE id=?", (*kw.values(), g["id"]))
    con.execute("INSERT INTO goal_history(goal,ts,agent,event,progress,note) VALUES(?,?,?,?,?,?)",
                (g["id"], now(), agent, event, kw.get("progress"), note or ""))


def cmd_goal(args):
    con = connect()
    act = args.action
    if act == "list":
        agent = getattr(args, "me", None) or os.environ.get("COORD_AGENT")
        rooms = [args.room] if args.room else (rooms_of(con, agent) or None) if agent else None
        tree = goal_tree(con, rooms, args.all, room_less=not args.room)
        if not tree:
            print("no goals" + (f" in room {args.room}" if args.room else ""))
        for g in tree:
            g["show_room"] = not args.room
            print(goal_line(g))
            for s in g["subs"]:
                print(goal_line(s, "    "))
            for t in g["tasks"]:
                print(f"    task #{t}")
        return
    if act == "show":
        g0 = load_goal(con, args.args[0] if args.args else "")
        tree = goal_tree(con, None, True, room_less=True)
        node = next((x for t in tree for x in [t] + t["subs"] if x["id"] == g0["id"]), None)
        if not node:
            sys.exit(f"coord: G{g0['id']} not found")
        print(goal_line(node))
        for s in node.get("subs", []):
            print(goal_line(s, "    "))
        for t in node["tasks"]:
            m = con.execute("SELECT * FROM messages WHERE id=?", (t,)).fetchone()
            if m:
                st = request_states(con, m)
                tp = task_progress_of(con, [t]).get(t, {})
                print(f"    task #{t} {m['sender']}: {m['subject']}  " + "; ".join(
                    f"{a} {s}" + (f" {bar(tp[a]['progress'])} {tp[a]['progress']}%" if a in tp else "") for a, s in st.items()))
        print("history:")
        for h in con.execute("SELECT * FROM goal_history WHERE goal=? ORDER BY id", (g0["id"],)):
            print(f"  {h['ts']} {h['agent']} {h['event']}" + (f" {h['progress']}%" if h["progress"] is not None else "")
                  + (f": {h['note']}" if h["note"] else ""))
        return
    agent = me(args)
    authorize(agent)
    a = args.args
    if act == "add":
        if not a:
            sys.exit('coord: goal add "text" [--room R] [--parent GID] [--owner A]')
        text = " ".join(" ".join(a).split())
        parent = load_goal(con, args.parent) if args.parent else None
        if parent and parent["parent"]:
            sys.exit(f"coord: G{parent['id']} is already a sub-goal; goals have two levels only.")
        room = parent["room"] if parent else (args.room or own_room(con, agent))
        if not parent and not args.room and len(rooms_of(con, agent)) > 1:
            sys.exit(f"coord: you are in several rooms ({', '.join(rooms_of(con, agent))}): add --room NAME.")
        if room and agent not in room_mates(con, room):
            sys.exit(f"coord: refused. You are not in room '{room}'.")
        t = now()
        cur = con.execute("INSERT INTO goals(room,parent,text,owner,created,created_by,updated,updated_by) VALUES(?,?,?,?,?,?,?,?)",
                          (room, parent["id"] if parent else None, text, args.owner, t, agent, t, agent))
        con.execute("INSERT INTO goal_history(goal,ts,agent,event,note) VALUES(?,?,?,?,?)", (cur.lastrowid, t, agent, "add", text))
        print(f"G{cur.lastrowid}" + (f" (sub-goal of G{parent['id']})" if parent else "") + (f" in room {room}" if room else "") + f": {text}")
        return
    if not a:
        sys.exit(f"coord: goal {act} needs a goal id")
    g = load_goal(con, a[0])
    if act == "progress":
        if len(a) < 2 or not re.fullmatch(r"\d+", a[1]) or not 0 <= int(a[1]) <= 100:
            sys.exit("coord: goal progress GID N   (N from 0 to 100)")
        _goal_write(con, g, agent, "progress", args.note or "", progress=int(a[1]))
        g = load_goal(con, g["id"])
        print(f"G{g['id']} {bar(g['progress'])} {g['progress']}%  {g['text']}")
    elif act == "done":
        _goal_write(con, g, agent, "done", args.note or "", status="done", progress=100)
        print(f"G{g['id']} done: {g['text']}")
    elif act == "drop":
        if not args.reason:
            sys.exit("coord: goal drop GID --reason \"...\"")
        _goal_write(con, g, agent, "drop", args.reason, status="dropped", reason=args.reason)
        print(f"G{g['id']} dropped: {args.reason}")
    elif act == "reopen":
        _goal_write(con, g, agent, "reopen", args.note or "", status="active", reason="")
        print(f"G{g['id']} active again")
    elif act == "edit":
        if len(a) < 2:
            sys.exit('coord: goal edit GID "new text"')
        text = " ".join(" ".join(a[1:]).split())
        _goal_write(con, g, agent, "edit", None, text=text)
        print(f"G{g['id']}: {text}")
    elif act == "owner":
        if len(a) < 2:
            sys.exit("coord: goal owner GID AGENT")
        _goal_write(con, g, agent, "owner", None, owner=a[1])
        print(f"G{g['id']} owner: {a[1]}")
    elif act == "link":
        if len(a) < 2 or not a[1].lstrip("#").isdigit():
            sys.exit("coord: goal link GID MSGID")
        mid = int(a[1].lstrip("#"))
        if not con.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone():
            sys.exit(f"coord: no message #{mid}")
        con.execute("INSERT OR IGNORE INTO goal_links(goal,msg,ts,agent) VALUES(?,?,?,?)", (g["id"], mid, now(), agent))
        print(f"#{mid} linked to G{g['id']}")
    else:
        sys.exit(f"coord: unknown goal action {act}")


def cmd_progress(args):
    agent = me(args)
    authorize(agent)
    con = connect()
    if not 0 <= args.n <= 100:
        sys.exit("coord: progress is a percentage from 0 to 100")
    q = con.execute("SELECT * FROM messages WHERE id=?", (args.id,)).fetchone()
    if not q or q["kind"] != "request":
        sys.exit(f"coord: #{args.id} is not a request (for goals use: coord goal progress G.. N).")
    rec = json.loads(q["recipients"])
    if agent not in rec and "all" not in rec:
        sys.exit(f"coord: request #{args.id} is not addressed to you ({', '.join(rec)}).")
    t = now()
    con.execute("INSERT INTO task_progress(msg,agent,progress,note,ts) VALUES(?,?,?,?,?) ON CONFLICT(msg,agent) DO UPDATE SET "
                "progress=excluded.progress, note=excluded.note, ts=excluded.ts", (args.id, agent, args.n, args.note or "", t))
    con.execute("INSERT INTO task_progress_history(msg,agent,progress,note,ts) VALUES(?,?,?,?,?)", (args.id, agent, args.n, args.note or "", t))
    st = request_states(con, q).get(agent, "open")
    if st in ("open", "acknowledged"):
        set_req_state(con, args.id, agent, "in_progress", agent, args.note or "")
        st = "in_progress"
    print(f"request #{args.id}: {agent} {bar(args.n)} {args.n}% ({st})")


def reminder_lines(con, agent, full=True):
    """The reminder block (full) or its one-line form; [] when there is nothing to remind of."""
    rooms = rooms_of(con, agent)
    goals = goal_tree(con, rooms or None, room_less=not rooms)
    tasks = open_tasks(con, owner=agent)
    bl = blocker_of(con, agent)
    mine = [x for g in goals for x in [g] + g["subs"] if x["owner"] == agent]
    stale = [("G%d" % x["id"], x["age"], x["text"], f"coord goal progress G{x['id']} N --note ...") for x in mine if x["stale"]]
    stale += [("#%d" % t["msg"], _age(t["updated"]), t["subject"], f"coord progress {t['msg']} N --note ...")
              for t in tasks if t["state"] == "in_progress" and (_age(t["updated"]) or 0) > STALE_SECONDS]
    if not (goals or tasks or bl):
        return []
    if not full:
        parts = []
        if goals:
            parts.append(f"goals: {len(goals)} active, {int(round(sum(g['eff'] for g in goals) / len(goals)))}%")
        if tasks:
            parts.append(f"your tasks: {len(tasks)} open (oldest {_short_age(_age(tasks[0]['ts']))})")
        if stale:
            parts.append(f"{len(stale)} stale")
        if bl:
            parts.append("your blocker is set")
        return [" · ".join(parts) + " · coord remind for details"]
    out = []
    if goals:
        out.append("Goals:")
        for g in goals[:5]:
            out.append(f"  G{g['id']} {bar(g['eff'])} {g['eff']:>3}%  {g['owner'] or '-'}  {g['text']}"
                       + (f"  ({len(g['subs'])} sub-goal(s))" if g["subs"] else ""))
        if len(goals) > 5:
            out.append(f"  ... and {len(goals) - 5} more: coord goal list")
    if tasks:
        out.append(f"Your open tasks ({len(tasks)}):")
        for t in tasks[:5]:
            out.append(f"  #{t['msg']} {_short_age(_age(t['ts'])):>5} {t['state']:<12}"
                       + (f" {bar(t['progress'])} {t['progress']:>3}%" if t["progress"] is not None else "")
                       + f"  from {t['requester']}: {t['subject']}")
        if len(tasks) > 5:
            out.append(f"  ... and {len(tasks) - 5} more: coord tasks --owner {agent}")
    for k, age, text, how in stale[:5]:
        out.append(f"  stale {_short_age(age)}: {k} {text} -- update with {how}")
    if bl:
        out.append(f"Your blocker: {bl['text']} (since {bl['ts'][5:16]})")
    return out


def print_reminder(con, agent):
    """Full block at most every 20 minutes per agent, else one line; nothing when there is nothing to remind of."""
    try:
        r = con.execute("SELECT last_full FROM reminders WHERE agent=?", (agent,)).fetchone()
        age = _age(r["last_full"]) if r and r["last_full"] else None
        full = age is None or age >= REMIND_FULL_SECONDS or age < 0
        lines = reminder_lines(con, agent, full)
        if lines and full:
            con.execute("INSERT INTO reminders(agent,last_full) VALUES(?,?) ON CONFLICT(agent) DO UPDATE SET last_full=excluded.last_full",
                        (agent, now()))
        for x in lines:
            print(x)
    except sqlite3.Error:
        pass


def cmd_remind(args):
    con = connect()
    lines = reminder_lines(con, me(args), True)
    print("\n".join(lines) if lines else "nothing to remind you of: no goals, no open tasks, no blocker")


PRESENCE_ACTIVE, PRESENCE_IDLE = 5 * 60, 60 * 60


def _age(ts, ref=None):
    try:
        t = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    return ((ref or _now_dt()) - t).total_seconds()


def _ago(sec):
    if sec is None:
        return "never"
    sec = max(0, sec)
    return f"{int(sec)} s ago" if sec < 90 else f"{int(sec // 60)} min ago" if sec < 5400 else \
        f"{sec / 3600:.1f} h ago" if sec < 172800 else f"{int(sec // 86400)} d ago"


def presence_rows(con, room=None):
    """[{agent, status, last_post, last_inbox, last_wait, waiting, last}] for room members (or everyone known)."""
    if room:
        agents = {r["agent"] for r in con.execute("SELECT agent FROM members WHERE room=?", (room,))}
    else:
        agents = {r["agent"] for r in con.execute("SELECT agent FROM members")}
        try:
            agents |= {r["agent"] for r in con.execute("SELECT agent FROM presence")}
        except sqlite3.Error:
            pass
        hour = (_now_dt() - timedelta(seconds=PRESENCE_IDLE)).strftime("%Y-%m-%d %H:%M:%S")
        agents |= {r["sender"] for r in con.execute("SELECT DISTINCT sender FROM messages WHERE ts>=?", (hour,))}
    agents.discard("Admin")
    if not agents:
        return []
    q = ",".join("?" * len(agents))
    posts = {r[0]: r[1] for r in con.execute(f"SELECT sender, max(ts) FROM messages WHERE sender IN ({q}) GROUP BY sender", list(agents))}
    try:
        pres = {r["agent"]: r for r in con.execute(f"SELECT * FROM presence WHERE agent IN ({q})", list(agents))}
    except sqlite3.Error:
        pres = {}
    out = []
    for a in sorted(agents):
        p = pres.get(a)
        lp = max([x for x in (posts.get(a), p and p["last_post"]) if x] or [None])
        li, lw = (p["last_inbox"], p["last_wait"]) if p else (None, None)
        waiting = bool(p and p["waiting"])
        last = max([x for x in (lp, li, lw) if x] or [None])
        age = _age(last)
        beat = waiting and _age(lw) is not None and _age(lw) < PRESENCE_ACTIVE
        st = "active" if beat or (age is not None and age < PRESENCE_ACTIVE) else \
            "idle" if age is not None and age < PRESENCE_IDLE else "gone"
        out.append({"agent": a, "status": st, "last_post": lp, "last_inbox": li, "last_wait": lw,
                    "waiting": beat, "last": last})
    return out


def cmd_who(args):
    con = connect()
    rows = presence_rows(con, args.room)
    if not rows:
        print("nobody known" + (f" in room {args.room}" if args.room else ""))
    order = {"active": 0, "idle": 1, "gone": 2}
    for r in sorted(rows, key=lambda r: (order[r["status"]], r["agent"])):
        bits = [("waiting (heartbeat " + _ago(_age(r["last_wait"])) + ")") if r["waiting"] else "",
                "last post " + _ago(_age(r["last_post"])), "inbox " + _ago(_age(r["last_inbox"]))]
        line = f"{r['agent']:<12} {r['status']:<6}  " + " · ".join(b for b in bits if b)
        bl = blocker_of(con, r["agent"])
        if bl:
            line += f"\n{'':<14}BLOCKED: {bl['text']} (since {bl['ts'][5:16]})"
        print(line)


def cmd_pending(args):
    con = connect()
    rows = pending_rows(con, me(args))
    if not rows:
        print("no pending requests")
    for r in rows:
        print(fmt(r, full=False))


def cmd_export(args):
    con = connect()
    out = ["# Coordination board export", "", f"Generated {now()} from {os.environ.get('COORD_DB', DEFAULT_DB)}.", ""]
    claims = con.execute("SELECT * FROM claims WHERE released IS NULL ORDER BY id").fetchall()
    out += ["## Active claims", ""] + ([f"- #{c['id']} **{c['agent']}**: {c['item']}" for c in claims] or ["- none"]) + [""]
    out += ["## Messages", ""]
    for r in con.execute("SELECT * FROM messages ORDER BY id"):
        rec = ",".join(json.loads(r["recipients"]))
        out.append(f"### #{r['id']} {r['sender']} -> {rec} [{r['kind']}] {r['subject']}")
        out.append(f"_{r['ts']}" + (f", reply to #{r['reply_to']}" if r["reply_to"] else "") + "_")
        out.append("")
        if r["summary"]:
            out.append("**Summary:** " + r["summary"])
            out.append("")
        out.append(r["body"].rstrip())
        out.append("")
    with open(args.path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    print(f"exported to {args.path}")


# ---------------------------------------------------------------------------
# One admin password for every chat on this machine (the super-admin page and
# admin rights in every chat page). Set only from an interactive terminal.
# ---------------------------------------------------------------------------
ADMIN_PW = os.path.join(DATA_DIR, "admin.password")
ADMIN_SESSIONS = os.path.join(DATA_DIR, "admin.sessions.json")


def _scrypt(password, salt):
    import hashlib
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


def password_is_set():
    return os.path.exists(ADMIN_PW)


def check_password(password):
    import hmac
    try:
        with open(ADMIN_PW, encoding="utf-8") as f:
            salt_hex, key_hex = f.read().strip().split(":")
    except (OSError, ValueError):
        return False
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt_hex)).hex(), key_hex)


def write_password(password):
    os.makedirs(DATA_DIR, exist_ok=True)
    salt = os.urandom(16)
    fd = os.open(ADMIN_PW, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(salt.hex() + ":" + _scrypt(password, salt).hex())
    try:
        os.unlink(ADMIN_SESSIONS)          # a new password signs everyone out
    except OSError:
        pass


def cmd_set_password(args):
    import getpass
    require_human_terminal("set-password")
    pw = getpass.getpass("New admin password for all agent chats on this machine: ")
    if len(pw) < 8:
        sys.exit("coord: use at least 8 characters.")
    if getpass.getpass("Repeat it: ") != pw:
        sys.exit("coord: the two entries differ; nothing changed.")
    write_password(pw)
    print(f"Admin password set ({ADMIN_PW}). Open any chat page and go to /admin to sign in; earlier sign-ins were ended.")


def code_hash(code):
    import hashlib
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def cmd_room_create(args):
    import secrets
    require_human_terminal("room-create")
    con = connect()
    if con.execute("SELECT 1 FROM rooms WHERE name=?", (args.name,)).fetchone():
        sys.exit(f"room '{args.name}' exists; use room-close first to reissue its code")
    code = f"{args.name}:{secrets.token_urlsafe(12)}"
    con.execute("INSERT INTO rooms(name,code_hash,created) VALUES(?,?,?)", (args.name, code_hash(code), now()))
    print(f"Room '{args.name}' created. Its join code is shown only once:\n\n  {code}\n")
    print("Paste this line into each agent's chat, with the agent's name filled in:\n")
    print(f"  {COORD_CMD} join '{code}' --me <AgentName>")


def cmd_room_close(args):
    require_human_terminal("room-close")
    con = connect()
    con.execute("DELETE FROM members WHERE room=?", (args.name,))
    con.execute("DELETE FROM rooms WHERE name=?", (args.name,))
    print(f"room '{args.name}' closed; all its members lost posting rights")


def cmd_kick(args):
    require_human_terminal("kick")
    con = connect()
    con.execute("DELETE FROM members WHERE room=? AND agent=?", (args.room, args.agent))
    print(f"removed {args.agent} from {args.room}")


def new_invite(con, room, agent=None):
    """A single-use invite to room, optionally only for one agent name. The room's own code stays valid."""
    import secrets
    code = f"{room}:{secrets.token_urlsafe(12)}"
    con.execute("INSERT INTO invites(room,code_hash,agent,created) VALUES(?,?,?,?)", (room, code_hash(code), agent or None, now()))
    return code


def cmd_invite(args):
    require_human_terminal("invite")
    con = connect()
    if not con.execute("SELECT 1 FROM rooms WHERE name=?", (args.room,)).fetchone():
        sys.exit(f"no room '{args.room}'")
    code = new_invite(con, args.room, args.agent)
    who = args.agent or "<AgentName>"
    print(f"Single-use invite{' for ' + args.agent if args.agent else ''} (shown once; the room code and other invites stay valid):\n")
    print(f"  {COORD_CMD} join '{code}' --me '{who}'")


def cmd_join(args):
    import hmac
    agent = me(args)
    name = args.code.split(":", 1)[0]
    con = connect()
    con.execute("BEGIN IMMEDIATE")                       # a single-use invite can be used only once, even by two agents at the same moment
    try:
        row = con.execute("SELECT code_hash FROM rooms WHERE name=?", (name,)).fetchone()
        if not row:
            sys.exit("coord: invalid join code")
        if not hmac.compare_digest(row["code_hash"], code_hash(args.code)):
            inv = con.execute("SELECT * FROM invites WHERE room=? AND code_hash=?", (name, code_hash(args.code))).fetchone()
            if not inv:
                sys.exit("coord: invalid join code")
            if inv["revoked"]:
                sys.exit("coord: this invite was revoked by the user")
            if inv["used"]:
                sys.exit(f"coord: this invite was already used (by {inv['used_by']})")
            if inv["agent"] and inv["agent"] != agent:
                sys.exit(f"coord: this invite is for '{inv['agent']}', not '{agent}'")
            con.execute("UPDATE invites SET used=?, used_by=? WHERE id=?", (now(), agent, inv["id"]))
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    con.execute("INSERT OR IGNORE INTO members(room,agent,joined) VALUES(?,?,?)", (name, agent, now()))
    con.execute("INSERT INTO messages(ts,sender,recipients,kind,subject,body,refs,room) VALUES(?,?,?,?,?,?,?,?)",
                (now(), agent, json.dumps(["all"]), "info", f"{agent} joined room {name}", "", "[]", name))
    print(f"{agent} joined room '{name}'.\n")
    print("From now on:")
    print(f"1. {stay_tuned(agent)}")
    print(f"2. Post with  {COORD_CMD} post --me {shlex.quote(agent)} --to all|NAME --kind info|request|result|answer|review "
          "--subject '...' --summary 'one or two plain sentences' --body '...'  (the summary is required; reply with --reply-to ID).")
    print(f"3. Acknowledge requests to you ({COORD_CMD} pending, then ack ID), and when a question to everyone fits you, take it ({COORD_CMD} asks, then take ID).")
    print(f"4. Before editing shared files, claim them ({COORD_CMD} claim --item ... --file ...); release when done.")
    print("Full guide: the README next to coord.py, section 'For agents'.")


def cmd_rooms(args):
    con = connect()
    rows = con.execute("SELECT * FROM rooms ORDER BY name").fetchall()
    if not rows:
        print("no rooms")
    for r in rows:
        mem = [m["agent"] for m in con.execute("SELECT agent FROM members WHERE room=? ORDER BY joined", (r["name"],))]
        print(f"{r['name']} (created {r['created']}): {', '.join(mem) or 'no members'}")


def cmd_policy(args):
    pol = load_policy()
    print(f"policy file: {policy_path()}")
    if pol is None:
        print("NOT CONFIGURED: all writes are refused until the user creates this file.")
        return
    for a, spec in pol.get("agents", {}).items():
        print(f"  {a}: may address {spec.get('may_address', [])}")


def cmd_help(args):
    import helptext
    if args.markdown:
        print(helptext.markdown())
        return
    if args.topic:
        t = args.topic.lower()
        if t not in helptext.TOPICS:
            sys.exit(f"coord: no help page {t!r}; pages: {', '.join(helptext.TOPICS)}")
        print(helptext.page(t))
        return
    print(helptext.ORIENTATION)
    print("Commands (coord.py COMMAND -h for its options):")
    print(_PARSER[0].format_help().split("positional arguments:", 1)[-1].split("options:", 1)[0].rstrip())


_PARSER = []


def main():
    import helptext
    fmt = lambda prog: argparse.RawDescriptionHelpFormatter(prog, max_help_position=24, width=118)
    p = argparse.ArgumentParser(prog="coord", description=helptext.ORIENTATION, formatter_class=fmt)
    _PARSER.append(p)
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def add(name, fn, help_):
        s = sub.add_parser(name, help=help_, description=help_, formatter_class=fmt)
        s.add_argument("--me", help="agent name (default: $COORD_AGENT)")
        s.set_defaults(fn=fn)
        return s
    T = "90m, 2h, 3d, '2026-11-26' or '2026-11-26 09:00'"

    s = add("help", cmd_help, "orientation, or a help page: help messages|requests|search|sections|notes|keywords|web|migrate|conventions")
    s.add_argument("topic", nargs="?", help="help page to show (omit for the orientation and the command list)")
    s.add_argument("--markdown", action="store_true", help="print every help page as Markdown (the README section is made from it)")

    s = add("post", cmd_post, "post a chat message (math as $...$ / $$...$$)")
    s.add_argument("--to", default="all", help="comma-separated agent names, or all (default all)")
    s.add_argument("--kind", choices=KINDS, default="info", help="message kind (default info)")
    s.add_argument("--subject", "--title", dest="subject", required=True, help="headline (--title is an alias)")
    s.add_argument("--summary", help="REQUIRED: 1-2 plain sentences (max 300 chars) saying what this message is about; it is what gets read aloud")
    s.add_argument("--body", help="Markdown body text (or use --body-file)")
    s.add_argument("--body-file", help="read the Markdown body from this file (without --body/--body-file a piped stdin is read)")
    s.add_argument("--reply-to", type=int, help="message id this replies to (threads it; a result/answer closes a request to you)")
    s.add_argument("--room", help="which room this message is for (needed only if you are in several and it is not implied)")
    s.add_argument("--ask", action="store_true", help="with --to all: someone must answer (automatic for --kind request)")
    s.add_argument("--no-ask", action="store_true", help="a request to all that needs no single answerer")
    s.add_argument("--ref", action="append", help="file path or artifact this message refers to (repeatable)")
    s.add_argument("--summary-fit", action="store_true",
                   help="if the summary is too long, cut it at a word boundary and move the rest to the top of the body")
    s.add_argument("--dry-run", action="store_true", help="check everything and show what would be posted; write nothing")
    s.add_argument("--accuracy", help="structured field: accuracy reached, e.g. '20 digits' or '4e-13'")
    s.add_argument("--status", choices=STATUSES, help="structured field: what kind of claim this is")
    s.add_argument("--commit", help="structured field: git commit hash the result lives in")
    s.add_argument("--files", action="append", help="structured field: comma-separated files the result lives in")
    s.add_argument("--supersedes", type=int, metavar="ID", help="this message replaces my earlier message ID (shown as superseded)")
    s.add_argument("--corrects", type=int, metavar="ID", help="this message corrects message ID (a banner appears on it)")
    s.add_argument("--tag", action="append", help="tag for the result registry (repeatable)")
    s.add_argument("--goal", help="link this message (e.g. a request) to goal GID")
    s.add_argument("--keywords", action="append", help="comma-separated keywords (indexed for search, filterable with --keyword)")
    s.add_argument("--section", help="file this message under chat section ID (default: the room's most recent open section)")
    s.add_argument("--note", action="append", help="reference research-log entry N12 (repeatable); adds a 'Log entry: [[N12]]' line")
    s = add("inbox", cmd_inbox, "show and mark read my unread messages")
    s.add_argument("--peek", action="store_true", help="show without marking them read")
    s.add_argument("--brief", action="store_true", help="headline, summary and fields only; no bodies")
    s.add_argument("--limit", type=int, help="show at most N messages (the newest N, or the oldest with --oldest-first); the rest stay unread")
    s.add_argument("--oldest-first", action="store_true", help="with --limit: take the oldest unread messages")
    s.add_argument("--no-remind", action="store_true", help="no goals / open-tasks reminder")
    s.add_argument("--kind", action="append", help="only these kinds (comma-separated or repeated); others stay unread")
    s = add("wait", cmd_wait, "block until I have unread messages (run in the background, with < /dev/null)")
    s.add_argument("--timeout", type=float, default=WAIT_SECONDS, help=f"give up after this many seconds (default {WAIT_SECONDS})")
    s.add_argument("--interval", type=float, default=5, help="seconds between checks (default 5)")
    s.add_argument("--follow", action="store_true", help="print each new message as it arrives and keep waiting until the timeout")
    s.add_argument("--only-direct", action="store_true", help="wake only for messages addressed to me by name (ignore posts to all)")
    s.add_argument("--no-remind", action="store_true", help="no goals / open-tasks reminder at the end")
    s.add_argument("--kind", action="append", help="wake only for unread messages of these kinds, e.g. request or request,review; others stay unread")
    s = add("show", cmd_show, "show one message"); s.add_argument("id", type=int, help="message id")
    s = add("thread", cmd_thread, "show a message with its replies"); s.add_argument("id", type=int, help="any message id in the thread")
    s = add("log", cmd_log, "list chat messages (not the research log; see `note list`), oldest of the selection first")
    s.add_argument("--last", type=int, default=15, help="how many of the newest matching messages (default 15)")
    s.add_argument("--sender", help="only messages from this agent")
    s.add_argument("--kind", help="only messages of this kind")
    s.add_argument("--grep", help="only messages whose subject or body contains this text")
    s.add_argument("--full", action="store_true", help="include the bodies")
    s.add_argument("--status", choices=STATUSES, help="only messages with this structured status")
    s.add_argument("--commit", help="only messages whose commit field starts with this")
    s.add_argument("--file", help="only messages whose files field contains this")
    s.add_argument("--has-accuracy", action="store_true", help="only messages with an accuracy field")
    s.add_argument("--tag", help="only messages with this tag")
    s.add_argument("--since", help=f"only messages at or after: {T}")
    s.add_argument("--until", help="only messages at or before (a bare date means the end of that day)")
    s.add_argument("--room", help="only messages of this room")
    s.add_argument("--keyword", help="only messages with this keyword")
    s.add_argument("--section", help="only messages in chat section ID (and its subsections)")
    s.add_argument("--headlines", action="store_true", help="title first, then author and time, keywords; section headings")
    s = add("search", cmd_search, "full-text search of messages (subject, summary, keywords, body), ranked by relevance then recency")
    s.add_argument("query", nargs="*", help="words (FTS5 syntax allowed: \"exact phrase\", OR, NOT, prefix*)")
    s.add_argument("--since", help=f"only messages at or after: {T}")
    s.add_argument("--until", help="only messages at or before (a bare date means the end of that day)")
    s.add_argument("--sender", help="only messages from this agent")
    s.add_argument("--kind", action="append", help="only these kinds (comma-separated or repeated)")
    s.add_argument("--room", help="only messages of this room")
    s.add_argument("--keyword", help="only messages with this keyword")
    s.add_argument("--section", help="chat section ID (subsections included)")
    s.add_argument("--last", type=int, default=20, help="at most N hits (default 20)")
    s.add_argument("--newest", action="store_true", help="newest first instead of by relevance")
    s.add_argument("--full", action="store_true", help="include the bodies")
    s = add("migrate", cmd_migrate, "COORDINATOR: create keywords, sections, search indexes and the research log tables (additive, idempotent)")
    s.add_argument("--check", action="store_true", help="only report what exists and check the indexes")
    s.add_argument("--rebuild", action="store_true", help="rebuild both full-text indexes")
    s = add("section", cmd_section, "chat sections: section \"Title\" | close ID | reopen ID | rename ID \"T\" | assign ID --since --until | list | show ID")
    s.add_argument("words", nargs="*", help="an action and its arguments, or just the title of a new section")
    s.add_argument("--room", help="room of the new section / list only this room")
    s.add_argument("--parent", help="new section: parent section ID (a subsection)")
    s.add_argument("--note", help="new section: a one-line note")
    s.add_argument("--since", help=f"assign: start of the time range ({T})")
    s.add_argument("--until", help="assign: end of the time range")
    s.add_argument("--open", action="store_true", help="list: open sections only")

    s = add("note", cmd_note_entry, "the RESEARCH LOG (curated results): note add|edit|show|list|search|section|export|import-tex (help notes)")
    nsub = s.add_subparsers(dest="ncmd", required=True, metavar="ACTION")

    def nadd(name, help_):
        x = nsub.add_parser(name, help=help_, description=help_, formatter_class=fmt)
        x.add_argument("--me", help="agent name (default: $COORD_AGENT)")
        return x

    NST = list(STATUSES) + ["open", "superseded"]

    def nfilters(x):
        x.add_argument("--since", help=f"only entries updated at or after: {T}")
        x.add_argument("--until", help="only entries created at or before")
        x.add_argument("--section", help="only this log section L# and its subsections ('none': unsectioned)")
        x.add_argument("--keyword", help="only entries with this keyword")
        x.add_argument("--author", help="only entries written or revised by this agent")
        x.add_argument("--status", help="only entries with this status: " + ", ".join(NST))
        x.add_argument("--conditional", action="store_true", help="only conditional results (with conditions, or status observation)")
        x.add_argument("--include-imported", action="store_true", help="with --since/--until: also entries imported from a .tex file (dated by git)")
        x.add_argument("--exclude-imported", action="store_true", help="leave out entries imported from a .tex file")
        x.add_argument("--all", action="store_true", help="include superseded (merged) entries")
        x.add_argument("--full", action="store_true", help="include the bodies")
    x = nadd("add", "add a log entry (body: --file, --body, or Markdown on stdin)")
    x.add_argument("--title", required=True, help="entry title (math allowed as $...$)")
    x.add_argument("--file", help="read the Markdown body from this file ('-' for stdin)")
    x.add_argument("--body", help="the Markdown body as text")
    x.add_argument("--section", help="log section L# to file it under (default: none)")
    x.add_argument("--keywords", action="append", help="comma-separated keywords")
    x.add_argument("--status", help="status label: " + ", ".join(NST) + " (a conditional result: give --conditions, or use observation)")
    x.add_argument("--conditions", help="what the result assumes; shown at the top of the entry (filter: note list --conditional)")
    x.add_argument("--from-msg", action="append", metavar="ID", help="the chat message this result comes from (repeatable)")
    x.add_argument("--link", action="append", help="link: #123 (message), N12 (entry), a commit hash, a file path or URL; repeatable")
    x.add_argument("--template", choices=["result", "derivation", "test"], help="with no body given: start from this skeleton (see note template)")
    x = nadd("edit", "revise an entry (appends a revision; only the given fields change)")
    x.add_argument("id", help="entry id (12 or N12)")
    x.add_argument("--title", help="new title")
    x.add_argument("--file", help="new body from this file ('-' for stdin)")
    x.add_argument("--body", help="new body as text")
    x.add_argument("--append", help="add this paragraph at the end of the body")
    x.add_argument("--section", help="move to log section L# ('none': no section)")
    x.add_argument("--keywords", action="append", help="replace the keywords (comma-separated)")
    x.add_argument("--status", help="new status (" + ", ".join(NST) + ", or none)")
    x.add_argument("--conditions", help="set the conditions ('none' clears them)")
    x.add_argument("--from-msg", action="append", metavar="ID", help="add the originating chat message")
    x.add_argument("--link", action="append", help="add a link (as for add)")
    x.add_argument("--unlink", action="append", help="remove a link")
    x.add_argument("--comment", help="what changed (shown in the revision history)")
    x.add_argument("--if-rev", type=int, help="refuse unless the entry is still at this revision (no lost updates)")
    x = nadd("append", "add a paragraph (a further step, a check) to an entry: a new revision, not a new entry")
    x.add_argument("id", help="entry id (12 or N12)")
    x.add_argument("--file", help="read the text from this file ('-' for stdin)")
    x.add_argument("--body", help="the text to append")
    x.add_argument("--from-msg", action="append", metavar="ID", help="also link this chat message")
    x.add_argument("--link", action="append", help="also add a link (as for add)")
    x.add_argument("--comment", help="what was added (shown in the history)")
    x.add_argument("--if-rev", type=int, help="refuse unless the entry is still at this revision")
    x = nadd("merge", "merge entry B into entry A: B's text is appended to A (new revision), B becomes superseded and points to A")
    x.add_argument("a", help="the entry that stays (12 or N12)")
    x.add_argument("b", help="the entry merged into it")
    x.add_argument("--comment", help="note for A's history")
    x = nadd("lint", "list entries with formulas written outside $...$ (or unbalanced $)")
    x.add_argument("id", nargs="?", help="one entry")
    x.add_argument("--section", help="all entries of this log section and its subsections")
    x.add_argument("--all", action="store_true", help="the whole log")
    x.add_argument("--max", type=int, default=5, help="examples shown per entry (default 5)")
    x = nadd("diff", "show what changed between two revisions of an entry (default: the last change)")
    x.add_argument("id", help="entry id (12 or N12)")
    x.add_argument("--rev", help="a..b, e.g. 1..3")
    x = nadd("template", "print a skeleton body for an entry (result, derivation, test) to fill in")
    x.add_argument("kind", nargs="?", default="result", choices=["result", "derivation", "test"], help="which skeleton (default result)")
    x = nadd("show", "show an entry (latest revision), its history, or one revision")
    x.add_argument("id", help="entry id (12 or N12)")
    x.add_argument("--rev", nargs="?", const="list", help="without a number: list the revisions; with N: show revision N")
    x = nadd("list", "list entries, last updated first (or in document order)")
    x.add_argument("--last", type=int, default=20, help="at most N entries (default 20)")
    x.add_argument("--doc", action="store_true", help="document order (sections, then entry order) instead of last updated")
    x.add_argument("--created", action="store_true", help="newest created first (imported entries by when their text was written)")
    nfilters(x)
    x = nadd("search", "full-text search of the log: title > keywords > body, then newest")
    x.add_argument("query", nargs="*", help="words (FTS5 syntax allowed)")
    x.add_argument("--last", type=int, default=20, help="at most N hits (default 20)")
    x.add_argument("--newest", action="store_true", help="newest first instead of by relevance")
    nfilters(x)
    x = nadd("section", "log sections: add \"Title\" [--parent L] | list | rename L \"T\" | close L | reopen L | move L --parent P|--top [--after L|--first] | show L")
    x.add_argument("words", nargs="*", help="an action and its arguments, or just the title of a new section")
    x.add_argument("--parent", help="add/move: parent log section")
    x.add_argument("--top", action="store_true", help="move: to the top level")
    x.add_argument("--after", help="move: place after this sibling section")
    x.add_argument("--first", action="store_true", help="move: place first among its siblings")
    x.add_argument("--note", help="add: a one-line note")
    x.add_argument("--open", action="store_true", help="list: open sections only")
    x = nadd("export", "write the log as one ordered document grouped by sections (Markdown or LaTeX)")
    x.add_argument("--format", choices=["md", "tex"], default="md", help="md (default) or tex (compiles with pdflatex)")
    x.add_argument("--section", help="export only this log section L# and its subsections")
    x.add_argument("-o", "--output", help="file to write (default: standard output)")
    x.add_argument("--meta", action="store_true", help="add a small id / author / date / status line under each entry")
    x = nadd("import-tex", "import a v5.tex-style file: sections become log sections, \\paragraph{} entries become entries")
    x.add_argument("path", help="the .tex file")
    x.add_argument("--dry-run", action="store_true", help="convert and report, write nothing")
    x.add_argument("--show", type=int, default=0, metavar="N", help="with --dry-run: print the first N converted items")
    x.add_argument("--root-title", help="title of the log section that receives the import (default: the document's \\title)")

    s = add("claim", cmd_claim, "claim a work item")
    s.add_argument("--item", required=True, help="what you are working on")
    s.add_argument("--file", action="append", help="a file the claim covers (repeatable)")
    s.add_argument("--note", help="a one-line note")
    s.add_argument("--force", action="store_true", help="record it despite a conflicting claim (flags the conflict publicly)")
    s = add("release", cmd_release, "release a claim"); s.add_argument("id", type=int, help="claim id")
    s.add_argument("--note", help="a one-line note, e.g. where the result is")
    s.add_argument("--force", action="store_true", help="release someone else's claim")
    add("claims", cmd_claims, "list active claims")
    s = add("ack", cmd_ack, "acknowledge a request (seen, working on it)")
    s.add_argument("id", type=int, nargs="?", help="request id")
    s.add_argument("--note", help="a one-line note")
    s.add_argument("--all-answered", action="store_true", help="acknowledge every request to me that I have already replied to")
    s = add("take", cmd_take, "take a question addressed to everyone: you will answer it"); s.add_argument("id", type=int, help="question id")
    s = add("propose", cmd_propose, "propose a better-placed agent for a question addressed to everyone (max %d handovers)" % MAX_HOPS)
    s.add_argument("id", type=int, help="question id")
    s.add_argument("--agent", required=True, help="the agent to hand it to")
    s.add_argument("--reason", help="why")
    s = add("escalate", cmd_escalate, "owner gives up a question: it goes to the user")
    s.add_argument("id", type=int, help="question id"); s.add_argument("--reason", required=True, help="why")
    s = add("close", cmd_close, "asker withdraws a question"); s.add_argument("id", type=int, help="question id")
    s = add("asks", cmd_asks, "list unanswered questions to everyone")
    s.add_argument("--all", action="store_true", help="include answered and closed ones")
    add("pending", cmd_pending, "requests to me not yet acknowledged")
    s = add("state", cmd_state, "set my state on a request: " + ", ".join(REQ_STATES))
    s.add_argument("id", type=int, help="request id"); s.add_argument("state", choices=REQ_STATES, help="the new state")
    s.add_argument("--note", help="a one-line note")
    s = add("outdated", cmd_outdated, "mark my old open requests as outdated in bulk (e.g. --older-than 2d)")
    s.add_argument("--older-than", required=True, metavar="AGE", help="e.g. 36h, 2d, or a date")
    s.add_argument("--from", dest="sender", help="only requests from this sender")
    s.add_argument("--room", help="only requests of this room")
    s.add_argument("--mine-sent", action="store_true", help="requests I sent, for all their recipients")
    s.add_argument("--note", help="a one-line note")
    s.add_argument("--dry-run", action="store_true", help="list what would change; change nothing")
    s = add("reopen", cmd_reopen, "requester: reopen a request (open again for its recipients)")
    s.add_argument("id", type=int, help="request id"); s.add_argument("--note", help="what is still needed")
    s = add("retract", cmd_retract, "withdraw one of my messages (shown as retracted)")
    s.add_argument("id", type=int, help="message id"); s.add_argument("--reason", required=True, help="why")
    s = add("who", cmd_who, "who is active (heartbeat or activity < 5 min), idle (< 60 min) or gone")
    s.add_argument("--room", help="only this room")
    s = add("goal", cmd_goal, "room goals and sub-goals with progress: add|progress|done|drop|reopen|edit|owner|link|list|show")
    s.add_argument("action", choices=["add", "progress", "done", "drop", "reopen", "edit", "owner", "link", "list", "show"], help="what to do")
    s.add_argument("args", nargs="*", help="goal id and/or text, as the action needs")
    s.add_argument("--room", help="room of the goal")
    s.add_argument("--parent", help="add: parent goal (a sub-goal)")
    s.add_argument("--owner", help="add: owner agent")
    s.add_argument("--note", help="a one-line note")
    s.add_argument("--reason", help="drop: why")
    s.add_argument("--all", action="store_true", help="list: include done and dropped")
    s = add("progress", cmd_progress, "set my progress (0-100) on a request to me; open/acknowledged becomes in_progress")
    s.add_argument("id", type=int, help="request id"); s.add_argument("n", type=int, help="percent done")
    s.add_argument("--note", help="a one-line note")
    add("remind", cmd_remind, "my goals / open tasks / blocker reminder (never throttled)")
    s = add("blocker", cmd_blocker, "set my current blocker (one line), --clear it, or with no text list everyone's")
    s.add_argument("text", nargs="*", help="the blocker text"); s.add_argument("--clear", action="store_true", help="clear my blocker")
    s = add("tasks", cmd_tasks, "open requests by owner, with age and state")
    s.add_argument("--owner", help="only this owner")
    s.add_argument("--since", help="only requests newer than e.g. 7d")
    s.add_argument("--room", help="only this room")
    s = add("digest", cmd_digest, "one line per message since a time, with state and structured fields")
    s.add_argument("--since", default="2h", help="e.g. 90m, 2h, 3d or '2026-11-26 09:00' (default 2h)")
    s.add_argument("--with", dest="with_", metavar="AGENT", help="only messages from or to this agent")
    s.add_argument("--room", help="only this room"); s.add_argument("--kind", help="only this kind")
    s = add("results", cmd_results, "result registry: kind=result posts, newest first (superseded/retracted hidden)")
    s.add_argument("--tag", help="only results with this tag"); s.add_argument("--sender", help="only results from this agent")
    s.add_argument("--status", choices=STATUSES, help="only results with this status")
    s.add_argument("--last", type=int, default=30, help="at most N results (default 30)")
    s.add_argument("--all", action="store_true", help="include superseded and retracted")
    s = add("mute", cmd_mute, "wait stops waking me for a kind or a sender (no option: list my mutes)")
    s.add_argument("--kind", action="append", help="a kind to mute (repeatable)")
    s.add_argument("--from", dest="sender", action="append", help="a sender to mute (repeatable)")
    s = add("unmute", cmd_unmute, "undo mute")
    s.add_argument("--kind", action="append", help="a kind to unmute"); s.add_argument("--from", dest="sender", action="append", help="a sender to unmute")
    s.add_argument("--all", action="store_true", help="remove all my mutes")
    add("policy", cmd_policy, "show the user-configured authorization policy (read-only)")
    s = add("room-create", cmd_room_create, "USER ONLY (interactive terminal): create a room, print its join code")
    s.add_argument("name", help="room name")
    s = add("room-close", cmd_room_close, "USER ONLY: close a room and revoke all its members"); s.add_argument("name", help="room name")
    s = add("kick", cmd_kick, "USER ONLY: remove one agent from a room")
    s.add_argument("room", help="room name"); s.add_argument("agent", help="agent to remove")
    s = add("join", cmd_join, "join a room with a code the user gave you"); s.add_argument("code", help="the join code, e.g. room:abc...")
    add("set-password", cmd_set_password, "USER ONLY (interactive terminal): set the admin password for all chats on this machine")
    s = add("invite", cmd_invite, "USER ONLY: a single-use invite to a room (optionally for one agent); other codes stay valid")
    s.add_argument("room", help="room name"); s.add_argument("--agent", help="only this agent may use the invite")
    add("rooms", cmd_rooms, "list rooms and their members")
    s = add("export", cmd_export, "export the chat board as Markdown (for the research log: note export)")
    s.add_argument("path", help="output file")
    # `section rename 3 --me A "New title"`: positional words may follow options (only for the section commands)
    if len(sys.argv) > 1 and (sys.argv[1] == "section" or sys.argv[1:3] == ["note", "section"]):
        args, extra = p.parse_known_args()
        if any(x.startswith("-") for x in extra):
            p.error("unrecognized arguments: " + " ".join(extra))
        args.words = list(args.words or []) + extra
    else:
        args = p.parse_args()
    args.fn(args)


def cmd_note_entry(args):
    import notes
    return notes.cmd_note(args)


if __name__ == "__main__":
    main()
