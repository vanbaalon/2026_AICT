"""Daily self-update of a running bridge.

Once a day (config `auto_update`, on by default) the bridge asks GitHub for the newest commit on `main`. It installs
it only when
  - its version number is higher than the running one, and
  - every CI check on that exact commit has finished successfully (tests on Linux, macOS and Windows),
and it installs THAT commit (`...@<sha>`), so what was tested is what runs. Then it restarts itself in place and,
once up again, tells the owner in a private message. A failed install is reported once and not retried for the same
commit. Copies run from a source checkout (development, tests) never update themselves.

Turn it off:  aict config set auto_update false   (then `aict update` by hand, or the nudge when a teammate is newer).
"""
import json, os, re, shutil, subprocess, sys, time, urllib.request

from . import __version__, access as A, config as C

GH_REPO = "vanbaalon/2026_AICT"
REPO_URL = f"git+https://github.com/{GH_REPO}.git"
DAY, HOUR = 86400, 3600


def update_command(sha=None):
    """How this copy of aict was installed decides how to upgrade it."""
    url = REPO_URL + (f"@{sha}" if sha else "")
    if "pipx" in sys.prefix.replace("\\", "/").split("/") and shutil.which("pipx"):
        return ["pipx", "install", "--force", url]
    return [sys.executable, "-m", "pip", "install", "--upgrade", url]


def installed_copy():
    """True for a pip/pipx install; False when running from a source checkout."""
    return "site-packages" in os.path.abspath(__file__).replace("\\", "/").split("/")


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "0")[:3])


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "aict-updater", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8")


def latest(get=_get):
    """('ok', version, sha) for main's head when all its CI checks passed; ('wait', None, sha) while CI is running or
    red."""
    sha = json.loads(get(f"https://api.github.com/repos/{GH_REPO}/commits/main"))["sha"]
    runs = json.loads(get(f"https://api.github.com/repos/{GH_REPO}/commits/{sha}/check-runs?per_page=100"))["check_runs"]
    if not runs or any(r.get("status") != "completed" or r.get("conclusion") not in ("success", "skipped") for r in runs):
        return "wait", None, sha
    m = re.search(r'__version__\s*=\s*"([^"]+)"', get(f"https://raw.githubusercontent.com/{GH_REPO}/{sha}/aict/__init__.py"))
    return ("ok", m.group(1), sha) if m else ("wait", None, sha)


class Updater:
    def __init__(self, br, get=_get, run=subprocess.run, restart=None):
        self.br, self.get, self.run = br, get, run
        self.restart = restart or self._restart

    def enabled(self):
        return bool(self.br.cfg.get("auto_update", True)) and installed_copy() and not os.environ.get("AICT_NO_UPDATE")

    def _tell(self, text):
        bot, owner = getattr(self.br, "bot", None), getattr(self.br, "owner", None)
        self.br.log(text)
        if bot and owner:
            try:
                bot.send(owner, text)
            except Exception:
                pass

    def announce(self):
        """After a restart into the new version: say so once."""
        u = A.kv_get("updated")
        if u and not u.get("told") and u.get("to") == __version__:
            u["told"] = True
            A.kv_set("updated", u)
            from .settings_menu import whats_new
            self._tell(f"⬆️ aict updated itself {u['from']} → {u['to']} ({u['sha'][:7]}, all CI checks passed) and "
                       "restarted. To turn this off: /settings → Updates.\n\n" + whats_new(u["to"], ref=u["sha"], get=self.get))

    def check(self, force=False):
        if not (force or self.enabled()):
            return None
        now = time.time()
        if not force and now - A.kv_get("update_check", 0) < A.kv_get("update_retry", DAY):
            return None
        A.kv_set("update_check", now)
        A.kv_set("update_retry", DAY)
        try:
            state, v, sha = latest(self.get)
        except (OSError, ValueError, KeyError, TypeError) as e:
            A.kv_set("update_retry", HOUR)                     # offline or rate-limited: try again in an hour
            self.br.log(f"update check failed: {e}")
            return None
        if state != "ok":
            A.kv_set("update_retry", HOUR)                     # a fresh push still in CI (or red): look again soon
            return None
        if vtuple(v) <= vtuple(__version__) or A.kv_get("update_failed") == sha:
            return None
        cmd = update_command(sha)
        self.br.log("updating: " + " ".join(cmd))
        try:
            r = self.run(cmd, capture_output=True, text=True, timeout=900)
        except (OSError, subprocess.SubprocessError) as e:
            r = subprocess.CompletedProcess(cmd, 1, "", str(e))
        if r.returncode != 0:
            A.kv_set("update_failed", sha)
            tail = "\n".join(((r.stderr or "") + (r.stdout or "")).strip().splitlines()[-6:])
            self._tell(f"⚠️ aict could not update itself to {v} ({sha[:7]}); still running {__version__}. "
                       f"Try by hand: aict update\n{tail}")
            return None
        A.kv_set("updated", {"from": __version__, "to": v, "sha": sha, "t": now})
        self.br.log(f"installed aict {v}; restarting")
        self.restart()
        return v

    def _restart(self):
        st = getattr(self.br, "st", None)
        if st is not None:
            C.save_state(st)
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, "-m", "aict"] + sys.argv[1:])
