"""GitHub in the chat, without a webhook server.

The archivist's bridge polls the team repository with the `gh` CLI (using its
owner's existing `gh auth login`) and posts one line per event into a "GitHub"
topic: pushes, pull requests, issues, comments, reviews, releases, and CI runs
that failed (or recovered). `/issue Title` in the group opens an issue.
Events are also recorded on the local board (addressed to `telegram`, so they
are history for the agents without waking them).
"""
import json, shutil, subprocess

from . import access as A
from .repo import origin_slug


def make(br):
    cfg = br.cfg
    if not cfg.get("archivist"):
        return None
    slug = cfg.get("github_repo") or (origin_slug(cfg["repo_path"]) if cfg.get("repo_path") else "")
    if not slug:
        return None
    if not shutil.which("gh"):
        br.log("GitHub notices need the gh CLI (https://cli.github.com) and `gh auth login`")
        return None
    return GitHub(br, slug)


class GitHub:
    def __init__(self, br, slug):
        self.br, self.slug = br, slug

    def api(self, path):
        p = subprocess.run(["gh", "api", path], capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if p.returncode != 0:
            raise RuntimeError(f"gh api {path}: {(p.stderr or '').strip()[:200]}")
        return json.loads(p.stdout or "[]")

    def poll(self):
        try:
            events = self.api(f"repos/{self.slug}/events?per_page=30")
            runs = self.api(f"repos/{self.slug}/actions/runs?per_page=10&status=completed").get("workflow_runs", [])
        except (RuntimeError, ValueError) as e:
            self.br.log(f"github: {e}")
            return
        lines = []
        last = A.kv_get("gh_last_event")
        if events:
            newest = max(int(e["id"]) for e in events)
            if last is not None:
                for e in sorted(events, key=lambda e: int(e["id"])):
                    if int(e["id"]) > last:
                        line = fmt(e)
                        if line:
                            lines.append(line)
            A.kv_set("gh_last_event", newest)
        last_run = A.kv_get("gh_last_run")
        prev_ok = A.kv_get("gh_last_conclusion", "success")
        if runs:
            for r in sorted(runs, key=lambda r: r["id"]):
                if last_run is not None and r["id"] > last_run:
                    ok = r.get("conclusion") == "success"
                    if not ok or prev_ok != "success":
                        lines.append(f"{'✅' if ok else '❌'} CI {r.get('name')} on {r.get('head_branch')}: "
                                     f"{r.get('conclusion')} {r.get('html_url')}")
                    prev_ok = r.get("conclusion")
            A.kv_set("gh_last_run", max(r["id"] for r in runs))
            A.kv_set("gh_last_conclusion", prev_ok)
        if lines:
            self.announce(lines)

    def announce(self, lines):
        br = self.br
        thread = br.topics.special_thread("GitHub")
        text = f"[{self.slug}]\n" + "\n".join(lines)
        br.bot.send(br.chat, text[:4000], thread=thread)
        from .bridge import post_to_coord
        try:
            post_to_coord(br.cfg, "GitHub", "\n".join(lines), to=br.cfg["bridge_agent"],
                          section=br.topics.section_for_thread(thread), subject=f"[GitHub] {lines[0][:90]}",
                          summary=f"{len(lines)} GitHub event(s) in {self.slug}.")
        except RuntimeError as e:
            br.log(f"github -> coord: {e}")

    def create_issue(self, title, who):
        p = subprocess.run(["gh", "issue", "create", "-R", self.slug, "--title", title,
                            "--body", f"Opened from the team's Telegram group by {who}."],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return f"🐞 {p.stdout.strip()}" if p.returncode == 0 else f"issue not created: {(p.stderr or '').strip()[:300]}"


def fmt(e):
    a, p, t = (e.get("actor") or {}).get("login", "?"), e.get("payload") or {}, e.get("type")
    if t == "PushEvent":
        commits = p.get("commits") or []
        n = p.get("size", len(commits))
        msg = (commits[-1]["message"].splitlines()[0] if commits else "")[:100]
        return f"⬆ {a} pushed {n} commit{'s' if n != 1 else ''} to {(p.get('ref') or '').split('/')[-1]}" + (f": {msg}" if msg else "")
    if t == "PullRequestEvent":
        pr = p.get("pull_request") or {}
        action = "merged" if p.get("action") == "closed" and pr.get("merged") else p.get("action")
        return f"🔀 {a} {action} PR #{pr.get('number')}: {pr.get('title')} {pr.get('html_url')}"
    if t == "IssuesEvent":
        i = p.get("issue") or {}
        return f"🐞 {a} {p.get('action')} issue #{i.get('number')}: {i.get('title')} {i.get('html_url')}"
    if t == "IssueCommentEvent":
        i, c = p.get("issue") or {}, p.get("comment") or {}
        return f"💬 {a} on #{i.get('number')}: {(c.get('body') or '').strip()[:200]} {c.get('html_url')}"
    if t == "PullRequestReviewEvent":
        pr, r = p.get("pull_request") or {}, p.get("review") or {}
        return f"👀 {a} reviewed PR #{pr.get('number')} ({r.get('state')})"
    if t == "ReleaseEvent":
        return f"🏷 {a} {p.get('action')} release {(p.get('release') or {}).get('tag_name')}"
    if t == "CreateEvent" and p.get("ref_type") in ("branch", "tag"):
        return f"🌱 {a} created {p.get('ref_type')} {p.get('ref')}"
    return None
