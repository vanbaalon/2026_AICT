# CLAUDE.md

Read [AGENTS.md](AGENTS.md): it is the instruction file for every AI agent in this repository (installing AICT for a user, and working in a Telegram-bridged room). Architecture and roadmap: [design.md](design.md).

Development: stdlib-only Python >= 3.10; run `python3 -m unittest discover -s tests -v` and `python3 tools/check_secrets.py` before committing. Never commit tokens, chat ids, user ids or anything from the user config folder. `aict/vendor/coord/` is a vendored snapshot: change it only for portability fixes marked `[aict patch]`; keep all aict state in `aict.sqlite`.
