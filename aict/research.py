"""What a research chat needs beyond relaying (0.9.0):

 - folded answers      short answer first, the derivation in a collapsed quote
 - result cards        ```result blocks: stored, filed in the repo, and compared across agents
 - open questions      ❓ on a message (or /q) puts it on one pinned list; ✅ or /done closes it
 - catch-up            /catchup in the private chat: what you missed, then your agent's fuller summary
 - reaction feedback   reactions on an agent's post reach that agent as one quiet note, not as posts
 - versions            every bridge says its aict version on the bus; /version; a nudge when you are behind
"""
import html, json, math, os, re, time
from datetime import datetime

from . import access as A
from .telegram import TelegramError

# ================================================================ folded answers
DETAILS = re.compile(r"^[ \t]*(?:-{3,}\s*details?\s*-{3,}|<!--\s*details?\s*-->|:::\s*details?)[ \t]*$", re.I | re.M)


def split_details(body, fold_chars=1500):
    """(short, details). An explicit `---details---` line splits; otherwise a long body folds after its first paragraph."""
    body = (body or "").strip()
    m = DETAILS.search(body)
    if m:
        return body[:m.start()].strip(), body[m.end():].strip()
    if fold_chars and len(body) > fold_chars:
        paras = re.split(r"\n\s*\n", body, maxsplit=1)
        if len(paras) == 2 and len(paras[0]) <= fold_chars and len(paras[1]) > 300 and "$$" not in paras[0][-3:]:
            return paras[0].strip(), paras[1].strip()
    return body, ""


def strip_marker(body):
    return DETAILS.sub("", body or "")


_BLOCK = re.compile(r"```[\s\S]*?```|\$\$[\s\S]+?\$\$")
_INLINE = re.compile(r"(\$[^$\n]+?\$|`[^`\n]+`)")


def _inline(text):
    out = []
    for part in _INLINE.split(text):
        if part.startswith("$") and part.endswith("$") and len(part) > 2:
            out.append(f"<tg-math>{html.escape(part[1:-1], quote=False)}</tg-math>")
        elif part.startswith("`") and part.endswith("`") and len(part) > 2:
            out.append(f"<code>{html.escape(part[1:-1], quote=False)}</code>")
        else:
            s = html.escape(part, quote=False)
            s = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', s)
            s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
            s = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", s)
            out.append(s)
    return "".join(out)


def md_to_html(md):
    """The agents' Markdown + LaTeX as rich-message HTML (paragraphs, math, code, bold/italic, links)."""
    blocks, out = [], []

    def hold(m):
        blocks.append(m.group(0))
        return f"\n\n\x00{len(blocks) - 1}\x00\n\n"

    md = _BLOCK.sub(hold, md or "")
    for para in re.split(r"\n\s*\n", md):
        para = para.strip()
        if not para:
            continue
        b = re.fullmatch(r"\x00(\d+)\x00", para)
        if b:
            raw = blocks[int(b.group(1))]
            if raw.startswith("$$"):
                out.append(f"<tg-math-block>{html.escape(raw[2:-2].strip(), quote=False)}</tg-math-block>")
            else:
                code = raw[3:-3].split("\n", 1)
                out.append(f"<pre><code>{html.escape(code[1] if len(code) == 2 else code[0], quote=False)}</code></pre>")
        else:
            out.append(f"<p>{_inline(para)}</p>")
    return "".join(out)


def folded_html(head_md, short, details):
    """Header lines (Markdown-ish), the short answer, then the details in an expandable quote."""
    return (md_to_html(head_md) + md_to_html(short)
            + (f"<blockquote expandable>{md_to_html(details)}</blockquote>" if details else ""))


# ================================================================ result cards
RESULT = re.compile(r"```result[ \t]*\n([\s\S]*?)```")


def parse_result(body):
    """{quantity, state, value, precision, method, ...} from a ```result block, or None."""
    m = RESULT.search(body or "")
    if not m:
        return None
    d = {}
    for line in m.group(1).splitlines():
        k, sep, v = line.partition(":")
        if sep and k.strip():
            d[k.strip().lower()] = v.strip()
    return d if d.get("quantity") and d.get("value") else None


def number(text):
    """'-0.1120843 - 0.0102 i', '1.2*^-3', '3.1e-5 ± 1e-9' -> complex, or None."""
    s = (text or "").split("±")[0].split("+/-")[0]
    s = s.replace("×10^", "e").replace("*^", "e").replace("·10^", "e").replace(" ", "").replace("I", "j").replace("i", "j")
    s = re.sub(r"\(\d+\)$", "", s)
    if s.endswith("*j"):
        s = s[:-2] + "j"
    try:
        return complex(s)
    except ValueError:
        try:
            return complex(float(s))
        except ValueError:
            return None


def precision(text):
    try:
        return abs(float((text or "").replace("*^", "e").replace("×10^", "e").strip()))
    except ValueError:
        return None


def result_key(d):
    from .bridge import slug
    return slug(d.get("quantity")) + ("." + slug(d.get("state")) if d.get("state") else "")


def compare(a, b):
    """(agree: bool|None, words). a, b are stored result dicts."""
    x, y = number(a.get("value")), number(b.get("value"))
    if x is None or y is None:
        return None, "values not comparable as numbers"
    diff = abs(x - y)
    pa, pb = precision(a.get("precision")), precision(b.get("precision"))
    tol = max([p for p in (pa, pb) if p] or [0])
    scale = max(abs(x), abs(y), 1e-300)
    digits = f"{-math.log10(diff / scale):.0f} digits" if diff > 0 else "all digits"
    if tol:
        ok = diff <= 3 * tol
        return ok, f"|Δ| = {diff:.1e} (stated precision {tol:.0e}; {digits})"
    ok = diff / scale < 1e-8
    return ok, f"|Δ| = {diff:.1e}, agree to {digits} (no precision stated)"


class Research:
    def __init__(self, br):
        self.br = br

    @property
    def cfg(self):
        return self.br.cfg

    # ------------------------------------------------------------ results
    def note_result(self, msg, who, tg=None, machine=None, remote=None, verdict=True):
        """Store a result; when `verdict`, compare it with other authors' results of the same quantity and post that."""
        d = parse_result(msg.get("body"))
        if not d:
            return None
        rec = dict(d, key=result_key(d), who=who, id=msg.get("id"), tg=tg, machine=machine or self.cfg.get("machine"),
                   remote=remote, subject=msg.get("subject"), t=time.time())
        allr = A.kv_get("results", [])
        others = [r for r in allr if r["key"] == rec["key"] and r["who"] != who]
        allr = [r for r in allr if not (r["who"] == who and r["key"] == rec["key"])] + [rec]
        A.kv_set("results", allr[-500:])
        self.file_result(rec)
        if not verdict or not others:
            return rec
        lines, bad = [], False
        for o in others[-3:]:
            ok, words = compare(rec, o)
            mark = "✅ agrees with" if ok else ("⚠️ DISAGREES with" if ok is False else "• compared with")
            bad = bad or ok is False
            lines.append(f"{mark} {o['who']}" + (f" ({o['method']})" if o.get("method") else "") + f": {words}")
        text = f"{d['quantity']}" + (f" [{d['state']}]" if d.get("state") else "") + "\n" + "\n".join(lines)
        if tg and self.br.bot:
            try:
                self.br.bot.send(self.br.chat, text, reply_to=tg, thread=A.thread_of_tg(self.br.chat, tg))
            except TelegramError as e:
                self.br.log(f"result verdict not sent: {e}")
        from .bridge import post_to_coord
        to = msg.get("sender") if bad and msg.get("sender") in A.agents() else self.cfg["bridge_agent"]
        try:
            post_to_coord(self.cfg, "results", text, to=to, reply_to=msg.get("id"), kind="review" if bad else "info",
                          subject=f"[results] {d['quantity'][:60]}: " + ("DISAGREE" if bad else "cross-check"),
                          summary="Automatic comparison of results for the same quantity from different agents.")
        except RuntimeError as e:
            self.br.log(f"result verdict -> coord: {e}")
        return rec

    def file_result(self, rec):
        """Own results also go to the research repo as results/<quantity>/<owner>-<agent>-<id>.json."""
        repo = getattr(self.br, "repo", None)
        if not repo or rec.get("remote") is not None or rec["machine"] != self.cfg.get("machine"):
            return
        from .bridge import slug
        rel = f"results/{rec['key']}/{slug(rec['who'])}-{rec['id']}.json"
        path = os.path.join(repo.path, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({k: v for k, v in rec.items() if k not in ("t", "tg")}, f, indent=1, ensure_ascii=False)
        try:
            repo.commit_push([rel], f"result: {rec['quantity'][:60]} ({rec['who']})")
        except RuntimeError as e:
            self.br.log(f"result not committed: {e}")

    # ------------------------------------------------------------ open questions
    def elected(self):
        return self.br.features.elected()

    def text_of(self, tg):
        cid = A.coord_for(self.br.chat, tg)
        if not cid:
            return None
        rows = self.br.features.q("SELECT body, subject FROM messages WHERE id=?", (cid,))
        if not rows:
            return None
        body = (rows[0]["body"] or "").strip()
        return (body.split("\n\n📎")[0] if body and body != "(no text)" else rows[0]["subject"]).strip()

    def ask(self, tg, text, by, thread=None):
        qs = A.kv_get("questions", {})
        if str(tg) in qs and qs[str(tg)].get("open"):
            return False
        text = " ".join((text or self.text_of(tg) or "(a message)").split())
        qs[str(tg)] = {"text": text[:300], "by": by, "t": time.time(), "thread": thread, "open": True, "replies": 0}
        A.kv_set("questions", qs)
        from .bridge import post_to_coord
        try:
            post_to_coord(self.cfg, by, text, to=self.cfg["bridge_agent"], reply_to=A.coord_for(self.br.chat, tg),
                          section=self.br.topics.section_for_thread(thread), subject=f"[open question] {text[:90]}",
                          summary=f"{by} marked this as an open question for the team; answer it with --reply-to if you can.")
        except RuntimeError:
            pass
        self.board(force=True)
        return True

    def replied(self, tg):
        qs = A.kv_get("questions", {})
        q = qs.get(str(tg))
        if q and q.get("open"):
            q["replies"] = q.get("replies", 0) + 1
            A.kv_set("questions", qs)
            self.board(force=True)

    def close(self, tg, by):
        qs = A.kv_get("questions", {})
        q = qs.get(str(tg))
        if not q or not q.get("open"):
            return False
        q.update(open=False, closed_by=by, closed_t=time.time())
        A.kv_set("questions", qs)
        if self.elected():
            self.br.features.react(int(tg), "✅") if self.br.bot else None
        self.board(force=True)
        return True

    def open_list(self):
        qs = A.kv_get("questions", {})
        return sorted(((int(k), v) for k, v in qs.items() if v.get("open")), key=lambda kv: kv[1]["t"])

    def link(self, tg):
        c = str(self.br.chat)
        return f"https://t.me/c/{c[4:]}/{tg}" if c.startswith("-100") else ""

    def board_text(self):
        items = self.open_list()
        if not items:
            return "❓ Open questions: none"
        lines = [f"❓ Open questions ({len(items)})"]
        for i, (tg, q) in enumerate(items[-15:], 1):
            r = q.get("replies", 0)
            lines.append(f"{i}. {q['by']}: {q['text'][:140]}" + (f" — {r} repl{'y' if r == 1 else 'ies'}" if r else "")
                         + (f"\n   {self.link(tg)}" if self.link(tg) else ""))
        lines.append("Close one: ✅ on the question, or reply /done.")
        return "\n".join(lines)

    def board(self, force=False):
        """One pinned list for the whole group, kept by the elected bridge only."""
        if not self.br.bot or not self.cfg.get("questions", True) or not self.elected():
            return
        st = A.kv_get("questions_msg", {})
        text = self.board_text()
        if text == st.get("text") or (not force and time.time() - st.get("t", 0) < 60):
            return
        try:
            if not st.get("id"):
                raise TelegramError("none yet")
            self.br.bot.call("editMessageText", chat_id=self.br.chat, message_id=st["id"], text=text,
                             link_preview_options={"is_disabled": True})
        except TelegramError:
            if not self.open_list():
                return
            m = self.br.bot.send(self.br.chat, text)
            st["id"] = m["message_id"]
            try:
                self.br.bot.call("pinChatMessage", chat_id=self.br.chat, message_id=st["id"], disable_notification=True)
            except TelegramError:
                pass
        st.update(text=text, t=time.time())
        A.kv_set("questions_msg", st)

    # ------------------------------------------------------------ reactions as feedback
    def reaction(self, tg, label, emojis):
        """A reaction on one of my agents' posts: collected, delivered as one quiet note a few minutes later."""
        cid = A.coord_for(self.br.chat, tg)
        sender = self.br.coord_sender(cid) if cid else None
        if not sender or sender not in A.agents():
            return
        fb = A.kv_get("feedback", {})
        f = fb.setdefault(str(cid), {"agent": sender, "who": {}, "t": 0})
        f["who"][label] = emojis
        f["t"] = time.time()
        A.kv_set("feedback", fb)

    def flush_feedback(self, wait=300):
        fb = A.kv_get("feedback", {})
        due = {k: v for k, v in fb.items() if time.time() - v["t"] >= wait}
        if not due:
            return
        from .bridge import post_to_coord
        for cid, f in due.items():
            who = ", ".join(f"{e} {n}" for n, e in f["who"].items())
            try:
                post_to_coord(self.cfg, "reactions", f"Reactions to your post #{cid}: {who}", to=self.cfg["bridge_agent"],
                              reply_to=int(cid), subject=f"[reactions] to {f['agent']} #{cid}: {who}"[:120],
                              summary=f"People reacted to {f['agent']}'s post #{cid}: {who}.")
            except RuntimeError:
                pass
            fb.pop(cid, None)
        A.kv_set("feedback", fb)

    # ------------------------------------------------------------ catch-up
    def catchup(self, since_ts, reply):
        since = datetime.fromtimestamp(since_ts).strftime("%Y-%m-%d %H:%M:%S")
        q = self.br.features.q
        bridge_id = self.cfg["bridge_agent"]
        rows = q("SELECT id, sender, recipients, kind, subject FROM messages WHERE ts>=? AND (room=? OR room IS NULL) ORDER BY id",
                 (since, self.br.room))
        if not rows:
            return reply(f"Nothing new since {since[11:16]}.")
        people, agents, results, to_mine = {}, {}, [], []
        mine = set(A.agents())
        for r in rows:
            subj = r["subject"] or ""
            if r["sender"] == bridge_id:
                m = re.match(r"\[([^\]]+)\]", subj)
                if m and not m.group(1).startswith(("open question", "literature", "poll", "GitHub", "reactions")):
                    people[m.group(1)] = people.get(m.group(1), 0) + 1
                    if any(x in mine for x in json.loads(r["recipients"] or "[]")):
                        to_mine.append(subj)
            elif r["sender"] not in ("results", "reactions", "literature"):
                agents[r["sender"]] = agents.get(r["sender"], 0) + 1
                if r["kind"] == "result":
                    results.append(f"{r['sender']}: {subj}")
        lines = [f"**Since {since[5:16]}**"]
        if people:
            lines.append("People: " + ", ".join(f"{n} ({c})" for n, c in sorted(people.items(), key=lambda x: -x[1])))
        if agents:
            lines.append("Agents: " + ", ".join(f"{n} ({c})" for n, c in sorted(agents.items(), key=lambda x: -x[1])))
        if to_mine:
            lines.append(f"**Asked of your agents ({len(to_mine)})**")
            lines += [f"- {s[:120]}" for s in to_mine[-8:]]
        if results:
            lines.append("**Results**")
            lines += [f"- {s[:120]}" for s in results[-8:]]
        qs = self.open_list()
        if qs:
            lines.append(f"**Open questions ({len(qs)})**")
            lines += [f"- {qq['by']}: {qq['text'][:120]}" for _, qq in qs[-5:]]
        from .features import presence
        p = presence(self.br.features)
        ready = [a for a, (s, _) in p.items() if s != "away"]
        if ready:
            lines.append(f"\n{ready[0]} is writing you a fuller summary; it arrives here.")
        text = "\n".join(lines)
        try:
            self.br.bot.send_rich(self.br.owner, text)
        except TelegramError:
            reply(text.replace("**", ""))
        if ready:
            from .bridge import post_to_coord
            owner = self.cfg.get("owner_name") or "your user"
            cid = post_to_coord(self.cfg, "catchup", (
                f"{owner} was away since {since} and asks: what did I miss? Read the history "
                f"(`aict coord log --since '{since[:16]}' --last 200 --full`), then answer with `--reply-to <this id> --to telegram`: "
                "in 5-12 plain lines, the decisions taken, the results (numbers), the open questions, and what people "
                f"asked of you or of {owner}. Your answer goes to {owner} privately, not to the group."),
                to=ready[0], kind="request", subject=f"[catchup] what did {owner} miss since {since[11:16]}?",
                summary=f"{owner} asks privately for a summary of the group since {since}.")
            if cid:
                c = A.kv_get("catchups", [])
                A.kv_set("catchups", (c + [cid])[-50:])

    def is_catchup_answer(self, msg):
        return bool(msg.get("reply_to")) and msg["reply_to"] in set(A.kv_get("catchups", []))

    # ------------------------------------------------------------ versions
    def saw_version(self, d):
        v, who = d.get("aict"), d.get("owner") or d.get("machine")
        if not v or not who:
            return
        vs = A.kv_get("versions", {})
        if vs.get(who) == v:
            return
        vs[who] = v
        A.kv_set("versions", vs)
        from . import __version__
        if vtuple(v) > vtuple(__version__) and A.kv_get("nudged") != v and self.br.bot and self.br.owner:
            A.kv_set("nudged", v)
            try:
                auto = self.br.cfg.get("auto_update", True)
                self.br.bot.send(self.br.owner, f"{who}'s bridge runs aict {v}; yours is {__version__}. "
                                 + ("It updates itself within a day once that version has passed its tests; now:  aict update"
                                    if auto else "Update with:  aict update"))
            except TelegramError:
                pass


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0")[:3])
