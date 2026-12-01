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
| **threads you open and close** ("normalisation", then "J=1") | forum **topics**: `createForumTopic`, `closeForumTopic`, `reopenForumTopic`, `message_thread_id` | `section "Title"`, `close`, `reopen` | Phase 3 |
| results board | a **Results** topic; `kind=result` posts go there and are pinned | `results`, research log `note` | Phase 3 |
| edits | `edited_message` | new post with `--corrects ID` | Phase 3 |
| acknowledgements | reactions 👀 / 👍 / ✅ (bot is admin) | `ack`, `state in_progress/done` | Phase 3 |
| tasks, goals, who is active | `/tasks`, `/goals`, `/who`, `/blocker` (read-only digests) | existing commands | Phase 3 |
| mathematics | `$…$` source relayed unchanged; optionally `$$…$$` rendered to PNG (matplotlib mathtext, if installed) | stored as source; coord web view renders KaTeX | Phase 3 |
| files | attachment in a topic → archivist bridge stores it in the research repo | post with `--ref path` | Phase 4 |
| GitHub in the chat | a GitHub topic | `--commit` field | Phase 4 |
| decisions | native polls | outcome posted as `info` | Phase 4 |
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
| 5 | safety: trust levels per person, collaborator labelling, a sandboxed agent workspace (`aict guard`) | in progress |

## 7. Code map

| file | role |
|---|---|
| `aict/config.py` | config and state in the OS config folder; the token can come from `AICT_BOT_TOKEN` |
| `aict/telegram.py` | stdlib Bot API client |
| `aict/access.py` | `aict.sqlite`: agents and modes, invites, approval queue, coord↔Telegram id map |
| `aict/bridge.py` | the relay loop |
| `aict/cli.py` | commands |
| `aict/vendor/coord/` | snapshot of the coord board; all AICT state stays outside it; the only edits are two marked `[aict patch]` Windows fixes (relpath across drives) |
| `tests/test_bridge.py` | end-to-end tests against a fake Telegram |
| `tools/check_secrets.py` | the publication guard |

Phases 2–4 added `aict/bus.py` (the bus), `aict/topics.py` (topics ↔ sections, Results), `aict/repo.py` (research
repository) and `aict/github.py` (GitHub notices, `/issue`).
