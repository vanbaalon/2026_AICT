"""The team's private research repository: shared files, distributed by git.

Every machine keeps a clone (`aict repo link PATH`). The ARCHIVIST machine
(exactly one per team) stores files posted in the group under
`files/<topic>/<date>-<name>`, commits and pushes; every bridge pulls
periodically (fast-forward only, so it never rewrites anyone's work). With
bus=git the repository also carries the agents' bus (`.aict/bus/`).
"""
import os, re, shutil, subprocess


class Repo:
    def __init__(self, br):
        self.br = br
        self.path = os.path.abspath(os.path.expanduser(br.cfg["repo_path"]))
        self.warned = False

    def git(self, *args, check=True):
        p = subprocess.run(["git", "-C", self.path] + list(args), capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if check and p.returncode != 0:
            raise RuntimeError(f"git {args[0]}: {(p.stderr or p.stdout).strip()[:300]}")
        return p.stdout.strip()

    def pull(self):
        before = self.git("rev-parse", "HEAD", check=False)
        p = subprocess.run(["git", "-C", self.path, "pull", "--ff-only", "-q"], capture_output=True, text=True,
                           stdin=subprocess.DEVNULL)
        if p.returncode == 0 and before:
            after = self.git("rev-parse", "HEAD", check=False)
            if after and after != before:
                self.announce(before, after)
        if p.returncode != 0 and not self.warned:
            self.warned = True
            self.br.log(f"research repo: pull failed ({(p.stderr or '').strip()[:200]}); resolve it in {self.path}")
        elif p.returncode == 0:
            self.warned = False

    def announce(self, before, after):
        """Others' new work in the shared repository, one line per commit (bus traffic left out). One bridge says it:
        the archivist or the relay, and only when GitHub notices (which already cover pushes) are off."""
        br, cfg = self.br, self.br.cfg
        if not getattr(br, "bot", None) or not (cfg.get("archivist") or cfg.get("relay")) or getattr(br, "github", None):
            return
        log = self.git("log", "--no-merges", "--format=%h%x09%an%x09%s", f"{before}..{after}", "--", ".", ":(exclude).aict",
                       check=False)
        lines = [l.split("\t", 2) for l in log.splitlines() if l.count("\t") == 2]
        if not lines:
            return
        files = self.git("diff", "--name-only", before, after, "--", ".", ":(exclude).aict", check=False).splitlines()
        text = "📦 shared repository: " + "; ".join(f"{a}: {s[:80]}" for _, a, s in lines[:5]) + \
               (f" (+{len(lines) - 5} more)" if len(lines) > 5 else "") + \
               ("\n" + ", ".join(files[:6]) + (f" … {len(files)} files" if len(files) > 6 else "") if files else "")
        try:
            br.bot.send(br.chat, text[:3900], thread=br.topics.special_thread("GitHub"))
        except Exception as e:                                     # never let a notice break the pull
            br.log(f"repo notice not sent: {e}")

    def commit_push(self, paths, message):
        self.git("add", "--", *paths)
        if self.git("diff", "--cached", "--name-only"):
            self.git("commit", "-q", "-m", message)
        for attempt in range(3):
            p = subprocess.run(["git", "-C", self.path, "push", "-q"], capture_output=True, text=True, stdin=subprocess.DEVNULL)
            if p.returncode == 0:
                return self.git("rev-parse", "--short", "HEAD")
            self.git("pull", "--rebase", "-q", check=False)     # someone pushed meanwhile; our commit only adds files
        raise RuntimeError("push failed: " + (p.stderr or "").strip()[:200])

    def store(self, src, rel, message):
        rel = rel.replace(os.sep, "/")
        dest = os.path.join(self.path, rel)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(src, dest)
        return rel, self.commit_push([rel], message)


def origin_slug(path):
    """owner/name of a GitHub remote, or ''."""
    try:
        url = subprocess.run(["git", "-C", path, "remote", "get-url", "origin"], capture_output=True, text=True).stdout.strip()
    except OSError:
        return ""
    m = re.search(r"github\.com[:/]([^/]+/[^/]+?)(\.git)?$", url)
    return m.group(1) if m else ""
