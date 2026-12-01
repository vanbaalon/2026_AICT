"""coord notes: the curated research log (entries with revisions, sections, keywords, links, status).

Separate from chat messages. Entries are Markdown with math in $...$ and $$...$$ (\\(...\\) and \\[...\\]
are still understood, for imported material). Every edit appends a revision; the entry row holds the latest.
Schema: NOTES_SCHEMA, created by `coord.py migrate` (additive, idempotent). Used by coord.py (the `note`
command) and web.py (the /notes page).
"""
import difflib, json, os, re, sys, time, textwrap

import coord

STATUSES = list(coord.STATUSES) + ["open", "superseded"]   # the five post --status values, plus open and superseded
NOTES_SCHEMA = """
CREATE TABLE IF NOT EXISTS note_sections(id INTEGER PRIMARY KEY AUTOINCREMENT, parent INTEGER, title TEXT NOT NULL,
  note TEXT NOT NULL DEFAULT '', ord REAL, created TEXT NOT NULL, created_by TEXT, closed TEXT, closed_by TEXT);
CREATE INDEX IF NOT EXISTS note_sections_parent ON note_sections(parent, ord);
CREATE TABLE IF NOT EXISTS notes(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
  keywords TEXT NOT NULL DEFAULT '', status TEXT, section INTEGER, links TEXT NOT NULL DEFAULT '[]', ord REAL,
  rev INTEGER NOT NULL DEFAULT 1, created TEXT NOT NULL, created_by TEXT NOT NULL, updated TEXT NOT NULL,
  updated_by TEXT NOT NULL, source TEXT);
CREATE INDEX IF NOT EXISTS notes_section ON notes(section, ord, id);
CREATE INDEX IF NOT EXISTS notes_updated ON notes(updated);
CREATE TABLE IF NOT EXISTS note_revs(note INTEGER NOT NULL, rev INTEGER NOT NULL, ts TEXT NOT NULL, author TEXT NOT NULL,
  title TEXT NOT NULL, body TEXT NOT NULL, keywords TEXT NOT NULL DEFAULT '', status TEXT, section INTEGER,
  links TEXT NOT NULL DEFAULT '[]', comment TEXT NOT NULL DEFAULT '', PRIMARY KEY(note, rev));
CREATE TRIGGER IF NOT EXISTS note_revs_no_update BEFORE UPDATE ON note_revs BEGIN
  SELECT RAISE(ABORT, 'note revisions are append-only');
END;
CREATE TRIGGER IF NOT EXISTS note_revs_no_delete BEFORE DELETE ON note_revs BEGIN
  SELECT RAISE(ABORT, 'note revisions are append-only');
END;
CREATE VIRTUAL TABLE IF NOT EXISTS note_fts USING fts5(title, keywords, body, content='notes', content_rowid='id',
  tokenize='porter unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS note_fts_ai AFTER INSERT ON notes BEGIN
  INSERT INTO note_fts(rowid,title,keywords,body) VALUES(new.id,new.title,new.keywords,new.body);
END;
CREATE TRIGGER IF NOT EXISTS note_fts_ad AFTER DELETE ON notes BEGIN
  INSERT INTO note_fts(note_fts,rowid,title,keywords,body) VALUES('delete',old.id,old.title,old.keywords,old.body);
END;
CREATE TRIGGER IF NOT EXISTS note_fts_au AFTER UPDATE OF title, keywords, body ON notes BEGIN
  INSERT INTO note_fts(note_fts,rowid,title,keywords,body) VALUES('delete',old.id,old.title,old.keywords,old.body);
  INSERT INTO note_fts(rowid,title,keywords,body) VALUES(new.id,new.title,new.keywords,new.body);
END;
"""
NOTE_COLUMNS = [("notes", "conditions", "TEXT"), ("note_revs", "conditions", "TEXT"),   # added by `migrate` (round 3)
                ("notes", "origin_date", "TEXT")]                                         # round 4: when an imported text was written


def has_col(con, table, col):
    try:
        return col in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    except Exception:
        return False


def upgrade(con):
    """Additive column upgrades (inside the caller's transaction); returns the columns added."""
    added = []
    for t, c, typ in NOTE_COLUMNS:
        if coord.has_table(con, t) and not has_col(con, t, c):
            con.execute(f"ALTER TABLE {t} ADD COLUMN {c} {typ}")
            added.append(f"{t}.{c}")
    return added


def conditions_ready(con):
    return has_col(con, "notes", "conditions") and has_col(con, "note_revs", "conditions")


def eff_sql(con):
    """SQL for an entry's creation date: when its text was written (origin_date, for imports), else when it was added."""
    return "coalesce(n.origin_date, n.created)" if has_col(con, "notes", "origin_date") else "n.created"


def act_sql(con):
    """SQL for an entry's last real activity: its last edit after creation, else its creation date."""
    return f"(CASE WHEN n.rev>1 THEN n.updated ELSE {eff_sql(con)} END)"


ORDERS = {"doc": "document order", "created": "newest created", "updated": "recently updated", "rank": "relevance"}


def order_by(con, order):
    if order == "created":
        return f" ORDER BY {eff_sql(con)} DESC, n.id DESC"
    return f" ORDER BY {act_sql(con)} DESC, n.id DESC"           # 'updated' (and the older name 'new')


NOTE_FTS_WEIGHTS = (8.0, 5.0, 1.0)           # bm25: title > keywords > body


def ready(con):
    return coord.has_table(con, "notes") and coord.has_table(con, "note_sections") and coord.has_table(con, "note_revs")


def need(con):
    if not ready(con):
        sys.exit("coord: the research log is not set up on this board yet: the coordinator runs `coord.py migrate` once.")


# ---------------------------------------------------------------------------
# Math-aware tokenizing, shared by the importer, the exporter and the $-balance warning.
# ---------------------------------------------------------------------------
MATH_ENVS = {"equation", "equation*", "align", "align*", "gather", "gather*", "multline", "multline*", "eqnarray",
             "eqnarray*", "displaymath", "flalign", "flalign*", "alignat", "alignat*"}


def _close_dollar(s, j):
    """Index of the unescaped '$' closing an inline $...$ that starts before j, or -1 (no blank line inside)."""
    n = len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "$":
            return j
        if c == "\n" and s.startswith("\n", j + 1) or (c == "\n" and s[j + 1:j + 2] == "\r"):
            return -1
        j += 1
    return -1


def split_math(s, latex=False):
    """[(kind, text)] with kind 'text', 'imath', 'dmath' or 'code' (Markdown code spans and fences; not in latex mode).
    Math tokens keep their delimiters. Unclosed delimiters are text, and are reported in 'unclosed' tokens."""
    out, buf, i, n = [], [], 0, len(s)

    def flush():
        if buf:
            out.append(("text", "".join(buf)))
            buf.clear()
    while i < n:
        c = s[i]
        if c == "\\" and i + 1 < n:
            nx = s[i + 1]
            if nx in "([":
                close = "\\)" if nx == "(" else "\\]"
                j = s.find(close, i + 2)
                if j >= 0:
                    flush(); out.append(("imath" if nx == "(" else "dmath", s[i:j + 2])); i = j + 2
                    continue
            if s.startswith("\\begin{", i):
                m = re.match(r"\\begin\{([A-Za-z*]+)\}", s[i:])
                if m and m.group(1) in MATH_ENVS:
                    end = "\\end{%s}" % m.group(1)
                    j = s.find(end, i)
                    if j >= 0:
                        flush(); out.append(("dmath", s[i:j + len(end)])); i = j + len(end)
                        continue
            buf.append(s[i:i + 2]); i += 2
            continue
        if c == "$":
            if s.startswith("$$", i):
                j = s.find("$$", i + 2)
                if j >= 0:
                    flush(); out.append(("dmath", s[i:j + 2])); i = j + 2
                    continue
                flush(); out.append(("unclosed", "$$")); i += 2
                continue
            j = _close_dollar(s, i + 1)
            if j > i + 1:
                flush(); out.append(("imath", s[i:j + 1])); i = j + 1
                continue
            flush(); out.append(("unclosed", "$")); i += 1
            continue
        if c == "`" and not latex:
            m = re.match(r"`+", s[i:])
            k = len(m.group(0))
            if k >= 3 and (i == 0 or s[i - 1] == "\n"):                       # fenced block
                j = s.find("\n" + "`" * k, i + k)
                j = n if j < 0 else s.find("\n", j + 1 + k)
                j = n if j < 0 else j
                flush(); out.append(("code", s[i:j])); i = j
                continue
            j = s.find("`" * k, i + k)
            if j >= 0:
                flush(); out.append(("code", s[i:j + k])); i = j + k
                continue
            buf.append(m.group(0)); i += k
            continue
        buf.append(c); i += 1
    flush()
    merged = []
    for k, t in out:
        if merged and merged[-1][0] == "text" and k == "text":
            merged[-1] = ("text", merged[-1][1] + t)
        else:
            merged.append((k, t))
    return merged


def dollar_warning(text, what="text"):
    """A one-line warning when $ delimiters do not pair up (never blocks)."""
    toks = split_math(text or "")
    bad = [t for k, t in toks if k == "unclosed"]
    if not bad:
        return ""
    return (f"note: unbalanced {'$$' if '$$' in bad else '$'} in the {what} (write inline math as $...$ and display "
            f"math as $$...$$; a literal dollar is \\$). Not blocking.")


# ---------------------------------------------------------------------------
# LaTeX (v5.tex style) -> Markdown
# ---------------------------------------------------------------------------
PH = "\ue000%d\ue001"
PH_RE = re.compile("\ue000(\\d+)\ue001")
IND = "\ue010"                                 # indentation generated by the converter (kept when lines are stripped)
WRAP1 = {"emph": "*", "textit": "*", "textsl": "*", "underline": "*", "textbf": "**"}
PLAIN1 = {"textrm", "textsf", "textsc", "textnormal", "mbox", "hbox", "text", "textup", "makebox", "fbox"}
CODE1 = {"path", "url", "nolinkurl", "detokenize"}
DROP0 = {"small", "footnotesize", "scriptsize", "normalsize", "large", "Large", "LARGE", "huge", "noindent", "allowbreak",
         "medskip", "smallskip", "bigskip", "centering", "raggedright", "raggedleft", "hline", "maketitle", "clearpage",
         "newpage", "linebreak", "nobreak", "hfill", "vfill", "protect", "relax", "null", "indent", "break", "sloppy",
         "endhead", "endfirsthead", "endfoot", "endlastfoot", "toprule", "midrule", "bottomrule", "tableofcontents",
         "selectfont", "normalfont", "rm", "sffamily", "ttfamily", "rmfamily", "upshape", "mdseries"}
DROP1 = {"label", "vspace", "hspace", "vspace*", "hspace*", "setlength", "addtolength", "pagestyle", "thispagestyle",
         "phantom", "index"}
TEXT0 = {"S": "\u00a7", "ldots": "\u2026", "dots": "\u2026", "textbackslash": "\\\\", "LaTeX": "LaTeX", "TeX": "TeX",
         "ok": "**[P]**", "tst": "**[T]**", "op": "**[O]**", "quad": " ", "qquad": "  ", "textendash": "\u2013",
         "textemdash": "\u2014", "par": "\n\n", "newline": "\n", "item": None, "copyright": "\u00a9", "dag": "\u2020",
         "textasciitilde": "~", "P": "\u00b6", "AA": "\u00c5", "ss": "\u00df", "textbar": "|", "textless": "\\<",
         "textgreater": ">", "enspace": " ", "thinspace": " "}
FONT_SWITCH = {"bf": "**", "bfseries": "**", "it": "*", "itshape": "*", "em": "*", "sl": "*", "tt": "`"}
MATH_FIX = [(re.compile(r"\\vf\{([^{}]*)\}"), r"\\text{v4:\1}"), (re.compile(r"\\pc\{([^{}]*)\}"), r"\\text{PC:\1}"),
            (re.compile(r"\\ok(?![A-Za-z])"), r"\\textbf{[P]}"), (re.compile(r"\\tst(?![A-Za-z])"), r"\\textbf{[T]}"),
            (re.compile(r"\\op(?![A-Za-z])"), r"\\textbf{[O]}")]
LIST_ENVS = {"itemize": "-", "enumerate": "1.", "description": "-", "compactitem": "-", "compactenum": "1."}
TABLE_ENVS = {"longtable", "tabular", "tabular*", "tabularx", "supertabular", "array"}
PASS_ENVS = {"center", "quote", "quotation", "flushleft", "flushright", "small", "footnotesize", "minipage", "document",
             "abstract", "sloppypar"}


def _group(t, i):
    """t[i] == '{': (content, index after the matching '}')."""
    depth, j = 0, i
    while j < len(t):
        c = t[j]
        if c == "\\":
            j += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return t[i + 1:j], j + 1
        j += 1
    return t[i + 1:], len(t)


def _opt(t, i):
    """Optional [..] argument at t[i] (after spaces): (content or None, index after)."""
    j = i
    while j < len(t) and t[j] in " \t":
        j += 1
    if j < len(t) and t[j] == "[":
        k = t.find("]", j)
        if k > 0:
            return t[j + 1:k], k + 1
    return None, i


def _arg(t, i):
    j = i
    while j < len(t) and t[j] in " \t\n":
        j += 1
    if j < len(t) and t[j] == "{":
        return _group(t, j)
    if j < len(t):
        return t[j], j + 1
    return "", j


def _plain_code(s):
    s = re.sub(r"\\allowbreak\s*", "", s)
    for a, b in (("\\_", "_"), ("\\&", "&"), ("\\%", "%"), ("\\#", "#"), ("\\$", "$"), ("\\{", "{"), ("\\}", "}"),
                 ("\\textbackslash{}", "\\"), ("\\textbackslash", "\\"), ("\\ ", " "), ("~", " "), ("\\-", "")):
        s = s.replace(a, b)
    s = " ".join(s.split())
    tick = "``" if "`" in s else "`"
    return f"{tick}{s}{tick}" if tick == "`" else f"`` {s} ``"


class Converter:
    def __init__(self):
        self.problems = {}
        self.lists = []

    def problem(self, what):
        self.problems[what] = self.problems.get(what, 0) + 1

    def table(self, raw):
        raw = re.sub(r"\\(hline|toprule|midrule|bottomrule|endhead|endfirsthead|endfoot|endlastfoot)\b", "", raw)
        raw = re.sub(r"\\cline\{[^}]*\}", "", raw)
        rows = [r for r in re.split(r"\\\\(?:\[[^\]]*\])?", raw) if r.strip()]
        cells = []
        for r in rows:
            parts = re.split(r"(?<!\\)&", r)
            cells.append([" ".join(self.conv(p.strip(), inline=True).split()).replace("|", "\\|") for p in parts])
        if not cells:
            return ""
        w = max(len(c) for c in cells)
        cells = [c + [""] * (w - len(c)) for c in cells]
        lines = ["| " + " | ".join(cells[0]) + " |", "|" + "---|" * w] + ["| " + " | ".join(c) + " |" for c in cells[1:]]
        return "\n\n" + "\n".join(lines) + "\n\n"

    def conv(self, t, inline=False):
        out, i, n = [], 0, len(t)
        while i < n:
            c = t[i]
            if c == "\\":
                m = re.match(r"\\([A-Za-z]+\*?)", t[i:])
                if not m:
                    nx = t[i + 1:i + 2]
                    i += 2
                    if nx == "\\":
                        _, i = _opt(t, i)
                        out.append("\n")
                    elif nx in "_%&#{}":
                        out.append(nx)
                    elif nx == "$":
                        out.append("\\$")
                    elif nx in " ,;:>":
                        out.append(" ")
                    elif nx in "!@-/":
                        pass
                    elif nx in "'`^\"~=.":
                        pass                               # accents: drop the accent, keep the letter
                    else:
                        out.append("\\" + nx)
                    continue
                name = m.group(1)
                i += len(m.group(0))
                if name not in ("item",) and not name.startswith("begin") and not name.startswith("end"):
                    while i < n and t[i] in " \t":
                        i += 1
                if name in WRAP1:
                    a, i = _arg(t, i)
                    inner = self.conv(a, True).strip()
                    out.append(f"{WRAP1[name]}{inner}{WRAP1[name]}" if inner else "")
                elif name == "texttt":
                    a, i = _arg(t, i)
                    out.append(_plain_code(a) if not PH_RE.search(a) else self.conv(a, True))
                elif name in CODE1:
                    a, i = _arg(t, i)
                    out.append(_plain_code(a))
                elif name in PLAIN1:
                    a, i = _arg(t, i)
                    out.append(self.conv(a, True))
                elif name == "href":
                    u, i = _arg(t, i)
                    a, i = _arg(t, i)
                    out.append(f"[{self.conv(a, True).strip()}]({u.strip()})")
                elif name == "vf":
                    a, i = _arg(t, i)
                    out.append(f"[v4:{a.strip()}](notes/v4.tex#L{a.strip().split('--')[0]})")
                elif name == "pc":
                    a, i = _arg(t, i)
                    out.append(f"[PC:{a.strip()}](notes/PLAN_C_CONVENTIONS.tex#L{a.strip().split('--')[0]})")
                elif name in ("footnote", "thanks"):
                    a, i = _arg(t, i)
                    out.append(f" ({self.conv(a, True).strip()})")
                elif name in ("cite", "citep", "citet"):
                    _, i = _opt(t, i)
                    a, i = _arg(t, i)
                    out.append(f"[{a}]")
                elif name in ("ref", "eqref", "autoref", "pageref"):
                    a, i = _arg(t, i)
                    out.append(f"({a})")
                elif name in DROP1:
                    _, i = _opt(t, i)
                    a, i = _arg(t, i)
                    if name in ("setlength", "addtolength"):
                        _, i = _arg(t, i)
                elif name in DROP0:
                    pass
                elif name in FONT_SWITCH:
                    self.problem("\\" + name + " (font switch outside a group)")
                elif name == "item":
                    lab, i = _opt(t, i)
                    depth = max(1, len(self.lists))
                    mark = self.lists[-1] if self.lists else "-"
                    if not self.lists:
                        self.problem("\\item outside a list")
                    out.append("\n" + IND * (3 * (depth - 1)) + mark + " " + (f"**{self.conv(lab, True).strip()}** " if lab else ""))
                    while i < n and t[i] in " \t\n":
                        i += 1
                elif name == "begin":
                    env, i = _arg(t, i)
                    if env in LIST_ENVS:
                        _, i = _opt(t, i)
                        self.lists.append(LIST_ENVS[env])
                        out.append("\n" if len(self.lists) > 1 else "\n\n")
                    elif env in TABLE_ENVS:
                        _, i = _opt(t, i)
                        if env in ("tabular*", "tabularx"):
                            _, i = _arg(t, i)
                        _, i = _arg(t, i)                       # column spec
                        end = "\\end{%s}" % env
                        j = t.find(end, i)
                        j = n if j < 0 else j
                        out.append(self.table(t[i:j]))
                        i = j + len(end)
                    elif env in PASS_ENVS:
                        pass
                    else:
                        self.problem("\\begin{%s} (kept its content)" % env)
                elif name == "end":
                    env, i = _arg(t, i)
                    if env in LIST_ENVS:
                        if self.lists:
                            self.lists.pop()
                        out.append("\n" if self.lists else "\n\n")
                elif name in TEXT0:
                    out.append(TEXT0[name])
                    if name in ("ok", "tst", "op") and t[i:i + 2] == "\\ ":
                        out.append(" "); i += 2
                else:
                    self.problem("\\" + name)
                    if i < n and t[i] == "{":
                        a, i = _group(t, i)
                        out.append(self.conv(a, True))
                    else:
                        out.append("\\" + name + (" " if t[i - 1:i] in (" ", "\t") else ""))
                continue
            if c == "{":
                a, i = _group(t, i)
                m = re.match(r"\s*\\(bf|bfseries|it|itshape|em|sl|tt)(?![A-Za-z])\s*", a)
                if m:
                    w = FONT_SWITCH[m.group(1)]
                    inner = self.conv(a[m.end():], True).strip()
                    out.append(_plain_code(a[m.end():]) if w == "`" else (f"{w}{inner}{w}" if inner else ""))
                else:
                    out.append(self.conv(a, inline))
                continue
            if c == "}":
                i += 1
                continue
            if c == "~":
                out.append(" "); i += 1
                continue
            if c == "`":
                if t.startswith("``", i):
                    out.append("\u201c"); i += 2
                else:
                    out.append("\u2018"); i += 1
                continue
            if c == "'" and t.startswith("''", i):
                out.append("\u201d"); i += 2
                continue
            if c == "-" and t.startswith("---", i):
                out.append("\u2014"); i += 3
                continue
            if c == "-" and t.startswith("--", i):
                out.append("\u2013"); i += 2
                continue
            if c in "*<":
                out.append("\\" + c); i += 1
                continue
            if c == "_":
                out.append("\\_"); i += 1
                continue
            out.append(c); i += 1
        return "".join(out)


def _strip_comments(s):
    return re.sub(r"(?<!\\)%[^\n]*", "", s)


ROWBREAK_RE = re.compile(r"\\\\\[(?!\s*-?[\d.]+\s*(?:pt|em|ex|mm|cm|in|bp|mu|sp|dd|pc)\s*\])")


def _fix_math(m, conv=None):
    for rx, rep in MATH_FIX:
        m = rx.sub(rep, m)
    if ROWBREAK_RE.search(m):                   # \\[a,b] would be read as a row break with a size
        if conv:
            conv.problem("row break followed by '[' in math (inserted {} so it is not read as a size)")
        m = ROWBREAK_RE.sub(lambda _: "\\\\{}[", m)
    return m


def latex_to_md(src, conv=None, block=True):
    """One chunk of LaTeX text -> (markdown, converter). Math is kept verbatim (only \\vf, \\pc and the status tags
    inside math become \\text{...}), with \\[..\\] and math environments as $$...$$ and \\(..\\) as $...$."""
    conv = conv or Converter()
    src = _strip_comments(src)
    toks = split_math(src, latex=True)
    math, parts = [], []
    for kind, t in toks:
        if kind in ("imath", "dmath"):
            if kind == "dmath":
                body = t[2:-2] if t.startswith("\\[") else t[2:-2] if t.startswith("$$") else t
                t = "$$" + _fix_math(body, conv).strip("\n") + "$$"
                t = "$$\n" + t[2:-2].strip("\n") + "\n$$" if "\n" in t else t
            else:
                body = t[2:-2] if t.startswith("\\(") else t[1:-1]
                body = _fix_math(body, conv)
                if "$" in body:
                    conv.problem("inline math containing '$'")
                t = "$" + body.strip() + "$" if body.strip() else ""
            parts.append(PH % len(math))
            math.append((kind, t))
        elif kind == "unclosed":
            conv.problem("unclosed math delimiter")
            parts.append("\\$" if t == "$" else "\\$\\$")
        else:
            parts.append(t)
    md = conv.conv("".join(parts))
    fixed = []
    for ln in md.split("\n"):
        ln = ln.strip(" \t")
        if ln.startswith(IND) or re.match(r"(- |1\. )\S", ln) and False:
            fixed.append(ln.replace(IND, " "))
            continue
        if block and re.match(r"(#{1,6}(\s|$)|>|[+]\s|=+\s*$|-{3,}\s*$|[2-9]\d*[.)]\s|1\d+[.)]\s|1[)]\s)", ln):
            ln = "\\" + ln                        # plain text that Markdown would read as block syntax
        fixed.append(ln)
    md = "\n".join(fixed)
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md).strip("\n")

    def put(m):
        kind, t = math[int(m.group(1))]
        return ("\n" + t + "\n") if kind == "dmath" else t
    md = PH_RE.sub(put, md)
    md = re.sub(r"\n\n\n+", "\n\n", md)
    return md.strip(), conv


# ---------------------------------------------------------------------------
# Markdown -> LaTeX (export)
# ---------------------------------------------------------------------------
TEX_ESC = {"\\": "\\textbackslash{}", "&": "\\&", "%": "\\%", "#": "\\#", "_": "\\_", "{": "\\{", "}": "\\}",
           "~": "\\textasciitilde{}", "^": "\\textasciicircum{}", "$": "\\$", "\u2013": "--", "\u2014": "---",
           "\u201c": "``", "\u201d": "''", "\u2018": "`", "\u2019": "'", "\u2026": "\\ldots{}", "\u00a7": "\\S{}",
           "<": "\\textless{}", ">": "\\textgreater{}", "|": "\\textbar{}", "\u00b6": "\\P{}"}
PATHLIKE = re.compile(r"^[\w.\-/]+\.[A-Za-z0-9]{1,6}$|^[\w.\-]+/[\w.\-/]*$")


def _tex_escape(s):
    return "".join(TEX_ESC.get(c, c) for c in s)


def _md_inline_to_tex(s, ph):
    """Inline Markdown (math and code already replaced by placeholders) -> LaTeX."""
    out, i, n = [], 0, len(s)
    while i < n:
        if s.startswith("**[P]**", i) or s.startswith("**[T]**", i) or s.startswith("**[O]**", i):
            out.append({"P": "\\ok{}", "T": "\\tst{}", "O": "\\op{}"}[s[i + 3]]); i += 7
            continue
        m = re.match(r"\*\*(.+?)\*\*", s[i:], re.S)
        if m:
            out.append("\\textbf{" + _md_inline_to_tex(m.group(1), ph) + "}"); i += m.end()
            continue
        m = re.match(r"\*(?!\s)(.+?)(?<!\s)\*", s[i:], re.S)
        if m:
            out.append("\\emph{" + _md_inline_to_tex(m.group(1), ph) + "}"); i += m.end()
            continue
        m = re.match(r"(?<![A-Za-z0-9])_(?!\s)([^_\n]+?)(?<!\s)_(?![A-Za-z0-9])", s[i:]) if (i == 0 or not s[i - 1].isalnum()) else None
        if m:
            out.append("\\emph{" + _md_inline_to_tex(m.group(1), ph) + "}"); i += m.end()
            continue
        m = re.match(r"\[([^\]]+)\]\(([^)\s]+)\)", s[i:])
        if m:
            text, url = m.group(1), m.group(2)
            v = re.fullmatch(r"(v4|PC):([\w\-\u2013]+)", text)
            if v:
                out.append(("\\vf{" if v.group(1) == "v4" else "\\pc{") + v.group(2) + "}")
            elif re.match(r"https?://", url):
                out.append("\\href{" + url.replace("%", "\\%").replace("#", "\\#") + "}{" + _md_inline_to_tex(text, ph) + "}")
            else:
                out.append(_md_inline_to_tex(text, ph) + " (\\path{" + url + "})" if text != url else "\\path{" + url + "}")
            i += m.end()
            continue
        m = re.match(r"<(https?://[^>\s]+)>", s[i:])
        if m:
            out.append("\\url{" + m.group(1) + "}"); i += m.end()
            continue
        m = PH_RE.match(s, i)
        if m:
            out.append(ph[int(m.group(1))]); i = m.end()
            continue
        c = s[i]
        if c == "\\" and i + 1 < n and s[i + 1] in "\\`*_{}[]()#+-.!<>|$~":
            out.append(_tex_escape(s[i + 1])); i += 2
            continue
        out.append(_tex_escape(c)); i += 1
    return "".join(out)


def md_to_tex(md):
    """Markdown entry body -> LaTeX. Math passes through verbatim ($$..$$ with an environment inside becomes the
    environment); lists, tables, headings, quotes, code are converted."""
    toks = split_math(md or "")
    ph, parts = [], []
    for kind, t in toks:
        if kind == "imath":
            ph.append(t)
        elif kind == "dmath":
            inner = t[2:-2] if t.startswith(("$$", "\\[")) else t
            if t.startswith("\\begin"):
                ph.append("\n" + t + "\n")
            elif re.fullmatch(r"\s*\\begin\{([a-z]+\*?)\}.*\\end\{\1\}\s*", inner, re.S) and \
                    re.match(r"\s*\\begin\{(" + "|".join(re.escape(e) for e in MATH_ENVS) + r")\}", inner):
                ph.append("\n" + inner.strip() + "\n")
            else:
                ph.append("\n\\[" + inner.strip("\n") + "\\]\n")
        elif kind == "code":
            if t.startswith("```"):
                body = t.split("\n", 1)[1] if "\n" in t else ""
                body = re.sub(r"\n?`{3,}\s*$", "", body)
                lang = t[3:t.find("\n")].strip() if "\n" in t else ""
                if lang == "math":
                    ph.append("\n\\[" + body.strip("\n") + "\\]\n")
                else:
                    ph.append("\n\\begin{verbatim}\n" + body + "\n\\end{verbatim}\n")
            else:
                code = t.strip("`").strip()
                ph.append("\\path{" + code + "}" if PATHLIKE.match(code) and not re.search(r"[{}%#\\]", code)
                          else "\\texttt{" + _tex_escape(code) + "}")
        else:
            parts.append(t)
            continue
        parts.append(PH % (len(ph) - 1))
    text = "".join(parts)
    out, lists, table = [], [], []

    def close_lists(to=0):
        while len(lists) > to:
            out.append("\\end{%s}" % lists.pop()[0])

    def flush_table():
        if not table:
            return
        rows = [r for r in table if not re.fullmatch(r"\|?\s*:?-{2,}.*", r)]
        cells = [[c.strip() for c in re.split(r"(?<!\\)\|", r.strip().strip("|"))] for r in rows]
        w = max(len(c) for c in cells)
        out.append("\\begin{longtable}{" + ("p{%.2f\\textwidth}" % (0.9 / w)) * w + "}\n\\hline")
        for k, c in enumerate(cells):
            c = c + [""] * (w - len(c))
            out.append(" & ".join(_md_inline_to_tex(x.replace("\\|", "|"), ph) for x in c) + "\\\\" + ("\\hline" if k == 0 else ""))
        out.append("\\hline\n\\end{longtable}")
        table.clear()
    for ln in text.split("\n"):
        if ln.strip().startswith("|"):
            close_lists()
            table.append(ln)
            continue
        flush_table()
        m = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)", ln)
        if m:
            depth = len(m.group(1).replace("\t", "    ")) // 2 + 1
            env = "enumerate" if m.group(2)[0].isdigit() else "itemize"
            while len(lists) > depth:
                close_lists(len(lists) - 1)
            if len(lists) < depth:
                while len(lists) < depth:
                    out.append("\\begin{%s}" % env)
                    lists.append((env, depth))
            elif lists and lists[-1][0] != env:
                close_lists(len(lists) - 1)
                out.append("\\begin{%s}" % env)
                lists.append((env, depth))
            item = m.group(3)
            lab = re.match(r"\*\*([^*]+)\*\*\s+(.*)", item)
            if lab and env == "itemize" and re.fullmatch(r"R\d+|[A-Z]\d*|\([a-z0-9]+\)", lab.group(1)):
                out.append("\\item[" + _tex_escape(lab.group(1)) + "] " + _md_inline_to_tex(lab.group(2), ph))
            else:
                out.append("\\item " + _md_inline_to_tex(item, ph))
            continue
        if not ln.strip():
            if lists:
                continue
            out.append("")
            continue
        if lists and not ln.startswith((" ", "\t")) and out and out[-1] == "":
            close_lists()
        h = re.match(r"^(#{1,6})\s+(.*)", ln)
        if h:
            close_lists()
            out.append("\n\\medskip\\noindent\\textbf{" + _md_inline_to_tex(h.group(2), ph) + "}\n")
            continue
        q = re.match(r"^>\s?(.*)", ln)
        if q:
            out.append("\\begin{quote}" + _md_inline_to_tex(q.group(1), ph) + "\\end{quote}")
            continue
        out.append(_md_inline_to_tex(ln.strip() if not lists else ln.strip(), ph))
    flush_table()
    close_lists()
    tex = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", tex).strip()


# ---------------------------------------------------------------------------
# Data access
# ---------------------------------------------------------------------------
def note_id(s):
    m = re.fullmatch(r"\s*(?:N|note:)?(\d+)\s*", str(s or ""), re.I)
    if not m:
        sys.exit(f"coord: {s!r} is not an entry id (e.g. 12 or N12)")
    return int(m.group(1))


def section_id(s):
    m = re.fullmatch(r"\s*(?:L|S|§)?(\d+)\s*", str(s or ""))
    if not m:
        sys.exit(f"coord: {s!r} is not a log-section id (e.g. 3 or L3)")
    return int(m.group(1))


def load_note(con, nid):
    r = con.execute("SELECT * FROM notes WHERE id=?", (nid,)).fetchone()
    if not r:
        sys.exit(f"coord: no log entry N{nid}")
    return r


def load_section(con, sid):
    r = con.execute("SELECT * FROM note_sections WHERE id=?", (sid,)).fetchone()
    if not r:
        sys.exit(f"coord: no log section L{sid}")
    return r


def section_titles(con):
    return {r[0]: r[1] for r in con.execute("SELECT id, title FROM note_sections")}


def tree(con, include_closed=True):
    """Log sections in document order: dicts with depth, own count n, total, first/last entry time."""
    if not ready(con):
        return []
    secs = {r["id"]: dict(r) for r in con.execute("SELECT * FROM note_sections" + ("" if include_closed else " WHERE closed IS NULL"))}
    for r in con.execute("SELECT section, count(*), min(created), max(updated) FROM notes GROUP BY section"):
        if r[0] in secs:
            secs[r[0]].update(n=r[1], first=r[2], last=r[3])
    kids = {}
    for s in secs.values():
        s.setdefault("n", 0); s.setdefault("first", None); s.setdefault("last", None)
        kids.setdefault(s["parent"] if s["parent"] in secs else None, []).append(s)
    for v in kids.values():
        v.sort(key=lambda s: (s["ord"] if s["ord"] is not None else 1e18, s["id"]))
    out = []

    def walk(p, depth, path):
        for s in kids.get(p, []):
            s["depth"], s["path"] = depth, path + [s["id"]]
            out.append(s)
            walk(s["id"], depth + 1, s["path"])
            s["total"] = s["n"] + sum(c["total"] for c in kids.get(s["id"], []))
    walk(None, 0, [])
    return out


def subtree(con, sid):
    return [r[0] for r in con.execute("WITH RECURSIVE t(id) AS (SELECT ? UNION SELECT s.id FROM note_sections s JOIN t ON s.parent=t.id)"
                                      " SELECT id FROM t", (sid,))]


def doc_order(con):
    """section id -> position in the document (for ordering entries like the exported file)."""
    return {s["id"]: k for k, s in enumerate(tree(con))}


def parse_links(vals, rel=None):
    out = []
    for v in vals or []:
        for x in str(v).split(","):
            x = x.strip()
            if not x:
                continue
            m = re.fullmatch(r"#?(\d+)", x)
            if m and x.startswith("#"):
                out.append({"type": "message", "ref": int(m.group(1))}); continue
            m = re.fullmatch(r"(?:N|note:)(\d+)", x, re.I)
            if m:
                out.append({"type": "note", "ref": int(m.group(1))}); continue
            m = re.fullmatch(r"(?:commit:)?([0-9a-fA-F]{7,40})", x)
            if m and re.search(r"[a-fA-F]", m.group(1)) and re.search(r"\d", m.group(1)) or x.startswith("commit:"):
                out.append({"type": "commit", "ref": (m.group(1) if m else x[7:])}); continue
            if re.match(r"https?://", x):
                out.append({"type": "url", "ref": x}); continue
            out.append({"type": "file", "ref": x})
    if rel:
        for l in out:
            l["rel"] = rel
    seen, res = set(), []
    for l in out:
        k = (l["type"], str(l["ref"]))
        if k not in seen:
            seen.add(k); res.append(l)
    return res


def link_text(l):
    t = {"message": lambda r: f"#{r}", "note": lambda r: f"N{r}", "commit": lambda r: f"commit {r}"}.get(
        l["type"], lambda r: str(r))(l["ref"])
    return {"from": f"from {t}", "merged-into": f"merged into {t}", "merged-from": f"merged from {t}"}.get(l.get("rel"), t)


def merged_into(r):
    for l in json.loads(r["links"] or "[]") if isinstance(r["links"], str) else (r["links"] or []):
        if l.get("rel") == "merged-into" and l.get("type") == "note":
            return int(l["ref"])
    return None


def _filters(con, f):
    sql, par = "", []
    if f.get("since"):                    # created (or, for imports, written) since, or really edited since
        sql += f" AND ({eff_sql(con)}>=? OR (n.rev>1 AND n.updated>=?))"; par += [f["since"]] * 2
    if f.get("until"):
        sql += f" AND {eff_sql(con)}<=?"; par.append(f["until"])
    if f.get("imported") is False:
        sql += " AND n.source IS NULL"
    if f.get("author"):
        sql += " AND (n.created_by=? OR EXISTS (SELECT 1 FROM note_revs r WHERE r.note=n.id AND r.author=?))"; par += [f["author"]] * 2
    if f.get("status"):
        sql += " AND n.status=?"; par.append(f["status"])
    elif f.get("hide_superseded"):
        sql += " AND coalesce(n.status,'')<>'superseded'"
    if f.get("conditional"):
        if has_col(con, "notes", "conditions"):
            sql += " AND (coalesce(n.conditions,'')<>'' OR n.status='observation')"
        else:
            sql += " AND n.status='observation'"
    if f.get("message"):
        k = '"type": "message", "ref": %d' % int(f["message"])
        sql += " AND (instr(n.links, ?)>0 OR instr(n.links, ?)>0)"; par += [k + "}", k + ","]
    if f.get("keyword"):
        sql += " AND instr(','||n.keywords||',', ','||?||',')>0"; par.append(" ".join(f["keyword"].split()).lower())
    if f.get("section") is not None:
        if f["section"] == 0:
            sql += " AND n.section IS NULL"
        else:
            ids = subtree(con, int(f["section"]))
            sql += f" AND n.section IN ({','.join('?' * len(ids))})"; par += ids
    return sql, par


def query(con, q, f=None, limit=50, offset=0, order=None, hl=("\u00ab", "\u00bb")):
    """(rows, total, mode). order: 'rank' (with a query), 'new' (last updated first) or 'doc' (document order)."""
    f = f or {}
    fsql, fpar = _filters(con, f)
    q = (q or "").strip()
    order = order or ("rank" if q else "new")
    if q:
        w = ",".join(str(x) for x in NOTE_FTS_WEIGHTS)
        for qq in (q, coord._fts_query_fallback(q)):
            try:
                base = " FROM note_fts JOIN notes n ON n.id=note_fts.rowid WHERE note_fts MATCH ?" + fsql
                total = con.execute("SELECT count(*)" + base, [qq] + fpar).fetchone()[0]
                rows = [dict(r) for r in con.execute(
                    f"SELECT n.*, {eff_sql(con)} AS eff, {act_sql(con)} AS act, snippet(note_fts, -1, ?, ?, '\u2026', 14) AS snippet" + base +
                    (f" ORDER BY bm25(note_fts,{w}), {act_sql(con)} DESC" if order == "rank" else order_by(con, order))
                    + " LIMIT ? OFFSET ?", [hl[0], hl[1], qq] + fpar + [limit, offset])]
                if order == "doc":
                    rows = _sort_doc(con, rows)
                return rows, total, "fts"
            except coord.sqlite3.OperationalError as e:
                if not re.search(r"fts5|syntax|no such column|unterminated", str(e)):
                    raise
        return [], 0, "fts"
    total = con.execute("SELECT count(*) FROM notes n WHERE 1=1" + fsql, fpar).fetchone()[0]
    sel = f"SELECT n.*, {eff_sql(con)} AS eff, {act_sql(con)} AS act FROM notes n WHERE 1=1"
    if order == "doc":
        rows = [dict(r, snippet="") for r in con.execute(sel + fsql, fpar)]
        rows = _sort_doc(con, rows)[offset:offset + limit]
    else:
        rows = [dict(r, snippet="") for r in con.execute(sel + fsql + order_by(con, order) + " LIMIT ? OFFSET ?", fpar + [limit, offset])]
    return rows, total, "filter"


def _sort_doc(con, rows):
    pos = doc_order(con)
    big = len(pos) + 1
    return sorted(rows, key=lambda r: (pos.get(r["section"], big), r["ord"] if r["ord"] is not None else 1e18, r["id"]))


def revisions(con, nid):
    return [dict(r) for r in con.execute("SELECT * FROM note_revs WHERE note=? ORDER BY rev", (nid,))]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _read_body(args, required):
    if getattr(args, "body", None) is not None:
        return args.body
    path = getattr(args, "file", None)
    if path == "-" or (path is None and required and not sys.stdin.isatty()):
        data = sys.stdin.read()
        if not data.strip() and required and path is None:
            sys.exit("coord: no body: give --file body.md, --body TEXT, or pipe the Markdown on stdin")
        return data
    if path:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    if required:
        sys.exit("coord: no body: give --file body.md, --body TEXT, or pipe the Markdown on stdin")
    return None


def _status(s):
    if s in (None, ""):
        return None
    if s == "none":
        return ""
    if s not in STATUSES:
        sys.exit(f"coord: --status must be one of {', '.join(STATUSES)} (or none)")
    return s


def _section_arg(con, s):
    if s in (None, ""):
        return None
    if str(s).lower() == "none":
        return 0
    return load_section(con, section_id(s))["id"]


def _next_ord(con, table, col, val):
    r = con.execute(f"SELECT max(ord) FROM {table} WHERE {col} IS ?", (val,)).fetchone()[0]
    return (r or 0) + 1


def add_entry(con, agent, title, body, keywords="", status=None, section=None, links=None, source=None, ts=None, ord_=None,
              conditions=None):
    """Insert an entry and its revision 1 (caller holds the transaction)."""
    t = ts or coord.now()
    ordv = ord_ if ord_ is not None else _next_ord(con, "notes", "section", section)
    cond = conditions_ready(con)
    cur = con.execute("INSERT INTO notes(title,body,keywords,status,section,links,ord,rev,created,created_by,updated,updated_by,source"
                      + (",conditions" if cond else "") + ") VALUES(?,?,?,?,?,?,?,1,?,?,?,?,?" + (",?" if cond else "") + ")",
                      (title, body, keywords, status or None, section, json.dumps(links or []), ordv, t, agent, t, agent, source)
                      + ((conditions or None,) if cond else ()))
    nid = cur.lastrowid
    con.execute("INSERT INTO note_revs(note,rev,ts,author,title,body,keywords,status,section,links,comment"
                + (",conditions" if cond else "") + ") VALUES(?,?,?,?,?,?,?,?,?,?,?" + (",?" if cond else "") + ")",
                (nid, 1, t, agent, title, body, keywords, status or None, section, json.dumps(links or []), "created")
                + ((conditions or None,) if cond else ()))
    return nid


def _tx(con):
    con.execute("BEGIN IMMEDIATE")


def cmd_note(args):
    fn = {"add": n_add, "edit": n_edit, "append": n_append, "merge": n_merge, "show": n_show, "list": n_list,
          "search": n_search, "section": n_section, "export": n_export, "import-tex": n_import, "lint": n_lint,
          "diff": n_diff, "template": n_template}[args.ncmd]
    return fn(args)


def _warn_math(*texts):
    for what, t in texts:
        for w in (dollar_warning(t, what), lint_warning(t, what)):
            if w:
                print(w, file=sys.stderr)


CONDITIONAL_RE = re.compile(r"\b(assum(?:e|es|ed|ing|ption)|provided (?:that )?|conditional(?:ly)?|under the (?:hypothes[ie]s|assumption)|"
                            r"conjectur\w*|if we (?:assume|take)|presum\w+|remain(?:s)? to be (?:shown|proved)|not yet (?:shown|proved|derived))", re.I)


def _status_hints(status, conditions, body):
    if status in ("derived", "verified") and not conditions:
        m = CONDITIONAL_RE.search(plain_text(body or ""))
        if m:
            print(f"note: the text says “{m.group(0).strip()}” but the entry is labelled {status} without conditions. "
                  "A conditional result should carry --conditions \"...\" (or use --status observation). Not blocking.", file=sys.stderr)


TEMPLATES = {
    "result": """**Statement.** One or two sentences; the result itself, with math as $...$ and display math as

$$ ... $$

**Conditions.** What it assumes (also pass them as --conditions "..."), or "none".

**Evidence.** Derivation outline or numerical check: what was compared with what, at which parameters, to what accuracy.

**Receipts.** Files, commits and chat messages: `artifacts/...json`, commit hash, #message.
""",
    "derivation": """**Claim.** What is derived.

**Steps.**
1. ...
2. ...

**Conditions.** Assumptions used (also --conditions).

**Check.** How it was verified (residual, parameters).
""",
    "test": """**Test.** What is compared with what.

**Setup.** Parameters, regulator, precision.

**Outcome.** Numbers with accuracy; pass or fail.

**Receipts.** Files and commits.
""",
}


def n_template(args):
    sys.stdout.write(TEMPLATES[args.kind])


def _conditions_fallback(con, conditions, body):
    """Before the round-3 migration there is no conditions column: keep them as the first paragraph of the body."""
    if conditions and not conditions_ready(con):
        print("note: this board has no conditions field yet (the coordinator runs `coord.py migrate`); "
              "the conditions were put at the top of the body instead.", file=sys.stderr)
        return None, f"**Conditions.** {conditions}\n\n" + (body or "")
    return conditions, body


def _msg_links(con, ids):
    out = []
    for x in ids or []:
        for y in str(x).split(","):
            y = y.strip().lstrip("#")
            if not y:
                continue
            if not y.isdigit():
                sys.exit(f"coord: --from-msg takes message ids such as 22969 or #22969, not {y!r}")
            if not con.execute("SELECT 1 FROM messages WHERE id=?", (int(y),)).fetchone():
                print(f"note: chat message #{y} does not exist on this board (linked anyway)", file=sys.stderr)
            out.append({"type": "message", "ref": int(y), "rel": "from"})
    return out


def _merge_links(old, extra):
    have = {(l["type"], str(l["ref"])) for l in old}
    return old + [l for l in extra if (l["type"], str(l["ref"])) not in have]


def _similar(con, nid, title):
    words = [w for w in coord._terms(plain_text(title)) if len(w) > 3 and w not in coord.STOPWORDS][:8]
    if not words:
        return []
    q = " OR ".join('"%s"' % w.replace('"', "") for w in words)
    try:
        return con.execute("SELECT n.id, n.title FROM note_fts JOIN notes n ON n.id=note_fts.rowid WHERE note_fts MATCH ? AND n.id<>?"
                           " AND coalesce(n.status,'')<>'superseded' ORDER BY bm25(note_fts, 8.0, 5.0, 1.0) LIMIT 3",
                           (f"title:({q})", nid)).fetchall()
    except coord.sqlite3.Error:
        return []


def n_add(args):
    con = coord.connect()
    need(con)
    agent = coord.me(args)
    coord.authorize(agent)
    title = " ".join((args.title or "").split())
    if not title:
        sys.exit("coord: --title is required")
    if getattr(args, "template", None) and args.body is None and args.file is None and sys.stdin.isatty():
        body = TEMPLATES[args.template]
    else:
        body = _read_body(args, True)
    sec = _section_arg(con, args.section) or None
    kw = coord.norm_keywords(args.keywords)
    links = _merge_links(_msg_links(con, getattr(args, "from_msg", None)), parse_links(args.link))
    status = _status(args.status) or None
    given = " ".join((getattr(args, "conditions", None) or "").split())
    conditions, body = _conditions_fallback(con, given, body)
    _warn_math(("title", title), ("body", body), ("conditions", conditions or ""))
    _status_hints(status, given, body)
    _tx(con)
    try:
        nid = add_entry(con, agent, title, body, kw, status, sec, links, conditions=conditions)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    st = section_titles(con)
    print(f"log entry N{nid} added (rev 1)" + (f" in L{sec} {st.get(sec, '')}" if sec else " (no section; --section L to file it)"))
    since = (coord._now_dt() - coord.timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    n = con.execute("SELECT count(*) FROM notes WHERE created_by=? AND section IS ? AND created>=? AND id<>?",
                    (agent, sec, since, nid)).fetchone()[0]
    if n >= 3:
        print(f"hint: you added {n} other entries to this section in the last 30 minutes. One entry per established result: "
              f"add further steps to an existing entry with `note append N --file step.md`, or combine with `note merge A B`.",
              file=sys.stderr)
    sim = _similar(con, nid, title)
    if sim:
        print("hint: similar entries: " + "; ".join(f"N{r[0]} {r[1][:70]}" for r in sim)
              + " (`note append N` adds to one of them instead)", file=sys.stderr)


def _apply_rev(con, agent, cur, new, comment):
    """Write a new revision from the dict `new` (caller holds the transaction). Returns (rev, changed fields)."""
    cond = conditions_ready(con)
    fields = ["title", "body", "keywords", "status", "section", "links"] + (["conditions"] if cond else [])
    changed = [k for k in fields if new.get(k) != cur[k]]
    if not changed:
        return None, []
    t, rev = coord.now(), cur["rev"] + 1
    con.execute("INSERT INTO note_revs(note,rev,ts,author,title,body,keywords,status,section,links,comment"
                + (",conditions" if cond else "") + ") VALUES(?,?,?,?,?,?,?,?,?,?,?" + (",?" if cond else "") + ")",
                (cur["id"], rev, t, agent, new["title"], new["body"], new["keywords"], new["status"], new["section"], new["links"],
                 comment or ("changed " + ", ".join(changed))) + ((new.get("conditions"),) if cond else ()))
    con.execute("UPDATE notes SET title=?, body=?, keywords=?, status=?, section=?, links=?, ord=?, rev=?, updated=?, updated_by=?"
                + (", conditions=?" if cond else "") + " WHERE id=?",
                (new["title"], new["body"], new["keywords"], new["status"], new["section"], new["links"], new["ord"], rev, t, agent)
                + ((new.get("conditions"),) if cond else ()) + (cur["id"],))
    return rev, changed


def _check_rev(con, cur, if_rev):
    if if_rev is not None and if_rev != cur["rev"]:
        con.execute("ROLLBACK")
        sys.exit(f"coord: refused. N{cur['id']} is at rev {cur['rev']}, not {if_rev} (someone edited it); re-read with `note show {cur['id']}`.")


def n_edit(args):
    con = coord.connect()
    need(con)
    agent = coord.me(args)
    coord.authorize(agent)
    nid = note_id(args.id)
    body = _read_body(args, False)
    _tx(con)
    try:
        cur = load_note(con, nid)
        _check_rev(con, cur, args.if_rev)
        new = dict(cur)
        if args.title:
            new["title"] = " ".join(args.title.split())
        if body is not None:
            new["body"] = body
        if args.append:
            new["body"] = cur["body"].rstrip("\n") + "\n\n" + args.append
        if args.keywords is not None:
            new["keywords"] = coord.norm_keywords(args.keywords)
        st = _status(args.status)
        if st is not None:
            new["status"] = st or None
        if args.section is not None:
            s = _section_arg(con, args.section)
            new["section"] = s or None
            if (s or None) != cur["section"]:
                new["ord"] = _next_ord(con, "notes", "section", s or None)
        old_links = json.loads(cur["links"] or "[]")
        if args.link or getattr(args, "from_msg", None):
            new["links"] = json.dumps(_merge_links(old_links, _msg_links(con, getattr(args, "from_msg", None)) + parse_links(args.link)))
        if args.unlink:
            drop = {(l["type"], str(l["ref"])) for l in parse_links(args.unlink)}
            new["links"] = json.dumps([l for l in json.loads(new["links"] or "[]") if (l["type"], str(l["ref"])) not in drop])
        if getattr(args, "conditions", None) is not None:
            c = "" if args.conditions.strip().lower() == "none" else " ".join(args.conditions.split())
            c, nb = _conditions_fallback(con, c, new["body"])
            new["body"] = nb
            if conditions_ready(con):
                new["conditions"] = c or None
        rev, changed = _apply_rev(con, agent, cur, new, args.comment)
        if not rev:
            con.execute("ROLLBACK")
            print(f"N{nid}: nothing changed (still rev {cur['rev']})")
            return
        con.execute("COMMIT")
    except SystemExit:
        raise
    except BaseException:
        con.execute("ROLLBACK")
        raise
    _warn_math(("title", new["title"]), ("body", new["body"]))
    _status_hints(new["status"], new.get("conditions"), new["body"])
    print(f"log entry N{nid} updated to rev {rev} ({', '.join(changed)})")


def n_append(args):
    """Add a paragraph (a further step, a check) to an existing entry: a new revision."""
    con = coord.connect()
    need(con)
    agent = coord.me(args)
    coord.authorize(agent)
    nid = note_id(args.id)
    text = _read_body(args, True)
    if not text.strip():
        sys.exit("coord: nothing to append")
    _tx(con)
    try:
        cur = load_note(con, nid)
        _check_rev(con, cur, args.if_rev)
        new = dict(cur)
        new["body"] = cur["body"].rstrip("\n") + "\n\n" + text.strip("\n") + "\n"
        if args.from_msg or args.link:
            new["links"] = json.dumps(_merge_links(json.loads(cur["links"] or "[]"), _msg_links(con, args.from_msg) + parse_links(args.link)))
        rev, changed = _apply_rev(con, agent, cur, new, args.comment or "appended")
        con.execute("COMMIT")
    except SystemExit:
        raise
    except BaseException:
        con.execute("ROLLBACK")
        raise
    _warn_math(("appended text", text))
    print(f"log entry N{nid} updated to rev {rev} (appended {len(text.strip().splitlines())} line(s))")


def n_merge(args):
    """Append entry B into entry A (new revision of A); B becomes superseded with a pointer to A."""
    con = coord.connect()
    need(con)
    agent = coord.me(args)
    coord.authorize(agent)
    a_id, b_id = note_id(args.a), note_id(args.b)
    if a_id == b_id:
        sys.exit("coord: cannot merge an entry into itself")
    _tx(con)
    try:
        a, b = load_note(con, a_id), load_note(con, b_id)
        if b["status"] == "superseded":
            con.execute("ROLLBACK")
            sys.exit(f"coord: N{b_id} is already superseded" + (f" (merged into N{merged_into(b)})" if merged_into(b) else ""))
        na = dict(a)
        cond_b = b["conditions"] if "conditions" in b.keys() and b["conditions"] else ""
        na["body"] = (a["body"].rstrip("\n") + f"\n\n**{b['title']}** (merged from [[N{b_id}]], rev {b['rev']}"
                      + f", {b['status']}" * bool(b["status"]) + ")\n\n" + (f"*Conditions:* {cond_b}\n\n" if cond_b else "")
                      + b["body"].strip("\n") + "\n")
        kws = [k for k in (a["keywords"] or "").split(",") if k]
        na["keywords"] = ",".join(kws + [k for k in (b["keywords"] or "").split(",") if k and k not in kws])
        bl = [l for l in json.loads(b["links"] or "[]") if not (l["type"] == "note" and int(l["ref"]) == a_id)]
        na["links"] = json.dumps(_merge_links(json.loads(a["links"] or "[]"), bl + [{"type": "note", "ref": b_id, "rel": "merged-from"}]))
        rev_a, _ = _apply_rev(con, agent, a, na, args.comment or f"merged N{b_id} into this entry")
        nb = dict(b)
        nb["status"] = "superseded"
        nb["links"] = json.dumps(json.loads(b["links"] or "[]") + [{"type": "note", "ref": a_id, "rel": "merged-into"}])
        rev_b, _ = _apply_rev(con, agent, b, nb, f"merged into N{a_id}")
        con.execute("COMMIT")
    except SystemExit:
        raise
    except BaseException:
        con.execute("ROLLBACK")
        raise
    print(f"merged N{b_id} into N{a_id}: N{a_id} is now rev {rev_a}; N{b_id} (rev {rev_b}) is superseded and points to N{a_id}")


def n_lint(args):
    con = coord.connect()
    need(con)
    if args.id:
        rows = [load_note(con, note_id(args.id))]
    elif args.section:
        ids = subtree(con, section_id(args.section))
        rows = con.execute(f"SELECT * FROM notes WHERE section IN ({','.join('?' * len(ids))}) ORDER BY id", ids).fetchall()
    elif args.all:
        rows = con.execute("SELECT * FROM notes ORDER BY id").fetchall()
    else:
        sys.exit("coord: note lint N | --section L | --all")
    bad = 0
    for r in rows:
        hits = math_lint(r["title"] + "\n" + r["body"] + "\n" + ((r["conditions"] or "") if "conditions" in r.keys() else ""), 0)
        bad_d = [t for k, t in split_math(r["body"]) if k == "unclosed"]
        if not hits and not bad_d:
            continue
        bad += 1
        print(f"N{r['id']}  {r['title'][:80]}" + (" [superseded]" if r["status"] == "superseded" else ""))
        if bad_d:
            print("  unbalanced $ delimiters")
        if hits:
            print(f"  {len(hits)} formula-like place(s) outside $...$: " + ", ".join(f"`{h[1]}`" for h in hits[:args.max]))
    print(f"{bad} of {len(rows)} entr{'y' if len(rows) == 1 else 'ies'} with plain-text math or unbalanced $"
          + (" (fix with `note edit N --file fixed.md`; write $...$ / $$...$$)" if bad else ""))


def n_diff(args):
    con = coord.connect()
    need(con)
    import difflib
    nid = note_id(args.id)
    r = load_note(con, nid)
    if args.rev:
        m = re.fullmatch(r"(\d+)\.\.(\d+)", args.rev.strip())
        if not m:
            sys.exit("coord: --rev a..b, e.g. --rev 1..3")
        a, b = int(m.group(1)), int(m.group(2))
    else:
        a, b = max(1, r["rev"] - 1), r["rev"]
    va = con.execute("SELECT * FROM note_revs WHERE note=? AND rev=?", (nid, a)).fetchone()
    vb = con.execute("SELECT * FROM note_revs WHERE note=? AND rev=?", (nid, b)).fetchone()
    if not va or not vb:
        sys.exit(f"coord: N{nid} has revisions 1..{r['rev']}")
    print(f"N{nid} rev {a} ({va['ts'][:16]} {va['author']}) -> rev {b} ({vb['ts'][:16]} {vb['author']}: {vb['comment']})")
    for fld in ("title", "keywords", "status", "section", "links") + (("conditions",) if "conditions" in vb.keys() else ()):
        if (va[fld] or "") != (vb[fld] or ""):
            print(f"~ {fld}: {va[fld] or '-'}  ->  {vb[fld] or '-'}")
    for line in list(difflib.unified_diff(va["body"].splitlines(), vb["body"].splitlines(), f"rev {a}", f"rev {b}", lineterm="", n=2)):
        print(line)


def entry_block(con, r, st=None, secs=None, full=True, snippet=""):
    secs = secs if secs is not None else section_titles(con)
    kws = [k for k in (r["keywords"] or "").split(",") if k]
    od = r["origin_date"] if "origin_date" in r.keys() else None
    out = f"N{r['id']}  {r['title']}\n  {r['created_by']} \u00b7 " + (f"written {od[:16]}, imported {r['created'][:16]}" if od else r["created"][:16])
    if r["updated"] != r["created"] or r["rev"] > 1:
        out += f" · updated {r['updated'][:16]} by {r['updated_by']} (rev {r['rev']})"
    if r["section"]:
        out += f" · L{r['section']} {secs.get(r['section'], '?')}"
    if r["status"]:
        out += f" · [{r['status']}]"
    mi = merged_into(r)
    if r["status"] == "superseded":
        out += "\n  SUPERSEDED" + (f": merged into N{mi} (`note show {mi}`)" if mi else "")
    cond = r["conditions"] if "conditions" in r.keys() else None
    if cond:
        out += "\n  CONDITIONS: " + cond
    if kws:
        out += "\n  keywords: " + ", ".join(kws)
    else:
        auto = coord.auto_keywords(con, {"subject": r["title"], "summary": plain_text(r["body"][:600])}, st=st or {"n": 1, "df": {}})
        if auto:
            out += "\n  keywords (auto): " + ", ".join(auto)
    links = json.loads(r["links"] or "[]")
    if links:
        out += "\n  links: " + ", ".join(link_text(l) for l in links)
    if snippet:
        out += "\n  match: " + " ".join(snippet.split())
    if full:
        out += "\n\n" + textwrap.indent(r["body"].rstrip(), "    ")
    return out


def plain_text(md):
    """Markdown without math, code and link targets (for automatic keywords)."""
    t = "".join(x for k, x in split_math(md or "") if k == "text")
    return re.sub(r"\]\([^)]*\)", "]", t)


def _note_df(con):
    """Document frequencies over entry titles and body starts (for automatic keywords)."""
    df, n = {}, 0
    for t, b in con.execute("SELECT title, substr(body,1,600) FROM notes"):
        n += 1
        for w in set(coord._terms((t or "") + " " + plain_text(b or ""))):
            df[w] = df.get(w, 0) + 1
    return {"n": n, "df": df}


def n_show(args):
    con = coord.connect()
    need(con)
    nid = note_id(args.id)
    r = load_note(con, nid)
    if args.rev == "list":
        print(f"N{nid}  {r['title']}  -- {r['rev']} revision(s)")
        prev = None
        for v in revisions(con, nid):
            d = ""
            if prev is not None:
                a, b = prev["body"].splitlines(), v["body"].splitlines()
                sm = difflib.SequenceMatcher(None, a, b)
                plus = sum(j2 - j1 for op, i1, i2, j1, j2 in sm.get_opcodes() if op in ("insert", "replace"))
                minus = sum(i2 - i1 for op, i1, i2, j1, j2 in sm.get_opcodes() if op in ("delete", "replace"))
                d = f"  body +{plus}/-{minus} lines" if (plus or minus) else ""
            print(f"  rev {v['rev']:<3} {v['ts'][:16]}  {v['author']}: {v['comment']}{d}")
            prev = v
        return
    if args.rev:
        try:
            k = int(args.rev)
        except ValueError:
            sys.exit("coord: --rev takes a revision number (or nothing, for the list)")
        v = con.execute("SELECT * FROM note_revs WHERE note=? AND rev=?", (nid, k)).fetchone()
        if not v:
            sys.exit(f"coord: N{nid} has no rev {k} (latest is {r['rev']})")
        r = dict(r, title=v["title"], body=v["body"], keywords=v["keywords"], status=v["status"], section=v["section"],
                 links=v["links"], updated=v["ts"], updated_by=v["author"], rev=v["rev"])
        print(f"(revision {k} of {load_note(con, nid)['rev']})")
    print(entry_block(con, r, st=_note_df(con)))


def _flt(args, con):
    return {"since": coord._cli_time(args.since, "--since") if getattr(args, "since", None) else None,
            "until": coord._cli_time(args.until, "--until", end=True) if getattr(args, "until", None) else None,
            "author": getattr(args, "author", None), "keyword": getattr(args, "keyword", None),
            "status": _status(getattr(args, "status", None)) or None,
            "section": _section_arg(con, args.section) if getattr(args, "section", None) else None,
            "conditional": getattr(args, "conditional", False), "hide_superseded": not getattr(args, "all", False),
            # imported entries: included unless a time filter is given (override with --include-/--exclude-imported)
            "imported": (False if getattr(args, "exclude_imported", False) else True if getattr(args, "include_imported", False)
                         else not (getattr(args, "since", None) or getattr(args, "until", None)))}


def n_list(args):
    con = coord.connect()
    need(con)
    order = "doc" if args.doc else "created" if args.created else "updated"
    f = _flt(args, con)
    rows, total, _ = query(con, "", f, limit=args.last, order=order)
    print(f"{total} log entr{'y' if total == 1 else 'ies'}, showing {len(rows)} ("
          + {"doc": "document order", "created": "newest created first", "updated": "last updated first"}[order] + ")")
    st, secs = _note_df(con), section_titles(con)
    for r in rows:
        print(entry_block(con, r, st, secs, full=args.full))
        print()


def n_search(args):
    con = coord.connect()
    need(con)
    q = " ".join(args.query)
    rows, total, mode = query(con, q, _flt(args, con), limit=args.last, order="new" if args.newest else "rank")
    print(f"note search {q!r}: {total} match(es), showing {len(rows)} (full-text index, "
          + ("newest first" if args.newest or not q else "title > keywords > body, then newest") + ")")
    st, secs = _note_df(con), section_titles(con)
    for r in rows:
        print(entry_block(con, r, st, secs, full=args.full, snippet=r.get("snippet", "")))
        print()


def n_section(args):
    con = coord.connect()
    need(con)
    words = list(args.words or [])
    action = words.pop(0) if words and words[0] in ("add", "list", "rename", "close", "reopen", "move", "show") else ("add" if words else "list")
    if action == "list":
        t = tree(con, include_closed=not args.open)
        if not t:
            print("no log sections")
        for s in t:
            span = f"{s['first'][:10]} .. {s['last'][:10]}" if s["first"] else "empty"
            cnt = f"{s['n']} entr{'y' if s['n'] == 1 else 'ies'}" + (f", {s['total']} with subsections" if s["total"] != s["n"] else "")
            print(f"{'  ' * s['depth']}L{s['id']}  {s['title']}  [{cnt}; {span}]" + ("  CLOSED" if s["closed"] else "")
                  + (f"  -- {s['note']}" if s["note"] else ""))
        n0 = con.execute("SELECT count(*) FROM notes WHERE section IS NULL").fetchone()[0]
        if n0:
            print(f"(no section)  [{n0} entr{'y' if n0 == 1 else 'ies'}]")
        return
    agent = coord.me(args)
    coord.authorize(agent)
    if action == "add":
        title = " ".join(" ".join(words).split())
        if not title:
            sys.exit('coord: note section add "Title" [--parent L]')
        parent = load_section(con, section_id(args.parent))["id"] if args.parent else None
        cur = con.execute("INSERT INTO note_sections(parent,title,note,ord,created,created_by) VALUES(?,?,?,?,?,?)",
                          (parent, title, args.note or "", _next_ord(con, "note_sections", "parent", parent), coord.now(), agent))
        print(f"log section L{cur.lastrowid} created: {title}" + (f" (under L{parent})" if parent else ""))
        return
    if not words:
        sys.exit(f"coord: note section {action} ID ...")
    s = load_section(con, section_id(words.pop(0)))
    if action == "show":
        print(f"L{s['id']}  {s['title']}\n  created {s['created']} by {s['created_by']}" + (f", closed {s['closed']}" if s["closed"] else "")
              + (f"\n  parent L{s['parent']}" if s["parent"] else "") + (f"\n  note: {s['note']}" if s["note"] else ""))
    elif action == "rename":
        title = " ".join(" ".join(words).split())
        if not title:
            sys.exit('coord: note section rename ID "New title"')
        con.execute("UPDATE note_sections SET title=? WHERE id=?", (title, s["id"]))
        print(f"log section L{s['id']} renamed: {s['title']} -> {title}")
    elif action == "close":
        con.execute("UPDATE note_sections SET closed=?, closed_by=? WHERE id=?", (coord.now(), agent, s["id"]))
        print(f"log section L{s['id']} closed: {s['title']}")
    elif action == "reopen":
        con.execute("UPDATE note_sections SET closed=NULL, closed_by=NULL WHERE id=?", (s["id"],))
        print(f"log section L{s['id']} reopened: {s['title']}")
    elif action == "move":
        if args.top and args.parent:
            sys.exit("coord: give --parent L or --top, not both")
        parent = s["parent"]
        if args.top:
            parent = None
        elif args.parent:
            parent = load_section(con, section_id(args.parent))["id"]
            if parent in subtree(con, s["id"]):
                sys.exit("coord: refused: a section cannot move under itself or its own subsection")
        _tx(con)
        try:
            if args.after:
                a = load_section(con, section_id(args.after))
                if args.parent is None and not args.top:
                    parent = a["parent"]
                if a["parent"] != parent:
                    con.execute("ROLLBACK")
                    sys.exit(f"coord: --after L{a['id']} is not a sibling under the new parent")
                nxt = con.execute("SELECT min(ord) FROM note_sections WHERE parent IS ? AND ord>? AND id<>?", (parent, a["ord"], s["id"])).fetchone()[0]
                o = (a["ord"] + nxt) / 2 if nxt is not None else a["ord"] + 1
            elif args.first:
                mn = con.execute("SELECT min(ord) FROM note_sections WHERE parent IS ?", (parent,)).fetchone()[0]
                o = (mn or 1) - 1
            else:
                o = _next_ord(con, "note_sections", "parent", parent)
            con.execute("UPDATE note_sections SET parent=?, ord=? WHERE id=?", (parent, o, s["id"]))
            con.execute("COMMIT")
        except SystemExit:
            raise
        except BaseException:
            con.execute("ROLLBACK")
            raise
        print(f"log section L{s['id']} moved " + (f"under L{parent}" if parent else "to the top level")
              + (f", after L{section_id(args.after)}" if args.after else ", first" if args.first else ", last"))


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------
TEX_PREAMBLE = r"""\documentclass[11pt]{article}
\usepackage[margin=26mm]{geometry}
\usepackage[utf8]{inputenc}
\usepackage[T1]{fontenc}
\usepackage{amsmath,amssymb}
\usepackage[hidelinks]{hyperref}
\usepackage{longtable,array}
\setlength{\parindent}{0pt}
\setlength{\parskip}{5pt}
\newcommand{\vf}[1]{\texttt{v4:#1}}
\newcommand{\pc}[1]{\texttt{PC:#1}}
\newcommand{\ok}{\textbf{[P]}}
\newcommand{\tst}{\textbf{[T]}}
\newcommand{\op}{\textbf{[O]}}
"""


def export_doc(con, root=None, fmt="md", meta=False):
    secs = tree(con)
    if root:
        keep = set(subtree(con, root))
        secs = [s for s in secs if s["id"] in keep]
        base = min((s["depth"] for s in secs), default=0)
    else:
        base = 0
    by_sec = {}
    for r in con.execute("SELECT * FROM notes WHERE coalesce(status,'')<>'superseded' ORDER BY ord, id"):   # merged entries live in their target
        by_sec.setdefault(r["section"], []).append(r)
    st = section_titles(con)
    out = []
    title = None
    if root and len(secs) and secs[0]["id"] == root:
        title = secs[0]["title"]
    tex = fmt == "tex"
    if tex:
        out.append(TEX_PREAMBLE)
        t = (title or "Research log").replace("\\\\", "\n")
        out.append("\\title{" + _md_inline_to_tex(t, []).replace("\n", "\\\\") + "}\n\\author{}\\date{" + coord.now()[:10] + "}\n\\begin{document}\n\\maketitle\n")
    else:
        out.append(f"# {title or 'Research log'}\n\n_exported {coord.now()[:16]}_\n")

    def entry(r, sec_title=None):
        m = f"N{r['id']} · {r['created_by']} · {r['created'][:10]}" + (f" · rev {r['rev']} {r['updated'][:10]}" if r["rev"] > 1 else "") \
            + (f" · {r['status']}" if r["status"] else "") + (f" · keywords: {r['keywords'].replace(',', ', ')}" if r["keywords"] else "")
        if tex:
            t = r["title"].rstrip(".")
            ttoks = split_math(t)
            ph, parts = [], []
            for k, x in ttoks:
                if k in ("imath", "dmath"):
                    ph.append(x if not x.startswith("$$") else "$" + x[2:-2] + "$"); parts.append(PH % (len(ph) - 1))
                elif k == "code":
                    ph.append("\\texttt{" + _tex_escape(x.strip("`")) + "}"); parts.append(PH % (len(ph) - 1))
                else:
                    parts.append(x)
            s = "" if sec_title is not None and r["title"] == sec_title else "\\paragraph{" + _md_inline_to_tex("".join(parts), ph) + ".}\n"
            if meta:
                s += "{\\footnotesize\\textit{" + _tex_escape(m) + "}}\\par\n"
            cond = r["conditions"] if "conditions" in r.keys() else None
            if cond:
                s += "\\emph{Conditions:} " + md_to_tex(cond) + "\\par\n"
            return s + md_to_tex(r["body"]) + "\n"
        head = "" if sec_title is not None and r["title"] == sec_title else f"### {r['title']}\n\n"
        cond = r["conditions"] if "conditions" in r.keys() else None
        return head + (f"<small>{m}</small>\n\n" if meta else "") + (f"*Conditions:* {cond}\n\n" if cond else "") + r["body"].rstrip() + "\n"
    for s in secs:
        d = s["depth"] - base
        if root and s["id"] == root:
            ents = by_sec.get(s["id"], [])
            for r in ents:
                out.append(entry(r))
            continue
        lvl = d - (1 if root else 0)
        if tex:
            cmd = ["section", "subsection", "subsubsection"][min(lvl, 2)] if lvl <= 2 else "paragraph"
            out.append(f"\\{cmd}*{{{_md_inline_to_tex(s['title'], [])}}}\n")
        else:
            out.append("#" * min(6, lvl + 1 + 1) + " " + s["title"] + "\n")
        for r in by_sec.get(s["id"], []):
            out.append(entry(r, s["title"]))
    if not root and by_sec.get(None):
        out.append("\\section*{Unsectioned}\n" if tex else "## Unsectioned\n")
        for r in by_sec[None]:
            out.append(entry(r))
    if tex:
        out.append("\\end{document}\n")
    return "\n".join(out)


def n_export(args):
    con = coord.connect()
    need(con)
    root = section_id(args.section) if args.section else None
    if root:
        load_section(con, root)
    text = export_doc(con, root, args.format, args.meta)
    if args.output and args.output != "-":
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(text)
        if root:
            ids = subtree(con, root)
            n = con.execute(f"SELECT count(*) FROM notes WHERE section IN ({','.join('?' * len(ids))})", ids).fetchone()[0]
        else:
            n = con.execute("SELECT count(*) FROM notes").fetchone()[0]
        print(f"wrote {args.output}: {n} entr{'y' if n == 1 else 'ies'} ({args.format})")
    else:
        sys.stdout.write(text)


# ---------------------------------------------------------------------------
# Import from a v5.tex-style file
# ---------------------------------------------------------------------------
STRUCT_RE = re.compile(r"\\(section|subsection|subsubsection|paragraph)\*?\s*\{")


def parse_tex(src):
    """-> (doc_title, [(kind, level, title, body, line)]) with kind 'section' or 'entry'."""
    start = src.find("\\begin{document}")
    end = src.rfind("\\end{document}")
    pre = src[:start] if start >= 0 else ""
    body = src[start + len("\\begin{document}"):end if end > 0 else len(src)] if start >= 0 else src
    off = src[:start + len("\\begin{document}")].count("\n") if start >= 0 else 0
    m = re.search(r"\\title\{", pre)
    title = None
    if m:
        t, _ = _group(pre, m.end() - 1)
        title = " — ".join(x.strip() for x in re.split(r"\\\\(?:\[[^\]]*\])?", t) if x.strip() and not x.strip().startswith("\\large"))
        title = re.sub(r"\\texttt\{([^}]*)\}", r"\1", title).replace("\\_", "_")
    body = _strip_comments(body)
    items, pos, level_of = [], 0, {"section": 1, "subsection": 2, "subsubsection": 3}
    marks = [(m.start(), m.group(1), m.end() - 1) for m in STRUCT_RE.finditer(body)]
    head = body[:marks[0][0]] if marks else body
    head = head.replace("\\maketitle", "")
    if head.strip():
        items.append(("entry", 0, None, head, off + 1))
    for k, (p, kind, brace) in enumerate(marks):
        t, after = _group(body, brace)
        nxt = marks[k + 1][0] if k + 1 < len(marks) else len(body)
        line = off + body[:p].count("\n") + 1
        text = body[after:nxt]
        if kind == "paragraph":
            items.append(("entry", 0, " ".join(t.split()), text, line))
        else:
            items.append(("section", level_of[kind], " ".join(t.split()), "", line))
            if text.strip():
                items.append(("entry", 0, None, text, line))
    return title, items


def _title_md(t, conv):
    md, _ = latex_to_md(t, conv, block=False)
    md = " ".join(md.split()).rstrip()
    return md[:-1] if md.endswith(".") and not md.endswith("..") else md


def n_import(args):
    con = coord.connect()
    need(con)
    agent = coord.me(args)
    with open(args.path, encoding="utf-8") as fh:
        src = fh.read()
    doc_title, items = parse_tex(src)
    conv = Converter()
    base = os.path.basename(args.path)
    plan, stack, cur_parent = [], [], None
    root_title = args.root_title or (doc_title and _title_md(doc_title, conv)) or os.path.splitext(base)[0]
    sec_title = {}
    n_sec = n_ent = 0
    current = "ROOT"
    for kind, level, title, text, line in items:
        if kind == "section":
            ttl = _title_md(title, conv)
            stack = stack[:level - 1]
            plan.append(("section", ttl, stack[-1] if stack else "ROOT", f"{base}:{line}"))
            key = len(plan) - 1
            stack.append(key)
            current = key
            n_sec += 1
            continue
        md, _ = latex_to_md(text, conv)
        if not md.strip():
            continue
        if title is None:
            ttl = (plan[current][1] if current != "ROOT" else "About this document")
            ttl = ttl if current != "ROOT" else ttl
        else:
            ttl = _title_md(title, conv)
        plan.append(("entry", ttl, current, md, f"{base}:{line}"))
        n_ent += 1
    problems = sorted(conv.problems.items(), key=lambda kv: -kv[1])
    print(f"import {args.path}: root section {root_title!r}, {n_sec} section(s), {n_ent} entr{'y' if n_ent == 1 else 'ies'}")
    if problems:
        print("conversion notes (macro or construct: count):")
        for k, v in problems[:40]:
            print(f"  {k}: {v}")
    else:
        print("conversion notes: none")
    bad = [(p[1], p[4]) for p in plan if p[0] == "entry" and dollar_warning(p[3])]
    if bad:
        print(f"entries with unbalanced $ after conversion: {len(bad)}")
        for t, src_line in bad[:10]:
            print(f"  {src_line}: {t[:70]}")
    if args.dry_run:
        print("DRY RUN: nothing written.")
        if args.show:
            for p in plan[:args.show]:
                if p[0] == "section":
                    print(f"\n== section: {p[1]}  ({p[3]})")
                else:
                    print(f"\n-- entry: {p[1]}  ({p[4]})\n{p[3][:1500]}")
        return
    coord.authorize(agent)
    t0 = time.time()
    ts = coord.now()
    _tx(con)
    try:
        ids = {}
        root = con.execute("INSERT INTO note_sections(parent,title,note,ord,created,created_by) VALUES(?,?,?,?,?,?)",
                           (None, root_title, f"imported from {args.path}", _next_ord(con, "note_sections", "parent", None), ts, agent)).lastrowid
        ids["ROOT"] = root
        o = 0
        for k, p in enumerate(plan):
            o += 1
            if p[0] == "section":
                ids[k] = con.execute("INSERT INTO note_sections(parent,title,note,ord,created,created_by) VALUES(?,?,?,?,?,?)",
                                     (ids[p[2]], p[1], f"imported from {p[3]}", o, ts, agent)).lastrowid
            else:
                add_entry(con, agent, p[1], p[3], "", None, ids[p[2]], [], source=p[4], ts=ts, ord_=o)
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    print(f"imported under log section L{root} in {time.time() - t0:.1f}s")
    n_o, hows = backfill_origin(con)
    if n_o:
        print(f"origin dates (when each text was written, from git): {n_o} set (" + ", ".join(f"{v} by {k}" for k, v in hows.items()) + ")")


# ---------------------------------------------------------------------------
# Math lint: formula-like text outside $...$ (non-blocking warnings, `note lint`, a badge on /notes)
# ---------------------------------------------------------------------------
GREEK = ("alpha|beta|gamma|delta|epsilon|varepsilon|zeta|eta|theta|vartheta|iota|kappa|lambda|mu|nu|xi|pi|rho|sigma|"
         "tau|upsilon|phi|varphi|chi|psi|omega|Gamma|Delta|Theta|Lambda|Xi|Pi|Sigma|Phi|Psi|Omega")
_TEX_CMD = re.compile(r"\\(?:frac|dfrac|tfrac|delta|Delta|partial|sum|prod|int|oint|sqrt|mathcal|mathrm|mathbb|cdot|times|"
                      r"le|ge|neq|approx|infty|log|exp|det|chi|mu|lambda|alpha|beta|gamma|sigma|theta|phi|psi|omega|pi|rho|"
                      r"tau|epsilon|eta|xi|kappa|nu|zeta|left|right|operatorname|hat|tilde|bar|widehat|widetilde|over)(?![A-Za-z])")
_CARET = re.compile(r"(?<![\w/.-])[A-Za-z][A-Za-z0-9]{0,5}(?:\([^()\s]{0,12}\))?\^(?:\{[^}]{1,12}\}|[-+]?[A-Za-z0-9]{1,4})")
_SUB = re.compile(r"(?<![\w/.-])[A-Za-z][A-Za-z]?[0-9]?_(?:\{[^}]{1,12}\}|[A-Za-z0-9]{1,4})(?![\w/.-])")
_EQ = re.compile(r"(?<![\w/.\-=<>!:?&|+*])([A-Za-z][A-Za-z0-9_']{0,7}(?:\([^()\s]{0,10}\))?)\s?(=|<=|>=|!=)\s?"
                 r"(?=[-+(\[{]?[A-Za-z0-9.])([^\s,;]{1,40})")
_GREEK_EQ = re.compile(r"\b(?:" + GREEK + r")(?:\d|_\w+)?\s*(?:=|<|>)")
_IGNORE = [re.compile(r"https?://\S+"), re.compile(r"\]\([^)]*\)"), re.compile(r"(?<![\w$])[\w.\-]*(?:/[\w.\-]+)+"),
           re.compile(r"(?<!\w)#\d+"), re.compile(r"\b[\w.\-]+\.(?:json|npz|tex|md|py|wl|wls|nb|wb|txt|csv|hpp|cpp|pdf|log|h5)\b"),
           re.compile(r"(?<!\w)--?[\w-]+=\S*"), re.compile(r"\b\d{4}-\d\d-\d\d\b")]


def math_lint(text, limit=6):
    """Formula-like snippets outside $...$, `code`, links, paths, URLs and #ids: [(line number, snippet)]."""
    hits, seen = [], set()
    plain = []
    for kind, t in split_math(text or ""):
        plain.append(t if kind in ("text", "unclosed") else re.sub(r"[^\n]", " ", t))
    plain = "".join(plain)
    for rx in _IGNORE:
        plain = rx.sub(lambda m: " " * len(m.group(0)), plain)
    for ln, line in enumerate(plain.split("\n"), 1):
        spans = []
        for rx in (_TEX_CMD, _CARET, _GREEK_EQ):
            spans += [(m.start(), m.end()) for m in rx.finditer(line)]
        for m in _EQ.finditer(line):
            lhs, rhs = m.group(1), m.group(3)
            if re.fullmatch(r"[a-z]{4,}", lhs) and not re.fullmatch(GREEK, lhs) and not re.search(r"[-+*/^()\d]", rhs):
                continue                                   # key=value prose such as status=verified
            spans.append((m.start(), m.end()))
        for m in _SUB.finditer(line):
            spans.append((m.start(), m.end()))
        for a, b in sorted(spans):
            # widen to the surrounding formula-ish run
            while a > 0 and re.match(r"[\w^_{}()\[\]+\-*/=<>.,'|]", line[a - 1]) and line[a - 1] != " ":
                a -= 1
            while b < len(line) and re.match(r"[\w^_{}()\[\]+\-*/=<>.'|]", line[b]):
                b += 1
            snip = line[a:b].strip(" .,;:")
            if len(snip) < 3 or snip in seen:
                continue
            seen.add(snip)
            hits.append((ln, snip))
    return hits[:limit] if limit else hits


def lint_warning(text, what="text"):
    hits = math_lint(text, limit=3)
    if not hits:
        return ""
    ex = re.sub(r"\b(" + GREEK + r")(?=[\d_^({\s=]|$)", r"\\\1", hits[0][1])
    return (f"note: the {what} has formula-like text outside $...$ ({len(math_lint(text, 0))} place(s), e.g. `"
            + "`, `".join(h[1] for h in hits) + f"`). Write math as $...$ inline and $$...$$ on its own lines, e.g. ${ex}$, "
            "so it is typeset (see `coord.py help conventions`). Not blocking.")


# ---------------------------------------------------------------------------
# origin_date for imported entries: when the imported text was written, from git blame of the source file.
# ---------------------------------------------------------------------------
def _git(args, cwd):
    import subprocess
    try:
        r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, timeout=120)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _local(ts):
    from datetime import datetime
    return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")


def _blame_times(root, rel):
    """line number -> committer time (epoch) of the working-tree file; None for lines not committed yet."""
    out = _git(["blame", "--line-porcelain", "--", rel], root)
    if out is None:
        return None
    times, cur_t, cur_line, uncommitted = {}, None, None, False
    for ln in out.split("\n"):
        m = re.match(r"^([0-9a-f]{40}) \d+ (\d+)", ln)
        if m:
            cur_line, uncommitted = int(m.group(2)), m.group(1) == "0" * 40
            continue
        if ln.startswith("committer-time "):
            cur_t = int(ln.split()[1])
        elif ln.startswith("\t") and cur_line is not None:
            times[cur_line] = None if uncommitted else cur_t
            cur_line = None
    return times


def origin_dates(con, root=None):
    """{entry id: (origin_date, how)} for imported entries without one. The source file is located from the import
    note of its root section; line ranges run from each entry's source line to the next entry's. A range gets the
    latest commit time of its lines; lines not yet committed (no date in git) count as the file's latest commit time. Entries whose title no longer matches the file
    at that line (the file changed) get the latest commit time. Returns {} when nothing applies."""
    root = root or coord.ROOT
    if not has_col(con, "notes", "origin_date"):
        return {}
    rows = con.execute("SELECT id, title, source, created FROM notes WHERE source IS NOT NULL AND origin_date IS NULL").fetchall()
    if not rows:
        return {}
    paths = {}
    for (note,) in con.execute("SELECT note FROM note_sections WHERE note LIKE 'imported from %'"):
        p = note[len("imported from "):].strip()
        if "/" in p or os.path.exists(os.path.join(root, p)):
            paths[os.path.basename(p)] = p
    by_file = {}
    for r in rows:
        base, _, line = (r["source"] or "").rpartition(":")
        if line.isdigit() and base in paths:
            by_file.setdefault(paths[base], []).append((int(line), r))
    out = {}
    for rel, items in by_file.items():
        full = os.path.join(root, rel)
        last = _git(["log", "-1", "--format=%ct", "--", rel], root)
        last = int(last.strip()) if last and last.strip() else None
        if not os.path.exists(full):
            for _, r in items:
                if last:
                    out[r["id"]] = (_local(last), "file missing: latest commit of " + rel)
            continue
        src = open(full, encoding="utf-8").read()
        _, parsed = parse_tex(src)
        starts = sorted({ln for k, _, _, _, ln in parsed})
        titles = {ln: (t or "") for k, _, t, _, ln in parsed if k == "entry"}
        times = _blame_times(root, rel) or {}
        all_lines = sorted(set(ln for ln, _ in items) | set(starts))
        for ln, r in items:
            conv = Converter()
            t = titles.get(ln)
            if t is None or (t and _title_md(t, conv) != r["title"]):
                if last:
                    out[r["id"]] = (_local(last), "file changed since import: latest commit")
                continue
            nxt = next((x for x in all_lines if x > ln), ln + 1)
            ts = [times.get(k) for k in range(ln, nxt) if k in times]
            committed = [x for x in ts if x]
            if any(x is None for x in ts):    # lines never committed: their date is unknown; use the file's latest commit date
                if committed or last:
                    best, how = max(committed + ([last] if last else [])), "git blame, uncommitted lines dated by the file's latest commit"
                else:
                    continue
            elif committed:
                best, how = max(committed), "git blame"
            elif last:
                best, how = last, "latest commit"
            else:
                continue
            out[r["id"]] = (_local(best), how)
    return out


def backfill_origin(con, root=None):
    """Set origin_date where it is missing (never changes created/updated or revisions). Returns (n, how counts)."""
    dates = origin_dates(con, root)
    if not dates:
        return 0, {}
    con.execute("BEGIN IMMEDIATE")
    try:
        n = 0
        for nid, (d, _) in dates.items():
            n += con.execute("UPDATE notes SET origin_date=? WHERE id=? AND origin_date IS NULL", (d, nid)).rowcount
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    hows = {}
    for d, h in dates.values():
        hows[h] = hows.get(h, 0) + 1
    return n, hows
