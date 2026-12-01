"""Who may do what: invited agents and their modes, invites, and the approval queue.

Kept in aict.sqlite next to config.json (the user's config directory, never a
repository). SQLite, so the running bridge and the terminal commands can both
write to it safely.

Modes, chosen by the human who owns the machine:
  agent post mode   auto     the agent's posts go to Telegram at once
                    confirm  each post waits until the owner approves it
                    off      nothing from this agent leaves the machine
  inbound mode      auto     Telegram messages from allowed people reach the agents at once
  (config key       confirm  each one waits for the owner's approval
   "inbound")
"""
import hashlib, hmac, json, os, secrets, sqlite3, sys, time
from datetime import datetime, timezone

from . import config as C

POST_MODES = ("auto", "confirm", "off")
SCHEMA = """
CREATE TABLE IF NOT EXISTS agents(name TEXT PRIMARY KEY, post_mode TEXT NOT NULL, joined TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS invites(hash TEXT PRIMARY KEY, agent TEXT, post_mode TEXT NOT NULL, created TEXT NOT NULL,
  used TEXT, used_by TEXT);
CREATE TABLE IF NOT EXISTS pending(id INTEGER PRIMARY KEY AUTOINCREMENT, direction TEXT NOT NULL, payload TEXT NOT NULL,
  created TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', decided TEXT, tg_msg INTEGER);
CREATE TABLE IF NOT EXISTS msgmap(chat INTEGER NOT NULL, tg INTEGER NOT NULL, coord INTEGER NOT NULL, PRIMARY KEY(chat,tg));
CREATE INDEX IF NOT EXISTS msgmap_coord ON msgmap(chat, coord);
CREATE TABLE IF NOT EXISTS topics(chat INTEGER NOT NULL, thread INTEGER NOT NULL, section INTEGER NOT NULL, name TEXT NOT NULL,
  closed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(chat, thread));
CREATE TABLE IF NOT EXISTS busmap(machine TEXT NOT NULL, remote INTEGER NOT NULL, local INTEGER NOT NULL, hops INTEGER NOT NULL,
  sender TEXT NOT NULL, ts REAL NOT NULL, PRIMARY KEY(machine, remote));
CREATE INDEX IF NOT EXISTS busmap_local ON busmap(local);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


_CON = {}


def db():
    path = os.path.join(os.path.dirname(C.config_path()), "aict.sqlite")
    if path in _CON:
        return _CON[path]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    _CON[path] = con
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    if "thread" not in {r["name"] for r in con.execute("PRAGMA table_info(msgmap)")}:   # v0.1 databases
        con.execute("ALTER TABLE msgmap ADD COLUMN thread INTEGER")
    return con


def close():
    for c in _CON.values():
        c.close()
    _CON.clear()


def require_human(what):
    """Administration is for the human: refuse unless run in an interactive terminal (agents' shells are not)."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit(f"aict: '{what}' must be run by the human owner in an interactive terminal, not by an agent.")


def _h(token):
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------- agents and invites
def new_invite(agent, post_mode):
    tok = secrets.token_urlsafe(12)
    db().execute("INSERT INTO invites(hash,agent,post_mode,created) VALUES(?,?,?,?)", (_h(tok), agent, post_mode, now()))
    return tok


def redeem(tok, agent):
    con = db()
    con.execute("BEGIN IMMEDIATE")
    try:
        row = con.execute("SELECT * FROM invites WHERE hash=?", (_h(tok),)).fetchone()
        if not row or not hmac.compare_digest(row["hash"], _h(tok)):
            sys.exit("aict: invalid invite code")
        if row["used"]:
            sys.exit(f"aict: this invite was already used (by {row['used_by']})")
        if row["agent"] and row["agent"] != agent:
            sys.exit(f"aict: this invite is for '{row['agent']}', not '{agent}'")
        con.execute("UPDATE invites SET used=?, used_by=? WHERE hash=?", (now(), agent, row["hash"]))
        con.execute("INSERT OR REPLACE INTO agents(name,post_mode,joined) VALUES(?,?,?)", (agent, row["post_mode"], now()))
        con.execute("COMMIT")
        return row["post_mode"]
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise


def agents():
    return {r["name"]: r["post_mode"] for r in db().execute("SELECT * FROM agents ORDER BY joined")}


def set_mode(agent, mode):
    n = db().execute("UPDATE agents SET post_mode=? WHERE name=?", (mode, agent)).rowcount
    if not n:
        sys.exit(f"aict: no invited agent '{agent}' (see `aict agents`)")


def remove(agent):
    db().execute("DELETE FROM agents WHERE name=?", (agent,))


# ---------------------------------------------------------------- approval queue
def enqueue(direction, payload):
    cur = db().execute("INSERT INTO pending(direction,payload,created) VALUES(?,?,?)",
                       (direction, json.dumps(payload, ensure_ascii=False), now()))
    return cur.lastrowid


def set_tg_msg(pid, tg_msg):
    db().execute("UPDATE pending SET tg_msg=? WHERE id=?", (tg_msg, pid))


def decide(pid, status):
    """status: approved | rejected. Only a pending item can be decided. Returns the row or None."""
    con = db()
    n = con.execute("UPDATE pending SET status=?, decided=? WHERE id=? AND status='pending'", (status, now(), pid)).rowcount
    return con.execute("SELECT * FROM pending WHERE id=?", (pid,)).fetchone() if n else None


def items(status="pending"):
    return [dict(r, payload=json.loads(r["payload"]))
            for r in db().execute("SELECT * FROM pending WHERE status=? ORDER BY id", (status,))]


def mark_done(pid):
    db().execute("UPDATE pending SET status='done' WHERE id=?", (pid,))


# ---------------------------------------------------------------- threads: coord message id <-> Telegram message id
def map_put(chat, tg, coord, thread=None):
    if tg and coord:
        db().execute("INSERT OR REPLACE INTO msgmap(chat,tg,coord,thread) VALUES(?,?,?,?)",
                     (int(chat), int(tg), int(coord), thread))


def coord_for(chat, tg):
    r = db().execute("SELECT coord FROM msgmap WHERE chat=? AND tg=?", (int(chat), int(tg or 0))).fetchone()
    return r[0] if r else None


def tg_for(chat, coord):
    r = db().execute("SELECT tg FROM msgmap WHERE chat=? AND coord=? ORDER BY tg LIMIT 1", (int(chat), int(coord or 0))).fetchone()
    return r[0] if r else None


def tg_and_thread_for(chat, coord):
    r = db().execute("SELECT tg, thread FROM msgmap WHERE chat=? AND coord=? ORDER BY tg LIMIT 1",
                     (int(chat), int(coord or 0))).fetchone()
    return (r[0], r[1]) if r else (None, None)


def thread_of_tg(chat, tg):
    r = db().execute("SELECT thread FROM msgmap WHERE chat=? AND tg=?", (int(chat), int(tg or 0))).fetchone()
    return r[0] if r else None


# ---------------------------------------------------------------- forum topics <-> coord sections
def topic_for_section(chat, section):
    return db().execute("SELECT * FROM topics WHERE chat=? AND section=?", (int(chat), section)).fetchone()


def topic(chat, thread):
    return db().execute("SELECT * FROM topics WHERE chat=? AND thread=?", (int(chat), int(thread))).fetchone()


def topic_put(chat, thread, section, name, closed=0):
    db().execute("INSERT OR REPLACE INTO topics(chat,thread,section,name,closed) VALUES(?,?,?,?,?)",
                 (int(chat), int(thread), int(section), name, int(closed)))


def topic_set_closed(chat, thread, closed):
    db().execute("UPDATE topics SET closed=? WHERE chat=? AND thread=?", (int(closed), int(chat), int(thread)))


def topics(chat):
    return db().execute("SELECT * FROM topics WHERE chat=?", (int(chat),)).fetchall()


# ---------------------------------------------------------------- bus bookkeeping
def bus_seen(machine, remote):
    return db().execute("SELECT * FROM busmap WHERE machine=? AND remote=?", (machine, int(remote))).fetchone()


def bus_put(machine, remote, local, hops, sender, ts):
    db().execute("INSERT OR REPLACE INTO busmap(machine,remote,local,hops,sender,ts) VALUES(?,?,?,?,?,?)",
                 (machine, int(remote), int(local), int(hops), sender, ts))


def bus_origin(local):
    """For a local coord id that was imported from the bus: (machine, remote id, hops); else None."""
    return db().execute("SELECT machine, remote, hops FROM busmap WHERE local=?", (int(local or 0),)).fetchone()


def bus_recent(sender, since_ts):
    return db().execute("SELECT COUNT(*) FROM busmap WHERE sender=? AND ts>=?", (sender, since_ts)).fetchone()[0]


# ---------------------------------------------------------------- small persistent values
def kv_get(k, default=None):
    r = db().execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def kv_set(k, v):
    db().execute("INSERT OR REPLACE INTO kv(k,v) VALUES(?,?)", (k, json.dumps(v)))


# ---------------------------------------------------------------- time-limited grants ("trust Paul for 1 h")
def grant(key, seconds):
    g = {k: v for k, v in kv_get("grants", {}).items() if v > time.time()}
    g[key] = time.time() + seconds
    kv_set("grants", g)


def granted(key):
    return kv_get("grants", {}).get(key, 0) > time.time()


def grants():
    """Active grants: {key: seconds left}."""
    now = time.time()
    return {k: v - now for k, v in kv_get("grants", {}).items() if v > now}


def parse_duration(text):
    """'30m', '1h', '2 h', '1d', '90' (minutes) -> seconds, or None."""
    import re
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([mhd]?)\w*\s*", text or "")
    if not m:
        return None
    n, unit = float(m.group(1)), m.group(2) or "m"
    return int(n * {"m": 60, "h": 3600, "d": 86400}[unit])


def human(seconds):
    return f"{int(seconds // 3600)} h {int(seconds % 3600 // 60)} min" if seconds >= 3600 else f"{max(1, int(seconds // 60))} min"
