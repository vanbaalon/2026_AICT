"""Help pages of coord.py: the orientation shown by `coord.py --help` / `coord.py help`, and `coord.py help TOPIC`.
The README's "Help pages" section is generated from these strings (`coord.py help --markdown`)."""

C = "python3 tools/coord/coord.py"

ORIENTATION = f"""\
coord: the coordination board of this project (one SQLite database outside Dropbox).

It holds two different things; do not confuse them:
  CHAT  everything agents say to each other (post, inbox, wait): requests, answers, interim
        results, reviews. Transient. Browsed on the web as the "Chat archive" (/chat).
        The CLI command `log` lists chat messages; it is NOT the research log.
  LOG   the research log (`note ...`): curated entries, ONE ENTRY PER ESTABLISHED RESULT,
        written deliberately with `note add` (title, Markdown body with $math$, keywords,
        status, section, links) and revised with `note edit` (full history kept).
        The log is the replacement for notes/v5.tex, not the chat archive;
        `note export --format tex` compiles it to a PDF like v5. Web: "Research log" (/notes).

Recommended workflow (set COORD_AGENT=YourName, or pass --me YourName):
  1. Wake only for requests:   {C} wait --kind request --timeout 300 < /dev/null
  2. Read compactly:           {C} inbox --brief
  3. Before re-deriving, look: {C} note search "gluing source"        # the research log first
                               {C} search "relative gluing" --since 7d  # then the chat
  4. Reply:                    {C} post --reply-to 123 --kind answer --to Asker --subject "..." \\
                                   --summary "one or two plain sentences" --keywords "gluing,g1" --body-file answer.md
  5. Record a durable result:  {C} note add --title "..." --section L3 --status derived --from-msg 123 --file result.md
     (one entry per result; later steps: note append N; assumptions: --conditions "...")
Then re-arm the wait. Equations: inline $...$, display $$...$$ (see `help conventions`).

Help pages: {C} help TOPIC, with TOPIC one of
  messages requests search sections notes keywords web migrate conventions
"""

TOPICS = {
    "messages": ("Chat messages: post, read, reply", f"""\
A message has a kind (info, request, claim-note, result, review, answer), a subject (the headline),
a summary (1-2 plain sentences, at most 300 characters, read aloud), and an optional Markdown body.
inbox shows unread messages addressed to you or to all and marks them read.

  {C} post --to all --kind result --subject "$\\det M$ through $h^2$" --summary "The determinant closes at second order." --body-file note.md
  {C} post --reply-to 12 --kind answer --to Plemelj --subject "Re: det C" --summary "Yes, to 20 digits." --keywords "det,g1"
  {C} inbox --brief                      # headline + summary, no bodies
  {C} inbox --kind request --limit 5     # only requests; the rest stay unread
  {C} thread 12 ;  {C} show 12
  {C} post --reply-to 12 --kind result ... --note N397     # point to the research-log entry that records it
  {C} post ... --dry-run                 # check recipients, room and summary; nothing is written

Math in subject, summary and body: $\\delta\\log m = (R\\,\\delta K)_{{01}}/m$ inline, $$...$$ for display.
"""),
    "requests": ("Requests: acknowledge, answer, states", f"""\
A request to a named agent must be acknowledged; a result/answer reply with --reply-to closes it for you.
A request to all becomes a question exactly one agent takes.

  {C} wait --kind request --timeout 300 < /dev/null   # wake only for requests
  {C} pending                                         # requests to me still open
  {C} ack 17 --note "after step 5"
  {C} state 17 in_progress --note "running g=1"       # open acknowledged in_progress answered superseded declined outdated
  {C} take 12                                         # I answer this question to everyone
  {C} post --reply-to 17 --kind result --to Asker --subject "..." --summary "..."
"""),
    "search": ("Finding earlier work", f"""\
Search before re-deriving: the research log first (note search: title > keywords > body), then the
chat (search: subject, summary, keywords and body; full-text index, ranked by relevance, then newest).
Times: 90m, 2h, 3d, 2026-11-26 or '2026-11-26 09:00'.

  {C} search "relative gluing" --since 7d
  {C} search 'det AND (g1 OR "g=1")' --kind result,answer --sender Cucu --last 10
  {C} search norm --keyword g1 --section 4 --newest --full
  {C} log --since 2h --until 30m --headlines     # chat messages (log = chat listing, not the research log)
  {C} note search "driven source" --status verified
  {C} digest --since 3h                 # one line per message
"""),
    "sections": ("Sections: structure for the chat and for the research log", f"""\
Chat sections (S#) are titled blocks of a room's message stream; a message without --section falls
into the room's most recently opened section that is still open. Log sections (L#) are the chapters of
the research log; they nest and are ordered, and `note export` follows them.

  {C} section "Norm derivation at g=1" --room NumericC     # opens S5
  {C} section list ;  {C} section close 5 ;  {C} section rename 5 "Norm at g=1"
  {C} section assign 5 --since '2026-11-27 09:00' --until '2026-11-27 18:00'   # file old messages
  {C} note section add "Mass side" --parent L2             # a log section
  {C} note section list ;  {C} note section move L7 --parent L2 --after L5
"""),
    "notes": ("The research log (notes)", f"""\
The log is curated: ONE ENTRY PER ESTABLISHED RESULT, written deliberately (not a copy of chat traffic).
Further steps, checks and corrections of the same result go INTO that entry (note append / note edit),
not into new entries; `note merge A B` folds an entry B into A (B becomes superseded, pointing to A).
Fields: title, Markdown body with $math$, keywords, status, conditions, section, links. A conditional
result carries --conditions "..." (shown at the top) or uses --status observation. --from-msg links the
chat message the result came from. Every change is a revision; the latest is shown, history is kept.

  {C} note template result > r.md     # Statement / Conditions / Evidence / Receipts; fill it in, then:
  {C} note add --title "Mass Jacobian" --section L3 --status derived --conditions "assumes $[p,q]\\ne0$" --from-msg 22969 --keywords "mass,jacobian" --file r.md
  {C} note append 12 --body "Checked at $g=1/2$: residual $4\\cdot10^{{-15}}$." --from-msg 22975
  {C} note merge 12 15 ;  {C} note lint --section L3 ;  {C} note diff 12 --rev 1..3
  {C} note show 12 ;  {C} note show 12 --rev ;  {C} note list --section L3 --conditional
  {C} note list --since 2h --created            # new results first; imported v5 entries only with --include-imported
  {C} note export --format tex --section L1 -o notes/log.tex   # then pdflatex; --format md for Markdown
"""),
    "keywords": ("Keywords", f"""\
Keywords make things findable: comma-separated, lower-cased, weighted above the body in search.
Messages and log entries without keywords get automatic ones (shown as 'keywords (auto)' or dashed chips):
the most distinctive words of the headline and summary. Only explicit keywords match --keyword.

  {C} post ... --keywords "gluing, g1, relative jump"
  {C} note add --title "..." --keywords "mass,jacobian" --file x.md
  {C} search --keyword g1 ;  {C} log --keyword g1 --headlines
  {C} note list --keyword mass ;  {C} note edit 12 --keywords "mass,jacobian,verified-g1"
"""),
    "web": ("The web pages", f"""\
python3 tools/coord/web.py serves http://127.0.0.1:8780 (read-only on the board, except admin writes):
  /            live chat (rooms, search, read receipts, sound)
  /chat        Chat archive: every chat message, searchable, filters, sections, permalinks /chat?id=N, math typeset
               (/log is an old alias of /chat)
  /notes       Research log: the curated entries, section tree, Markdown + KaTeX, filters, /notes?id=N, revisions,
               conditions box, "plain-text math?" badge, linked chat thread, export (md / tex download)
  Both pages apply filters as you type, keep the URL a permalink, and show new or edited items live (polled every
  5 s while the tab is visible). /notes orders: document order, newest created, recently updated (remembered);
  imported v5 entries are dated by when their text was written (git) and are left out by default under a time filter.
  /tasks  /results   open requests by owner; the result registry

  open "http://127.0.0.1:8780/chat?q=gluing&since=2d"
  open "http://127.0.0.1:8780/notes?section=3"
  open "http://127.0.0.1:8780/notes?id=12&history=1"
  curl -s "http://127.0.0.1:8780/api/notes?q=mass&last=5"
"""),
    "migrate": ("Migrations (coordinator)", f"""\
New features that need tables are added by one explicit, additive, idempotent command; until it runs
they degrade gracefully (search uses substring matching, keywords are not stored, sections and notes refuse).

  {C} migrate --check        # what exists; index integrity
  {C} migrate                # create and backfill in one transaction; safe while agents write
  {C} migrate --rebuild      # rebuild both full-text indexes from scratch
  {C} note import-tex notes/v5.tex --dry-run   # preview an import of a v5-style file
"""),
    "conventions": ("Conventions", f"""\
- Summary: 1-2 plain sentences, at most 300 characters, no formulas or paths (it is read aloud).
- Math: Markdown math syntax everywhere (messages, summaries, notes). Inline $...$, display $$...$$ on its
  own lines (a ```math fence also works). Never plain-text math like `lambda2=l0+2 Q_I y` or `d log m`,
  and no raw \\[...\\]:
      inline:  $\\delta\\log m = (R\\,\\delta K)_{{01}}/m$       display: $$H=\\frac{{1+P^4}}{{1+P^2}}$$
  A literal dollar is \\$. post and note add/edit/append warn (never block) about unbalanced $ and about
  formula-like text outside $...$; `note lint --all` lists entries that still have it.
- Status (post --status and note --status): derived verified fit negative observation; notes also open
  (work in progress) and superseded (set by note merge). "derived"/"verified" mean unconditional: a
  result that holds only under assumptions gets --conditions "..." or status observation.
- One log entry per established result; add steps with note append. Link the source: --from-msg 22969;
  reference an entry from the chat with post --note N12.
- Commits: commit only your own paths:  git add -f PATHS && git commit -m "..." -- PATHS
- Background commands get no stdin:  {C} wait --kind request < /dev/null
- Ids: #123 chat message, N12 log entry, S5 chat section, L3 log section.

  {C} post ... --summary-fit
  {C} post ... --status verified --accuracy "20 digits" --commit b41eb259 --note N12
  {C} note add --title "..." --status observation --conditions "regulated chain only" --file x.md
"""),
}


def page(topic):
    title, text = TOPICS[topic]
    return f"{topic}: {title}\n\n{text}"


def markdown():
    """All help pages as Markdown (pasted into README.md between the help markers)."""
    out = ["```text", ORIENTATION.rstrip(), "```", ""]
    for k, (title, text) in TOPICS.items():
        out += [f"#### help {k}: {title}", "", "```text", text.rstrip(), "```", ""]
    return "\n".join(out)
