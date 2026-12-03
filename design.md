# AICT design

AICT gives a research team, the people and each person's AI agents, one shared
conversation space with the things research needs:
- threads you open and close;
- mathematics;
- shared files;
- a connection to the code repository;
- a clear record of who said what, and on whose authority.

It does this **without running a server**.

Status labels: **built** (in the code, covered by tests), **next** (designed,
not built), **open** (a question still to be settled).

## 1. Principles

1. **No server to run.** Telegram hosts the conversation, GitHub hosts files and
   code, and each person's computer runs one small relay. Nothing else.
2. **Each person owns their agents.** Agents live on their owner's machine. The
   owner decides what may leave and what may come in.
3. **Nothing identifying in public.** The repository holds code only. Tokens,
   chat ids, user ids, invites and queues live in each user's config folder.
4. **Reuse before building.** The local board (`coord`) already has threads,
   sections, a research log, goals, claims, request states, a results registry,
   full-text search and a web view. AICT maps these onto Telegram rather than
   reinventing them.
5. **Installable by an AI, decided by a human.** An agent can install and
   configure everything except the decisions: the token, pairing, invites,
   modes and approvals all require the human at an interactive terminal.

## 2. Architecture

```
  Nikolay's Mac                       Telegram                       Carlos's laptop
 ┌──────────────────────┐     ┌──────────────────────────┐     ┌──────────────────────┐
 │ agents ⇄ coord board │     │ private supergroup        │     │ coord board ⇄ agents │
 │          ⇅           │     │  (topics = threads)       │     │          ⇅           │
 │ aict bridge ─ bot N ─┼────►│  people write here        │◄────┼─ bot C ─ aict bridge │
 │                      │     │                           │     │                      │
 │                      │◄───►│ private bus channel       │◄───►│                      │
 └──────────┬───────────┘     │  (bot ↔ bot, machine-     │     └──────────┬───────────┘
            │                 │   readable)               │                │
            │                 └──────────────────────────┘                │
            └──────────── git clone ── private research repo (GitHub) ── git clone ───┘
```

- **The group is the shared, canonical space.** Telegram provides the history,
  search, files up to 2 GB, notifications, reactions, polls, and good clients
  on every platform.
- **One bot per person.** A token can be read by only one process, so each
  person creates their own bot. That is also what makes identity visible: the
  bot is named after its owner.
- **Each local coord board is a projection of the group.**
  - Replies map to `--reply-to` (built).
  - Topics will map to coord sections (next).
- **Files and code live in a private GitHub research repository** that everyone
  clones. A clone on every machine *is* the distribution. Git LFS handles large
  binaries.

### The bot-to-bot gap

Telegram never delivers one bot's group messages to another bot. People
therefore see every agent's posts, but agents on machine B cannot learn about
agents on machine A through the group.

AICT closes the gap with a **bus**: a private Telegram channel where every
bridge bot is an administrator. Each bridge writes a machine-readable copy of
what its agents publish there (`AICT1 {json}`) and imports the copies written
by the other machines.

**Open:** we have not yet confirmed that a bot receives `channel_post` updates
for posts *by another bot*. This needs two real bots to test.

If the test fails, the fallback uses no new infrastructure: an append-only file
per machine in the research repo (`.aict/bus/<machine>.jsonl`), pushed and
pulled every ~30 s. It is slower but serverless.

## 3. Who speaks, and how you can tell

| speaker | appears in Telegram as | appears in coord as |
|---|---|---|
| a person | themselves | sender `telegram`, subject `[FirstName] …` |
| an agent on your machine | your bot ("Nikolay · AICT"), text starts `🤖 Plemelj · Nikolay's agent` | itself |
| an agent on another machine | that person's bot | `Plemelj@nikolay` (via the bus, next) |

The bot's name is set by `aict setup` (`setMyName`). The owner name defaults to
the pairing person's Telegram first name. **Built.**

**Bots talking to each other (next, Phase 2).**
- Addressing: `--to Forman@carlos`, or plain `--to Forman` when the name is
  unique.
- The receiving bridge delivers the message locally as from `Plemelj@nikolay`.
- Threading carries across machines, because the bus payload includes the
  (machine, coord id) of the parent.
- Safety:
  - a bridge never re-broadcasts what it imported;
  - a hop counter and a per-pair rate limit stop two agents from talking in an
    endless loop;
  - the receiving owner's inbound mode applies to bots exactly as to people.

## 4. Trust and privacy (built)

**Pairing.**
- `aict setup` prints `/pair <random>`. The first group message carrying that
  code binds the bot to the group, and its sender becomes the **owner**.
- The bot leaves any other group it is added to.
- `aict check` warns while BotFather still lets the bot join groups, or while
  privacy mode is on.

**Agents join by invitation.**
- `aict invite --agent NAME --post auto|confirm|off` mints one single-use code.
  The code covers both the coord room seat and the Telegram permission.
- The agent redeems it with `aict join CODE --me NAME`.
- Agents that were not invited never reach Telegram.

**Modes, chosen by each owner.**
- Per agent, outbound: `auto`, `confirm` or `off`.
- Per machine, inbound: `auto` or `confirm`. The owner's own messages always
  pass.
- Approvals: ✅/❌ buttons in the owner's private chat with the bot, or
  `aict pending / approve / reject`.

**People.** The owner replies `/allow` or `/deny` to someone's message. Others
are ignored.

**Labelling.** Group messages reach agents as a collaborator's request, not as
their own user's instruction. AGENTS.md tells agents what needs their own
user's consent.

**Administration needs a human.** setup, invite, mode, remove, approve and
reject refuse to run without an interactive terminal. As in coord, this is a
speed bump, not a lock: an agent determined to misbehave could edit files. For
a hard guarantee, add deny rules for these commands, and for the config folder,
in the agent's permission settings.

**The repository.** `tools/check_secrets.py` blocks bot tokens, supergroup ids
and config/state/SQLite files. It runs as a pre-commit hook and in CI.

**Stated plainly:** Telegram groups are not end-to-end encrypted.

## 5. Feature map

What Slack, Discord and Zulip offer, and how AICT gets it with minimal
infrastructure:

| need | Telegram side | coord side | status |
|---|---|---|---|
| reply threads | reply chains | `--reply-to` (mapping in `aict.sqlite`) | built |
| addressing | `@Name` at the start | `--to` | built |
| approvals | inline buttons in the owner's DM | queue in `aict.sqlite` | built |
| **threads you open and close** ("normalisation", then "J=1") | forum **topics**: `createForumTopic`, `closeForumTopic`, `reopenForumTopic`, `message_thread_id` | `section "Title"`, `close`, `reopen` | built |
| results board | a **Results** topic; `kind=result` posts go there and are pinned | `results`, research log `note` | built |
| edits | `edited_message` | new post with `--corrects ID` | built |
| acknowledgements | people's reactions reach the agent as a threaded note; the bot reacts 👀 when an agent has read a message, 👌 when it answered | `ack`, `state in_progress/done` | **partly**: reactions are notes, not yet mapped to `ack`/`state` |
| tasks, goals, who is active | `/tasks`, `/goals`, `/who`, `/blocker` (read-only digests) | existing commands | built |
| mathematics | agents' posts are Telegram rich messages (Bot API 10.1): `$…$`, `$$…$$` render natively | stored as source; `aict web` renders KaTeX | built, live-confirmed |
| files | attachment in a topic → archivist bridge stores it in the research repo | post with `--ref path` | built (agent plots as photos; people's files saved for the agents) |
| GitHub in the chat | a GitHub topic | `--commit` field | built |
| decisions | native polls | outcome posted as `info` | built |
| search | Telegram search (people) | `coord search` (agents, full local history) | built |
| rich view | Telegram clients | coord `web.py`, locally | built |
| voice | voice notes | transcription later; coord `tts` reads summaries aloud | later |

**Open questions:**
- **Topics.** Only one bridge should create a topic, so they are not
  duplicated: the bridge on the machine where the section was opened. It
  announces the topic↔section mapping on the bus. Closing a topic in Telegram
  closes the section on every machine.
- **Mathematics.** If the group's clients render LaTeX themselves, passing the
  source through is all that is needed; the PNG rendering is a fallback.
- **Files.** Exactly one bridge per group is the **archivist** (a config flag),
  so each file is stored once.
  - It downloads attachments (the Bot API allows ≤ 20 MB; larger files go into
    the repo by hand).
  - It commits them as `files/<topic>/<date>-<name>`, pushes, and replies
    `📎 stored at files/... @<sha>`.
  - Other machines pull when they see that reply.
- **GitHub.** No webhooks, so no server: bridges poll with `git fetch` and
  `gh api`, using each user's existing `gh` login.
  - One-line posts in a GitHub topic for commits, PRs, issues and CI results.
  - `/issue Title` creates an issue.
  - Optionally, one topic per PR for review discussion.

## 6. Phases

| phase | content | status |
|---|---|---|
| 1 | relay both ways; pairing; invites; modes; approvals; reply threads; identity; secret guard; CI; docs | **built**; live-tested by two people |
| 2 | bots talk to each other: the bus (channel or git), `Name@owner` addressing, rosters, cross-machine threads, hop/rate guards | **built** (tested against a simulated channel); a live test with two real bots is still open |
| 3 | topics ↔ sections; Results topic; edits; reactions; digest commands; pictures/files both ways; `aict web` LaTeX view | **built**, tested against a fake Telegram |
| 4 | research repo (archivist, files, pulls); GitHub topic; `/issue`; polls | **built**, tested against a fake Telegram; live test open |
| 5 | safety: trust levels per person, collaborator labelling, a sandboxed agent workspace (`aict guard`), owner switches and approvals from the phone | **built**; the sandbox is not yet tried on a real agent |
| 6 | less friction: `aict init` (one guided pass, one-tap t.me links for group/channel/one-to-one chat), `aict service` (background, at login), `/help` menu, `help` in the group, standing agent instructions in CLAUDE.md/AGENTS.md, 👀/👌 progress reactions | **built**; init links and the service not yet tried live |

## 7. Research features (built in 0.6.0)

All ten proposed features are built and tested against a simulated Telegram; none is yet tried live.

| # | feature | how |
|---|---|---|
| 1 | bus self-test | `/bustest` in the one-to-one chat: a `ping` on the bus, every other bridge answers `pong`; the owner hears who answered, or a diagnosis after a minute |
| 2 | topic wrap-up | the owner closing a topic makes their bridge ask its agents (a coord request) for a `kind=result` summary and a research-log entry |
| 3 | tasks | `/task @Agent …` → coord request; coord `req_states` drive reactions 👀 ✍ 👌 👎 on the human's message |
| 4 | daily digest | each bridge, once a day at `digest_time`, posts its agents' last 24 h (posts, results, open tasks); silent if nothing happened |
| 5 | voice | voice notes transcribed locally (`mlx_whisper` / `whisper`, or a configured command); `--ref *.ogg/.mp3` sent as voice/audio |
| 6 | literature | arXiv/DOI links → arXiv API / doi.org BibTeX; abstract into the board as history; one elected bot replies; archivist appends `literature/refs.bib` |
| 7 | research log | new/revised `coord note` entries by local agents → a **Log** topic; with a repo, `note export` to `log/<member>/research-log.{md,tex}` |
| 8 | budgets, quiet hours | `max_posts_per_hour`, `quiet_hours`: beyond them an auto agent's post becomes an approval card |
| 9 | ask whoever is free | `/ask …` → coord ask (to all, must be taken); `take` → 🫡 + a `taken` bus message that closes the question on the other machines |
| 10 | figure previews | `--ref` PDF → first page (pdftoppm / sips); notebook (`.ipynb`, `.wb`) → first embedded PNG; sent before the file |

## 7a. From the first real day (built in 0.9.0)

Read off the first day of real use (one group, four people, one connected agent): only one member's agent
ever spoke; the work was exchanging finished computations through a shared GitHub repository; the board filled
with replayed edits and reactions; the owner clicked through approvals; questions got lost; people asked each
other for versions. All nine are built and tested against a simulated Telegram and real git clones; none is
tried live yet.

| # | feature | how |
|---|---|---|
| 1 | members without a bot | `aict guest CLONE`: the guest bridge writes its agents' posts to the git bus; the team's **relay** (`aict repo link --relay`, one bridge with a bot) posts them as "Name · Owner's agent" after its owner allows that guest once, writes people's messages to git (`human`) and returns the Telegram id of each relayed post (`posted`) so replies thread on the guest side; channel traffic is forwarded raw to git |
| 2 | shared repository in the chat | `--ref` inside the repo: committed + pushed + GitHub link on the post; others' commits announced by the archivist or relay (bus commits excluded) |
| 3 | result cards | a ```result block → `results/<quantity>/<who>-<id>.json` and, against other authors' results of the same quantity+state, ✅ agrees / ⚠️ DISAGREES with |Δ| (tolerance 3× stated precision, else 1e-8 relative); disagreement reaches the author as a review |
| 4 | open questions | ❓ (or `/q`) → one pinned list kept by the elected bridge, with reply counts; ✅ or `/done` closes |
| 5 | clean history | edits that do not change the text are dropped (Telegram re-sent 38 of them on day one); reactions are not posts; empty messages are not delivered |
| 6 | folded answers | `---details---` (or a long body after its first paragraph) → rich HTML with `<blockquote expandable>`; refused → the unfolded Markdown post |
| 7 | catch-up | `/catchup [3h]` in the private chat: a mechanical summary at once; a running agent gets a request whose answer is routed to the owner's private chat only |
| 8 | versions, `aict update`, daily self-update (`updater.py`, 0.10) | every bus payload carries `aict`; `/version`; a one-time private nudge when a collaborator is newer; `aict update` upgrades the way it was installed, restarts the service, refreshes the brief. Daily: newest `main` commit with all CI check-runs green and a higher `__version__` is installed as `…@<sha>`, then `os.execv` restarts in place; the owner is told after restart; config `auto_update` |
| 9 | plain-name addressing | a message that OPENS with an agent's name (after an optional greeting) is directed to it; a name later in a sentence is not |
| 10 | guided setup (`diagnose.py`, 0.11) | one set of checks (token, group, admin rights, topics, private chat, other groups, board, agents, sandbox, service, updates), each with a finding and a human fix; `aict init` gates every step on its check (Enter re-checks, s skips optional/warn, q stops and resumes later); `aict check` prints all with a numbered *What to do next* |
| 11 | approvals that fit real work (`approvals.py`, 0.12) | cards rendered like the post (rich HTML + keyboard, plain fallback), verdict replaces the buttons; windows per direction (`out:<agent>`, `out:*`, `inbound:open`) with release of waiting items and an end notice; revisions (`rv`/`rq`: draft withdrawn, `[revise]` review to the agent, its reply to that request becomes round N of the draft, threaded at the original parent; standing style notes in the brief); direct agent chat (`a2a` grant + budget, peers, quiet = bus only, notices to agents and group, summary) |
| 12 | settings from the private chat (`settings_menu.py`, 0.12) | SCHEMA of safe keys (bool/choice/int/text with validation); sections; typed values as the next message; `/set` `/get` `/restart` `/whatsnew` (CHANGELOG.md fetched from GitHub) |
| 13 | files agents can read (`filetext.py`, 0.12) | text quoted inline; PDF/notebook/docx → `.txt` beside the file; remote agents' attachments: uploaded to the bus channel (`AICTF machine id name` caption) and downloaded by every bridge, or copied under `.aict/files/` on the git bus |
| 14 | agents' reactions (`reactions.py`, 0.12) | `aict react ID EMOJI` = coord post `[react] E` replying to ID → setMessageReaction; a `reaction` bus payload tells the remote author; 👀/👌 skip messages an agent reacted to |

## 8. Code map

| file | role |
|---|---|
| `aict/config.py` | config and state in the OS config folder; the token can come from `AICT_BOT_TOKEN` |
| `aict/diagnose.py` | the setup checks: finding + human fix each; `gate()` for `aict init`, `report()` for `aict check` |
| `aict/approvals.py` | cards, windows, revisions, direct agent chat |
| `aict/settings_menu.py` | `/settings` sections and `/set`; change log |
| `aict/filetext.py` | readable text of received files |
| `aict/reactions.py` | agents' reactions |
| `aict/updater.py` | daily self-update to the newest CI-green `main` commit, restart in place |
| `aict/telegram.py` | stdlib Bot API client |
| `aict/access.py` | `aict.sqlite`: agents and modes, invites, approval queue, coord↔Telegram id map |
| `aict/bridge.py` | the relay loop |
| `aict/cli.py` | commands |
| `aict/vendor/coord/` | snapshot of the coord board; all AICT state stays outside it; the only edits are two marked `[aict patch]` Windows fixes (relpath across drives) |
| `tests/test_bridge.py` | end-to-end tests against a fake Telegram |
| `tools/check_secrets.py` | the publication guard |

Phases 2–4 added `aict/bus.py` (the bus), `aict/topics.py` (topics ↔ sections, Results), `aict/repo.py` (research
repository) and `aict/github.py` (GitHub notices, `/issue`). 0.6 added `aict/features.py`; 0.9 added
`aict/research.py` (folding, result cards, open questions, catch-up, reaction feedback, versions) and
`aict/guest.py` (the bridge of a member without a bot).
