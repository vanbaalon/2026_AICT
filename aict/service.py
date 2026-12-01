"""`aict service`: run the bridge in the background and start it at login, so nobody has to keep a terminal open.

macOS   a launchd agent  ~/Library/LaunchAgents/ai.aict.bridge.plist   (log: ~/Library/Logs/aict-bridge.log)
Linux   a systemd user unit  ~/.config/systemd/user/aict-bridge.service  (log: journalctl --user -u aict-bridge)
Windows a Task Scheduler task "aict-bridge" at logon                   (log: %LOCALAPPDATA%\\aict\\bridge.log)
"""
import os, subprocess, sys

LABEL = "ai.aict.bridge"


def _cmd():
    return [sys.executable, "-m", "aict", "bridge"]


def _run(args, check=False):
    return subprocess.run(args, capture_output=True, text=True)


def paths():
    if sys.platform == "darwin":
        return {"unit": os.path.expanduser(f"~/Library/LaunchAgents/{LABEL}.plist"),
                "log": os.path.expanduser("~/Library/Logs/aict-bridge.log")}
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return {"unit": "aict-bridge (Task Scheduler)", "log": os.path.join(base, "aict", "bridge.log")}
    return {"unit": os.path.expanduser("~/.config/systemd/user/aict-bridge.service"), "log": "journalctl --user -u aict-bridge"}


def install():
    p = paths()
    env = {k: os.environ[k] for k in ("AICT_CONFIG", "PATH") if os.environ.get(k)}
    if sys.platform == "darwin":
        args = "".join(f"<string>{a}</string>" for a in _cmd())
        envs = "".join(f"<key>{k}</key><string>{v}</string>" for k, v in env.items())
        plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array>{args}</array>
<key>EnvironmentVariables</key><dict>{envs}<key>PYTHONUNBUFFERED</key><string>1</string></dict>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>30</integer>
<key>StandardOutPath</key><string>{p['log']}</string><key>StandardErrorPath</key><string>{p['log']}</string>
</dict></plist>
"""
        os.makedirs(os.path.dirname(p["unit"]), exist_ok=True)
        os.makedirs(os.path.dirname(p["log"]), exist_ok=True)
        _run(["launchctl", "unload", p["unit"]])
        with open(p["unit"], "w", encoding="utf-8") as f:
            f.write(plist)
        r = _run(["launchctl", "load", "-w", p["unit"]])
        return r.returncode == 0, r.stderr.strip()
    if os.name == "nt":
        os.makedirs(os.path.dirname(p["log"]), exist_ok=True)
        tr = " ".join(f'"{a}"' for a in _cmd()) + f' >> "{p["log"]}" 2>&1'
        r = _run(["schtasks", "/Create", "/F", "/SC", "ONLOGON", "/TN", "aict-bridge", "/TR", f'cmd /c {tr}'])
        if r.returncode == 0:
            _run(["schtasks", "/Run", "/TN", "aict-bridge"])
        return r.returncode == 0, (r.stderr or r.stdout).strip()
    unit = f"""[Unit]
Description=AICT Telegram bridge
After=network-online.target

[Service]
ExecStart={' '.join(_cmd())}
Restart=always
RestartSec=30
Environment=PYTHONUNBUFFERED=1
{''.join(f'Environment={k}={v}{chr(10)}' for k, v in env.items())}
[Install]
WantedBy=default.target
"""
    os.makedirs(os.path.dirname(p["unit"]), exist_ok=True)
    with open(p["unit"], "w", encoding="utf-8") as f:
        f.write(unit)
    _run(["systemctl", "--user", "daemon-reload"])
    r = _run(["systemctl", "--user", "enable", "--now", "aict-bridge"])
    return r.returncode == 0, r.stderr.strip()


def stop():
    if sys.platform == "darwin":
        return _run(["launchctl", "unload", paths()["unit"]]).returncode == 0
    if os.name == "nt":
        return _run(["schtasks", "/End", "/TN", "aict-bridge"]).returncode == 0
    return _run(["systemctl", "--user", "stop", "aict-bridge"]).returncode == 0


def start():
    if sys.platform == "darwin":
        return _run(["launchctl", "load", "-w", paths()["unit"]]).returncode == 0
    if os.name == "nt":
        return _run(["schtasks", "/Run", "/TN", "aict-bridge"]).returncode == 0
    return _run(["systemctl", "--user", "start", "aict-bridge"]).returncode == 0


def uninstall():
    stop()
    if sys.platform == "darwin":
        try:
            os.remove(paths()["unit"])
        except FileNotFoundError:
            pass
    elif os.name == "nt":
        _run(["schtasks", "/Delete", "/F", "/TN", "aict-bridge"])
    else:
        _run(["systemctl", "--user", "disable", "aict-bridge"])
        try:
            os.remove(paths()["unit"])
        except FileNotFoundError:
            pass
    return True


def running():
    if sys.platform == "darwin":
        r = _run(["launchctl", "list", LABEL])
        return r.returncode == 0 and '"PID"' in r.stdout
    if os.name == "nt":
        r = _run(["schtasks", "/Query", "/TN", "aict-bridge", "/V", "/FO", "LIST"])
        return "Running" in r.stdout
    return _run(["systemctl", "--user", "is-active", "aict-bridge"]).stdout.strip() == "active"


def installed():
    if os.name == "nt":
        return _run(["schtasks", "/Query", "/TN", "aict-bridge"]).returncode == 0
    return os.path.exists(paths()["unit"])
