"""Self-update: look at this project's GitHub releases, update by hand or on a schedule the user consented to.

  python3 maccleaner.py self-update status [--json]          version, install kind, schedule (no network)
  python3 maccleaner.py self-update check [--json]           one HTTPS request to api.github.com
  python3 maccleaner.py self-update apply [--yes] [--json]   install the latest release (preview without --yes)
  python3 maccleaner.py self-update auto on [--every daily|weekly] [--at HH:MM] [--install|--no-install] [--yes]
  python3 maccleaner.py self-update auto off
  python3 maccleaner.py self-update run                      what the schedule runs: check, then notify or install
  python3 maccleaner.py self-update schedule list [--json]   schedules of mac-cleaner already on this machine
  python3 maccleaner.py self-update schedule edit <label> [--every …] [--at HH:MM] [--yes]   point it at this install
  python3 maccleaner.py self-update schedule remove <label> [--yes]

Nothing here opens a connection unless the user asked: `check`/`apply` are explicit, and the scheduled check exists only
after `auto on --yes` (consent is recorded in <data>/self-update.json; without --yes the command only explains).
The schedule is one user LaunchAgent (no sudo). `auto off` removes it.
`schedule` looks at ~/Library/LaunchAgents for agents that run mac-cleaner — the update check above, and any left by an
older install or made by another tool — so a new install can show them, repoint them at its own script, or remove them.

How an update is installed depends on where this copy lives:
  source  (a git clone, or the app install.sh built from one — the app records its clone in Resources/built-from)
          git fetch, fast-forward the clone, then install.sh again the way it was used (app + `mac-cleaner` command,
          only the command, or nothing when install.sh never installed from this clone)
  app     (MacCleaner.app from a release zip)  download the release zip, check its .sha256, bundle id, version and
          code signature, move the old app to the Trash and put the new one in its place
  other   not updated automatically; the release URL is printed

Which version a clone moves to: the latest release tag of this project — unless the checked-out branch tracks a remote
that is not this project's repository (a fork, a private edition): then it follows that branch (`git fetch <remote>`,
fast-forward to it), and "newer" means the clone is behind it or the app was built from another commit.
"""
import argparse
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import mclib
from mclib import safety as S
from mclib.features.updates import newer, urlopen

NAME = "self-update"
REPO = "KmSlime/mac-cleaner"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
LABEL = "local.maccleaner.selfupdate"   # LaunchAgent label
BUNDLE_ID = "local.maccleaner"
TAG_RE = re.compile(r"v?\d+\.\d+\.\d+")
USER_AGENT = "mac-cleaner-self-update"
TIMEOUT = 20
MAX_JSON = 1 << 20
MAX_ZIP = 200 << 20
EVERY = ("daily", "weekly")
DEFAULTS = {"auto": False, "every": "daily", "at": "09:00", "install": False}
SCRIPT = "maccleaner.py"
MARK = "built-from"   # in the Resources of an app install.sh built: line 1 the clone's path, line 2 its commit
OWN_REMOTE = re.compile(rf"github\.com[:/]{re.escape(REPO)}(\.git)?/?$", re.I)
OWN_PREFIX = BUNDLE_ID + "."   # a schedule is Mac Cleaner's only when its label carries this prefix
STATES = {"current": "script của bản đang cài", "old": "script cũ (bản cài khác hoặc không còn)",
          "custom": "lệnh riêng (không gọi thẳng maccleaner.py)"}
GIT, DITTO, CODESIGN, LAUNCHCTL, OSASCRIPT = ("/usr/bin/git", "/usr/bin/ditto", "/usr/bin/codesign", "/bin/launchctl",
                                              "/usr/bin/osascript")
ASKS = "một request HTTPS tới api.github.com"   # what one check sends; a clone that follows its own branch fetches instead
CONSENT = (f"Bật tự kiểm tra nghĩa là bạn cho phép Mac Cleaner tự kết nối mạng theo lịch: mỗi lần {ASKS} "
           "để đọc số phiên bản mới nhất (không gửi dữ liệu nào của máy). Lịch chạy bằng một LaunchAgent "
           "của user (không sudo); tắt bất cứ lúc nào bằng `self-update auto off`.")


class UpdateError(Exception):
    """A failure the user should read (message is Vietnamese, shown as is)."""


def _call(cmd, timeout=60, cwd=None):
    """Run a command by absolute path → (exit code, stdout+stderr). Never raises."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 1, f"{type(e).__name__}: {e}"


class Env:
    """Everything that touches the machine or the network; tests replace the parts."""

    def __init__(self, root=None, data=None, home=None, opener=None, call=None, trash=None, running=None):
        self.root = root or S.ROOT
        self.data = data or S.DATA
        self.home = home or S.HOME
        self.opener = opener or urlopen
        self.call = call or _call
        self.trash = trash or S.to_trash
        self.running = running or S.running_bundle_ids


def built_from(root):
    """(clone, commit) an app records when install.sh built it from a git clone; (None, None) for any other copy."""
    try:
        with open(os.path.join(root, MARK), encoding="utf-8") as f:
            lines = f.read().split("\n") + [""]
    except OSError:
        return None, None
    return (lines[0].strip(), lines[1].strip() or None) if os.path.isabs(lines[0].strip()) else (None, None)


def clone_root(root):
    """The git clone this copy is updated through: itself, or the clone its app was built from. None: no clone."""
    return root if os.path.exists(os.path.join(root, ".git")) else built_from(root)[0]


def in_bundle(root):
    return root.rstrip("/").endswith(".app/Contents/Resources")


def install_kind(root):
    if clone_root(root):
        return "source"
    if in_bundle(root):
        return "app"
    return "other"


def _git(env, root, *args, timeout=30):
    """git in the clone → (exit code, output without the login a remote URL may carry)."""
    rc, out = env.call([GIT, "-C", root, *args], timeout=timeout)
    return rc, re.sub(r"://[^/@\s]+@", "://", out.strip())


def upstream(env, root):
    """(ref, remote) of the branch the clone's HEAD tracks, when that remote is not this project's repository: a fork
    or a private edition follows its own branch. None: follow this project's releases. Local git only."""
    rc, head = _git(env, root, "symbolic-ref", "-q", "HEAD")
    if rc != 0 or not head:
        return None
    rc, out = _git(env, root, "for-each-ref", "--format=%(upstream:remotename)%09%(upstream:short)", head)
    remote, _, ref = out.partition("\t")
    if rc != 0 or not remote or not ref:
        return None
    rc, url = env.call([GIT, "-C", root, "remote", "get-url", remote], timeout=30)
    return None if rc != 0 or OWN_REMOTE.search(url.strip()) else (ref, remote)


def consent(env):
    clone = clone_root(env.root)
    up = upstream(env, clone) if clone else None
    return CONSENT.replace(ASKS, f"một lệnh `git fetch {up[1]}` trong bản clone {clone}") if up else CONSENT


# ---------- settings ----------
def config_path(env):
    return os.path.join(env.data, "self-update.json")


def load_config(env):
    try:
        with open(config_path(env), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    return {**DEFAULTS, **(cfg if isinstance(cfg, dict) else {})}


def save_config(env, cfg):
    os.makedirs(env.data, exist_ok=True)
    tmp = config_path(env) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, config_path(env))


def agent_path(env):
    return os.path.join(env.home, "Library", "LaunchAgents", LABEL + ".plist")


def status(env):
    cfg, clone = load_config(env), clone_root(env.root)
    up = upstream(env, clone) if clone else None
    return {"version": mclib.__version__, "kind": install_kind(env.root), "auto": bool(cfg["auto"]), "every": cfg["every"],
            "at": cfg["at"], "install": bool(cfg["install"]), "agent": os.path.exists(agent_path(env)),
            "last": cfg.get("last"), "consent": consent(env), "schedules": schedules(env),
            "clone": clone, "follows": up[0] if up else None, "bundle": in_bundle(env.root)}


# ---------- network ----------
def _host_ok(url):
    u = urllib.parse.urlparse(url)
    h = u.hostname or ""
    return u.scheme == "https" and (h in ("github.com", "api.github.com") or h.endswith(".githubusercontent.com"))


def _get(env, url, limit):
    """GET over HTTPS from GitHub only (also after redirects), at most `limit` bytes."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with env.opener(req, timeout=TIMEOUT) as r:
            if not _host_ok(r.geturl()):
                raise UpdateError(f"máy chủ lạ khi tải {url}")
            data = r.read(limit + 1)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise UpdateError(f"không tải được {url}: {e}") from None
    if len(data) > limit:
        raise UpdateError(f"dữ liệu từ {url} lớn bất thường (> {S.fmt(limit)})")
    return data


def fetch_latest(env):
    """Latest published release → {version, tag, url, assets: {file name: download URL}}."""
    try:
        rel = json.loads(_get(env, API, MAX_JSON))
    except ValueError:
        raise UpdateError("GitHub trả dữ liệu không đọc được") from None
    tag = str(rel.get("tag_name") or "") if isinstance(rel, dict) else ""
    if not TAG_RE.fullmatch(tag):  # the tag ends up in file names and a git argument
        raise UpdateError(f"tag release không đúng dạng vX.Y.Z: {tag[:40]!r}")
    assets = {str(a.get("name")): str(a.get("browser_download_url")) for a in rel.get("assets") or [] if isinstance(a, dict)}
    return {"version": tag.lstrip("v"), "tag": tag, "url": f"https://github.com/{REPO}/releases/tag/{tag}", "assets": assets}


def fetch_branch(env, root, ref, remote):
    """One `git fetch` of the remote the clone follows → what its branch holds, in the shape of fetch_latest.
    version is "<X.Y.Z>+<commit>": two commits of that branch may carry the same version number."""
    rc, out = _git(env, root, "fetch", "--quiet", remote, timeout=180)
    if rc != 0:
        raise UpdateError(f"git fetch {remote} lỗi trong {root}: {out[-200:]}")
    (rc1, behind), (rc2, src), (rc3, sha), (rc4, head) = (
        _git(env, root, "rev-list", "--count", f"HEAD..{ref}"), _git(env, root, "show", f"{ref}:mclib/__init__.py"),
        _git(env, root, "rev-parse", "--short", ref), _git(env, root, "rev-parse", "HEAD"))
    m = re.search(r'^__version__ = "(\d+\.\d+\.\d+)"', src, re.M)
    if rc1 or rc2 or rc3 or rc4 or not behind.isdigit() or not m:
        raise UpdateError(f"không đọc được nhánh {ref} trong bản clone {root}")
    return {"version": f"{m.group(1)}+{sha}", "tag": ref, "remote": remote, "behind": int(behind), "head": head,
            "url": "", "assets": {}}


def latest(env):
    """The newest version this copy can move to → (release, is it an update?)."""
    clone = clone_root(env.root)
    up = upstream(env, clone) if clone else None
    if not up:
        rel = fetch_latest(env)
        return rel, newer(rel["version"], mclib.__version__)
    rel, built = fetch_branch(env, clone, *up), built_from(env.root)[1]
    # behind its branch, or (an app) built from another commit than the clone is at now → install.sh has to run again
    return rel, rel["behind"] > 0 or bool(built and built != rel["head"])


def check(env, now=None):
    """Ask GitHub (or fetch the branch the clone follows), remember the answer in the settings file → (last, release or None)."""
    last, rel = {"checked_at": int(now if now is not None else time.time()), "current": mclib.__version__}, None
    try:
        rel, update = latest(env)
        last.update(latest=rel["version"], update=update, url=rel["url"])
        if rel.get("remote"):
            last["follows"] = rel["tag"]
    except UpdateError as e:
        last["error"] = str(e)
    cfg = load_config(env)
    cfg["last"] = last
    save_config(env, cfg)
    return last, rel


# ---------- install ----------
def installed_app(env):
    return os.path.join(env.home, "Applications", "MacCleaner.app")   # where install.sh puts the app


def installer(env, root):
    """Arguments for running install.sh again after the clone moved, so it refreshes what it installed before and adds
    nothing: [] app + command, ["--no-app"] only the command. None: install.sh never installed from this clone (no
    app built from it runs this, no `mac-cleaner` command points at it) — the clone itself is the install."""
    if built_from(env.root)[0]:
        return []
    try:
        with open(os.path.join(env.home, ".local", "bin", "mac-cleaner"), encoding="utf-8") as f:
            if os.path.join(root, SCRIPT) not in f.read():
                return None
    except OSError:
        return None
    return [] if os.path.exists(installed_app(env)) else ["--no-app"]


def _apply_source(env, rel, yes, log):
    root, tag, remote = clone_root(env.root), rel["tag"], rel.get("remote")
    if in_bundle(env.root) and os.path.realpath(env.root) != os.path.realpath(os.path.join(installed_app(env), "Contents", "Resources")):
        raise UpdateError(f"app này không nằm ở {installed_app(env)} (nơi install.sh cài) — chạy ./install.sh trong {root} "
                          "rồi mở bản ở đó")
    again = installer(env, root)
    cmds = [([GIT, "-C", root, "fetch", remote] if remote else [GIT, "-C", root, "fetch", "--tags", "origin"], 180),
            ([GIT, "-C", root, "merge", "--ff-only", tag if remote else f"refs/tags/{tag}"], 60)]
    steps = [f"git fetch {remote}" if remote else "git fetch --tags origin", f"git merge --ff-only {tag}"]
    if again is None:
        steps.append("không chạy install.sh — chưa cài app hay lệnh mac-cleaner từ bản clone này")
    else:
        cmds.append((["/bin/bash", os.path.join(root, "install.sh"), *again], 3600))
        steps.append(" ".join(["./install.sh", *again]))
    rc, out = env.call([GIT, "-C", root, "status", "--porcelain", "--untracked-files=no"], timeout=30)
    if rc != 0:
        raise UpdateError(f"không đọc được trạng thái git của {root}: {out[-200:]}")
    if out.strip():
        raise UpdateError(f"{root} có thay đổi chưa commit — commit hoặc stash rồi chạy lại (không tự ghi đè)")
    if not yes:
        return {"status": "preview", "kind": "source", "version": rel["version"], "steps": steps, "restart": False}
    for cmd, timeout in cmds:
        log("$ " + " ".join(cmd))
        rc, out = env.call(cmd, timeout=timeout, cwd=root)
        if rc != 0:
            raise UpdateError(f"lệnh `{' '.join(cmd[-3:])}` lỗi (mã {rc}): {out[-300:]}")
    return {"status": "ok", "kind": "source", "version": rel["version"], "steps": steps, "restart": True}


def _apply_app(env, rel, yes, log):
    app = env.root.rstrip("/")[:-len("/Contents/Resources")]
    name = f"MacCleaner-{rel['version']}-macos-universal.zip"
    urls = [rel["assets"].get(name), rel["assets"].get(name + ".sha256")]
    if not all(u and u.startswith(DOWNLOAD_PREFIX) for u in urls):
        raise UpdateError(f"release {rel['tag']} chưa có gói {name} kèm .sha256 — tải tay ở {rel['url']}")
    if not os.access(os.path.dirname(app), os.W_OK):
        raise UpdateError(f"không có quyền ghi vào {os.path.dirname(app)} — kéo bản mới vào đó bằng Finder ({rel['url']})")
    steps = [f"tải {name} + .sha256", "kiểm SHA-256, bundle id, phiên bản, chữ ký mã",
             f"chuyển {app} vào Thùng rác", "đặt bản mới vào chỗ cũ"]
    if not yes:
        return {"status": "preview", "kind": "app", "version": rel["version"], "steps": steps, "restart": False}
    tmp = tempfile.mkdtemp(prefix="maccleaner-update-")
    try:
        log(f"Tải {name}…")
        blob = _get(env, urls[0], MAX_ZIP)
        want = _get(env, urls[1], 4096).decode("ascii", "replace").split()
        if not want or hashlib.sha256(blob).hexdigest() != want[0].lower():
            raise UpdateError("SHA-256 của gói tải về không khớp file .sha256 — huỷ, app cũ còn nguyên")
        zpath = os.path.join(tmp, name)
        with open(zpath, "wb") as f:
            f.write(blob)
        rc, out = env.call([DITTO, "-x", "-k", zpath, os.path.join(tmp, "x")], timeout=120)
        new = os.path.join(tmp, "x", "MacCleaner.app")
        info = S.plist(os.path.join(new, "Contents", "Info.plist"))
        if rc != 0 or info.get("CFBundleIdentifier") != BUNDLE_ID or info.get("CFBundleShortVersionString") != rel["version"]:
            raise UpdateError(f"gói tải về không phải Mac Cleaner {rel['version']} — huỷ, app cũ còn nguyên")
        rc, out = env.call([CODESIGN, "--verify", "--deep", "--strict", new], timeout=60)
        if rc != 0:
            raise UpdateError(f"chữ ký mã của bản tải về không hợp lệ — huỷ, app cũ còn nguyên: {out[-200:]}")
        log(f"Chuyển bản cũ vào Thùng rác: {app}")
        err = env.trash(app)
        if err:
            raise UpdateError(f"không chuyển được app cũ vào Thùng rác ({err}) — huỷ")
        try:
            shutil.move(new, app)
        except OSError as e:
            raise UpdateError(f"không đặt được bản mới vào {app} ({e}) — bản cũ đang ở Thùng rác, dùng Đưa trở lại") from None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"status": "ok", "kind": "app", "version": rel["version"], "steps": steps, "restart": True}


def apply(env, rel, yes=False, log=print):
    kind = install_kind(env.root)
    if kind == "source":
        return _apply_source(env, rel, yes, log)
    if kind == "app":
        return _apply_app(env, rel, yes, log)
    raise UpdateError(f"bản cài này không phải git clone hay .app nên không tự cập nhật được — tải bản mới ở {rel['url']}")


def replaces_app(env):
    """Would an update put a new MacCleaner.app in place of the installed one?"""
    clone = clone_root(env.root)
    return installer(env, clone) == [] if clone else install_kind(env.root) == "app"


# ---------- schedule ----------
def parse_at(text):
    m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", str(text or ""))
    if not m:
        raise UpdateError(f"giờ phải dạng HH:MM (00:00–23:59), nhận {text!r}")
    return int(m.group(1)), int(m.group(2))


def build_agent(env, every, at):
    """LaunchAgent plist (dict): run `self-update run` daily at HH:MM, or weekly on Monday at HH:MM."""
    if every not in EVERY:
        raise UpdateError(f"tần suất phải là một trong {EVERY}, nhận {every!r}")
    hour, minute = parse_at(at)
    when = {"Hour": hour, "Minute": minute}
    if every == "weekly":
        when["Weekday"] = 1
    log = os.path.join(env.data, "logs", "self-update.log")
    return {"Label": LABEL, "ProcessType": "Background", "StartCalendarInterval": when,
            "ProgramArguments": ["/usr/bin/env", "python3", os.path.join(env.root, SCRIPT), NAME, "run"],
            "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                                     "MACCLEANER_DATA": env.data},
            "StandardOutPath": log, "StandardErrorPath": log}


def _reload(env, label, path):
    domain = f"gui/{os.getuid()}"
    env.call([LAUNCHCTL, "bootout", f"{domain}/{label}"], timeout=30)  # reload when the schedule changed; absent → ignored
    return env.call([LAUNCHCTL, "bootstrap", domain, path], timeout=30)


def auto_on(env, every=None, at=None, install=None, yes=False):
    cfg = load_config(env)
    every, at = every or cfg["every"], at or cfg["at"]
    install = cfg["install"] if install is None else bool(install)
    agent, path = build_agent(env, every, at), agent_path(env)
    plan = {"every": every, "at": at, "install": install, "agent": path, "consent": consent(env)}
    if not yes:
        return {"status": "preview", **plan}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.makedirs(os.path.join(env.data, "logs"), exist_ok=True)
    with open(path, "wb") as f:
        plistlib.dump(agent, f)
    rc, out = _reload(env, LABEL, path)
    if rc != 0:
        os.remove(path)
        raise UpdateError(f"launchd không nhận lịch (mã {rc}): {out[-200:]}")
    cfg.update(auto=True, every=every, at=at, install=install, consent_at=int(time.time()))
    save_config(env, cfg)
    return {"status": "ok", **plan}


def auto_off(env):
    env.call([LAUNCHCTL, "bootout", f"gui/{os.getuid()}/{LABEL}"], timeout=30)
    path = agent_path(env)
    if os.path.exists(path):
        os.remove(path)
    cfg = load_config(env)
    cfg["auto"] = False
    cfg.pop("consent_at", None)
    save_config(env, cfg)
    return {"status": "ok", "agent": path}


# ---------- schedules already on this machine ----------
def _when(pl):
    """Agent plist → (Vietnamese text, every, at); every/at only for the two shapes `auto on` writes."""
    cal, sec = pl.get("StartCalendarInterval"), pl.get("StartInterval")
    if isinstance(cal, dict) and set(cal) <= {"Hour", "Minute", "Weekday"} and all(
            isinstance(cal.get(k), int) for k in ("Hour", "Minute")):
        at, day = f"{cal['Hour']:02d}:{cal['Minute']:02d}", cal.get("Weekday")
        if day is None:
            return f"hằng ngày lúc {at}", "daily", at
        if day == 1:
            return f"thứ Hai hằng tuần lúc {at}", "weekly", at
        return f"hằng tuần (ngày thứ {day} theo launchd) lúc {at}", None, at
    if cal:
        return "theo lịch riêng (StartCalendarInterval)", None, None
    if isinstance(sec, int) and sec > 0:
        return (f"mỗi {sec // 3600} giờ" if sec % 3600 == 0 else f"mỗi {sec // 60} phút" if sec >= 60 else f"mỗi {sec} giây"), None, None
    return ("khi đăng nhập" if pl.get("RunAtLoad") else "không có giờ chạy"), None, None


def schedules(env):
    """User LaunchAgents that are Mac Cleaner's: the label is `local.maccleaner.<name>` — our own update check, and any
    left by an older install. An agent with another label is never listed, whatever it runs. state: current (runs this
    install's script) · old (another copy, or one that is gone) · custom (the command has no maccleaner.py argument,
    e.g. it goes through the `mac-cleaner` wrapper). Reads files only."""
    folder = os.path.dirname(agent_path(env))
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    here, want, out = os.path.realpath(os.path.join(env.root, SCRIPT)), build_agent(env, "daily", "00:00"), []
    for name in names:
        path = os.path.join(folder, name)
        if not name.endswith(".plist") or os.path.islink(path):
            continue
        try:
            with open(path, "rb") as f:
                pl = plistlib.load(f)
        except Exception:   # unreadable or not a plist (plistlib raises several unrelated types) → not ours to show
            continue
        if not isinstance(pl, dict):
            continue
        label = str(pl.get("Label") or name[:-len(".plist")])
        args = [str(a) for a in (pl.get("ProgramArguments") or [pl.get("Program") or ""])]
        own = label == LABEL
        if not label.startswith(OWN_PREFIX):
            continue
        scripts = [a for a in args if os.path.basename(a) == SCRIPT]
        if own:
            same = all(pl.get(k) == want[k] for k in ("ProgramArguments", "EnvironmentVariables"))
            state = "current" if same else "old"
        elif scripts:
            state = "current" if all(os.path.realpath(a) == here for a in scripts) else "old"
        else:
            state = "custom"
        text, every, at = _when(pl)
        out.append({"label": label, "path": path, "own": own, "state": state, "when": text, "every": every, "at": at,
                    "command": " ".join(args)})
    return out


def _schedule(env, label):
    for s in schedules(env):
        if s["label"] == label:
            return s
    raise UpdateError(f"không có lịch nào của Mac Cleaner mang nhãn {label!r} trong ~/Library/LaunchAgents")


def schedule_edit(env, label, every=None, at=None, yes=False):
    """Our own schedule is written again by this version (`auto on`). Any other one keeps its plist, except that its
    maccleaner.py arguments point at this install and, when a time is given, its calendar changes."""
    s = _schedule(env, label)
    if s["own"]:
        return {**auto_on(env, every or s["every"], at or s["at"], None, yes=yes), "label": label}
    with open(s["path"], "rb") as f:
        raw = f.read()
    new, here = plistlib.loads(raw), os.path.join(env.root, SCRIPT)
    if isinstance(new.get("ProgramArguments"), list):
        new["ProgramArguments"] = [here if os.path.basename(str(a)) == SCRIPT else a for a in new["ProgramArguments"]]
    if every or at:
        cal = build_agent(env, every or s["every"] or DEFAULTS["every"], at or s["at"] or DEFAULTS["at"])
        new.pop("StartInterval", None)
        new["StartCalendarInterval"] = cal["StartCalendarInterval"]
    if new == plistlib.loads(raw):
        raise UpdateError("không có gì để sửa: " + ("lệnh của lịch này không gọi thẳng maccleaner.py" if s["state"] == "custom"
                          else "lịch này đã dùng script của bản đang cài") + " — thêm --every/--at để đổi giờ chạy, hoặc xoá lịch")
    plan = {"label": label, "agent": s["path"], "before": s["command"],
            "after": " ".join(str(a) for a in new.get("ProgramArguments") or [new.get("Program") or ""]), "when": _when(new)[0]}
    if not yes:
        return {"status": "preview", **plan}
    with open(s["path"], "wb") as f:
        plistlib.dump(new, f)
    rc, out = _reload(env, label, s["path"])
    if rc != 0:
        with open(s["path"], "wb") as f:
            f.write(raw)
        _reload(env, label, s["path"])
        raise UpdateError(f"launchd không nhận lịch đã sửa (mã {rc}): {out[-200:]} — đã trả lịch về như cũ")
    return {"status": "ok", **plan}


def schedule_remove(env, label, yes=False):
    """Our own schedule: `auto off`. Any other one: its plist goes to the Trash (recoverable) and launchd unloads it."""
    s = _schedule(env, label)
    plan = {"label": label, "agent": s["path"], "command": s["command"]}
    if not yes:
        return {"status": "preview", **plan}
    if s["own"]:
        auto_off(env)
        return {"status": "ok", **plan}
    err = env.trash(s["path"])
    if err:
        raise UpdateError(f"không chuyển được {s['path']} vào Thùng rác ({err}) — lịch còn nguyên")
    env.call([LAUNCHCTL, "bootout", f"gui/{os.getuid()}/{label}"], timeout=30)
    return {"status": "ok", **plan}


def notify(env, text):
    env.call([OSASCRIPT, "-e", f"display notification {json.dumps(text, ensure_ascii=False)} with title \"Mac Cleaner\""],
             timeout=15)


def run(env, log=print):
    """Scheduled run. Does nothing (and no request) unless the user turned the schedule on."""
    cfg = load_config(env)
    if not cfg["auto"]:
        log("Tự kiểm tra đang tắt — không làm gì.")
        return 0
    last, rel = check(env)
    if last.get("error"):
        log(f"Kiểm tra lỗi: {last['error']}")
        return 1
    if not last["update"]:
        log(f"Đang ở bản mới nhất ({last['current']}).")
        return 0
    version = last["latest"]
    if not cfg["install"]:
        log(f"Có bản mới {version} — chỉ báo (chưa bật tự cài).")
        notify(env, f"Có bản mới {version}. Mở Mac Cleaner → Cập nhật, hoặc chạy: mac-cleaner self-update apply --yes")
        return 0
    if replaces_app(env) and BUNDLE_ID in env.running():
        log(f"Có bản mới {version} nhưng app đang mở — để lần sau.")
        notify(env, f"Có bản mới {version}. Bấm Cập nhật trong Mac Cleaner, hoặc đóng app để lần kiểm tra tới tự cài.")
        return 0
    try:
        apply(env, rel, yes=True, log=log)
    except UpdateError as e:
        log(f"Cập nhật {version} lỗi: {e}")
        notify(env, f"Cập nhật {version} lỗi: {e}")
        return 1
    log(f"Đã cập nhật lên {version}.")
    notify(env, f"Đã cập nhật lên {version}.")
    return 0


# ---------- CLI ----------
def _print_status(st):
    kinds = {"source": "git clone (cập nhật bằng git, rồi install.sh cài lại)", "app": "MacCleaner.app (cập nhật bằng gói release)",
             "other": "khác (không tự cập nhật)"}
    print(f"Phiên bản : {st['version']} · {kinds[st['kind']]}"
          + (f" · theo nhánh {st['follows']} của {st['clone']}" if st.get("follows") else ""))
    sched = f"{'hằng ngày' if st['every'] == 'daily' else 'thứ Hai hằng tuần'} lúc {st['at']}"
    print(f"Tự kiểm tra: {'BẬT · ' + sched + (' · tự cài' if st['install'] else ' · chỉ báo') if st['auto'] else 'tắt'}")
    last = st.get("last") or {}
    if last:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(last.get("checked_at", 0)))
        print(f"Lần kiểm gần nhất: {when} · "
              + (f"lỗi: {last['error']}" if last.get("error") else
                 f"có bản mới {last['latest']} ({last.get('url') or 'nhánh ' + str(last.get('follows'))})" if last.get("update") else f"mới nhất là {last.get('latest')}"))
    if st.get("schedules"):
        _print_schedules(st["schedules"])


def _print_schedules(items):
    print("Lịch của Mac Cleaner trên máy (sửa/xoá: self-update schedule edit|remove <nhãn>):" if items
          else "Không có lịch nào của Mac Cleaner trên máy.")
    for s in items:
        print(f"  {s['label']} · {s['when']} · {STATES[s['state']]}\n      {s['command']}")


def cli(args, env=None):
    env = env or Env()
    as_json = getattr(args, "json", False)
    log = (lambda m: print(m, file=sys.stderr, flush=True)) if as_json else print
    try:
        if args.action == "status":
            res = status(env)
            if not as_json:
                _print_status(res)
        elif args.action == "check":
            res, _ = check(env)
            if res.get("error"):
                raise UpdateError(res["error"])
            if not as_json:
                print(f"Có bản mới {res['latest']} (đang dùng {res['current']}): {res['url'] or 'nhánh ' + res['follows']}\n"
                      f"Cập nhật: self-update apply --yes" if res["update"] else f"Đang ở bản mới nhất ({res['current']}).")
        elif args.action == "apply":
            last, rel = check(env)
            if last.get("error"):
                raise UpdateError(last["error"])
            if not last["update"]:
                res = {"status": "current", "version": last["current"], "restart": False}
                if not as_json:
                    print(f"Đang ở bản mới nhất ({last['current']}) — không có gì để cập nhật.")
            else:
                res = apply(env, rel, yes=args.yes, log=log)
                if not as_json:
                    head = f"Đã cập nhật lên {res['version']}" if args.yes else f"Xem trước cập nhật {last['current']} → {res['version']}"
                    print(head + ":\n" + "\n".join(f"  {i}. {s}" for i, s in enumerate(res["steps"], 1))
                          + ("" if args.yes else "\nThêm --yes để làm thật."))
        elif args.action == "auto" and args.state == "on":
            res = auto_on(env, args.every, args.at, args.install, yes=args.yes)
            if not as_json:
                print(res["consent"])
                sched = f"{'hằng ngày' if res['every'] == 'daily' else 'thứ Hai hằng tuần'} lúc {res['at']}"
                print(f"{'Đã bật' if args.yes else 'Sẽ bật'}: kiểm tra {sched}, {'tự cài bản mới' if res['install'] else 'chỉ báo khi có bản mới'}"
                      f"\nLaunchAgent: {res['agent']}" + ("" if args.yes else "\nChưa làm gì. Đồng ý thì chạy lại kèm --yes."))
        elif args.action == "auto":
            res = auto_off(env)
            if not as_json:
                print(f"Đã tắt tự kiểm tra và gỡ {res['agent']}.")
        elif args.action == "schedule" and args.op == "list":
            res = schedules(env)
            if not as_json:
                _print_schedules(res)
        elif args.action == "schedule":
            if not args.label:
                raise UpdateError("thiếu nhãn của lịch — xem danh sách: self-update schedule list")
            if args.op == "edit":
                res = schedule_edit(env, args.label, args.every, args.at, yes=args.yes)
                if not as_json:
                    print(f"{'Đã sửa' if args.yes else 'Sẽ sửa'} lịch {args.label} ({res.get('when') or res.get('at')}):"
                          + (f"\n  trước: {res['before']}\n  sau  : {res['after']}" if "after" in res else
                             f"\n  viết lại bằng script của bản đang cài: {res['agent']}")
                          + ("" if args.yes else "\nChưa làm gì. Thêm --yes để làm thật."))
            else:
                res = schedule_remove(env, args.label, yes=args.yes)
                if not as_json:
                    print(f"{'Đã xoá' if args.yes else 'Sẽ xoá'} lịch {args.label}: {res['agent']}\n  {res['command']}"
                          + ("\nMuốn có lịch mới: self-update auto on --yes" if args.yes else "\nChưa làm gì. Thêm --yes để làm thật."))
        else:
            return run(env, log=log)
    except UpdateError as e:
        print(f"Lỗi: {e}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(res, ensure_ascii=False))
    return 0


def register(subparsers):
    p = subparsers.add_parser(NAME, help="cập nhật mac-cleaner: kiểm tra bản mới, cập nhật tay, tự kiểm tra theo lịch (cần đồng ý)")
    sp = p.add_subparsers(dest="action", required=True)
    for name, text in (("status", "phiên bản, kiểu cài, lịch tự kiểm tra (không dùng mạng)"),
                       ("check", "hỏi GitHub bản mới nhất"), ("run", "lần chạy theo lịch (LaunchAgent gọi)")):
        sp.add_parser(name, help=text).add_argument("--json", action="store_true")
    q = sp.add_parser("apply", help="cài bản mới nhất (mặc định chỉ xem trước)")
    q.add_argument("--yes", action="store_true", help="làm thật")
    q.add_argument("--json", action="store_true")
    q = sp.add_parser("auto", help="bật/tắt tự kiểm tra theo lịch")
    q.add_argument("state", choices=("on", "off"))
    q.add_argument("--every", choices=EVERY, help="daily (mặc định) hoặc weekly (thứ Hai)")
    q.add_argument("--at", help="giờ chạy HH:MM (mặc định 09:00)")
    q.add_argument("--install", action=argparse.BooleanOptionalAction,
                   help="tự cài khi có bản mới; --no-install: chỉ báo (mặc định: giữ lựa chọn cũ, ban đầu là chỉ báo)")
    q.add_argument("--yes", action="store_true", help="đồng ý cho tự kết nối mạng theo lịch (không có: chỉ giải thích)")
    q.add_argument("--json", action="store_true")
    q = sp.add_parser("schedule", help="lịch của mac-cleaner đang có trên máy (cả lịch của bản cài cũ): xem, sửa, xoá")
    q.add_argument("op", choices=("list", "edit", "remove"))
    q.add_argument("label", nargs="?", help="nhãn LaunchAgent (xem `schedule list`)")
    q.add_argument("--every", choices=EVERY, help="edit: đổi sang daily hoặc weekly (thứ Hai)")
    q.add_argument("--at", help="edit: giờ chạy HH:MM")
    q.add_argument("--yes", action="store_true", help="làm thật (không có: chỉ xem trước)")
    q.add_argument("--json", action="store_true")
    p.set_defaults(func=cli)
