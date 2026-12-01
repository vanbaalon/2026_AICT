#!/usr/bin/env python3
"""Refuse to publish anything that identifies a bot, a chat or a person.

Scans the files git would commit (or, outside git, every file) for:
  - Telegram bot tokens            123456789:AAH...
  - Telegram supergroup/channel ids -100xxxxxxxxxx
  - files that must stay in the user's config dir (config.json, state.json, *.sqlite)
A line containing `secret-scan: ignore` is skipped. Exit code 1 on any hit.
Used by .githooks/pre-commit and by CI.
"""
import os, re, subprocess, sys

PATTERNS = {
    "Telegram bot token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "Telegram chat id": re.compile(r"(?<![\w.])-100\d{10}\b"),
}
FORBIDDEN_NAMES = re.compile(r"(^|/)(config\.json|state\.json|aict\.sqlite[^/]*|[^/]*\.sqlite(-wal|-shm)?|\.env)$")
SKIP_DIRS = {".git", "__pycache__", ".venv", "build", "dist"}


def files(root, staged):
    try:
        cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"] if staged else ["git", "ls-files", "-co", "--exclude-standard"]
        out = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True).stdout
        return [f for f in out.splitlines() if f]
    except (OSError, subprocess.CalledProcessError):
        found = []
        for d, dirs, fs in os.walk(root):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            found += [os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/") for f in fs]
        return found


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    hits = []
    for f in files(root, "--staged" in sys.argv):
        if FORBIDDEN_NAMES.search(f):
            hits.append(f"{f}: this file belongs in the user's config folder, never in the repository")
            continue
        try:
            with open(os.path.join(root, f), encoding="utf-8", errors="ignore") as fh:
                for n, line in enumerate(fh, 1):
                    if "secret-scan: ignore" in line:
                        continue
                    for what, rx in PATTERNS.items():
                        if rx.search(line):
                            hits.append(f"{f}:{n}: looks like a {what}")
        except OSError:
            pass
    if hits:
        print("check_secrets: refusing — possible secrets or private identifiers:\n  " + "\n  ".join(hits))
        sys.exit(1)
    print("check_secrets: clean")


if __name__ == "__main__":
    main()
