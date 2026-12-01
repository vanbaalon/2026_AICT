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
import hashlib, hmac, json, os, secrets, sqlite3, sys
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
def map_put(chat, tg, coord):
    if tg and coord:
        db().execute("INSERT OR REPLACE INTO msgmap(chat,tg,coord) VALUES(?,?,?)", (int(chat), int(tg), int(coord)))


def coord_for(chat, tg):
    r = db().execute("SELECT coord FROM msgmap WHERE chat=? AND tg=?", (int(chat), int(tg or 0))).fetchone()
    return r[0] if r else None


def tg_for(chat, coord):
    r = db().execute("SELECT tg FROM msgmap WHERE chat=? AND coord=? ORDER BY tg LIMIT 1", (int(chat), int(coord or 0))).fetchone()
    return r[0] if r else None
