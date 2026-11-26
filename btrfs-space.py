#!/usr/bin/env python3
"""Btrfs space explainer (GTK4 + libadwaita). Read-only.

Deps (Debian/Ubuntu): python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 btrfs-progs rsync policykit-1
Run:  python3 btrfs-space.py
"""
# SPDX-License-Identifier: GPL-3.0-or-later


import json, os, re, shutil, subprocess, sys, tempfile, threading


APP_ID = "local.BtrfsSpace"
VERSION = "0.1.0"
REPO_URL = "https://github.com/outusuke/btrfs-space"
DEVELOPER = "outusuke"


def sh(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                          check=True).stdout


LOW = ["ionice", "-c3", "nice", "-n19"] if shutil.which("ionice") and shutil.which("nice") else []
# The scan is what the user waits for, so it gets a milder priority than diff/backup.
SCAN_LOW = ["ionice", "-c2", "-n7", "nice", "-n10"] if LOW else []
INSTALLED = "/usr/local/libexec/btrfs-space.py"
# Root (pkexec, systemd) must never run a user-controlled interpreter such as a venv/pyenv one.
PY = next((p for p in ("/usr/bin/python3", "/usr/bin/python") if os.access(p, os.X_OK)),
          sys.executable)
SCAN_JOBS = 2  # parallel `btrfs filesystem du` runs; each one is heavy on RAM and I/O
CACHE_DIR = os.environ.get("BTRFS_SPACE_CACHE") or "/var/cache/btrfs-space"  # root-owned


def cache_load(uuid):
    """Last complete scan of this filesystem: {"sig": [...], "sizes": {key: [total, excl]}}."""
    try:
        with open(os.path.join(CACHE_DIR, uuid + ".json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d.get("sig"), list) and isinstance(d.get("sizes"), dict) else None
    except (OSError, ValueError, AttributeError):
        return None


def cache_save(uuid, data):
    """Atomic. A cache that cannot be written only costs speed, never correctness."""
    try:
        os.makedirs(CACHE_DIR, mode=0o755, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=CACHE_DIR, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, os.path.join(CACHE_DIR, uuid + ".json"))
    except OSError:
        pass


_live, _stop = set(), threading.Event()


def shc(*cmd):
    """Like sh(), but the child is killed when stop_on_eof() fires."""
    if _stop.is_set():
        raise InterruptedError("cancelled")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         errors="replace")
    _live.add(p)
    if _stop.is_set():
        p.kill()
    try:
        out, err = p.communicate()
    finally:
        _live.discard(p)
    if p.returncode:
        raise subprocess.CalledProcessError(p.returncode, cmd, out, err)
    return out


def stop_on_eof():
    """The GUI closes our stdin to cancel (we are root, it cannot signal us): kill children."""
    def guard():
        try:
            sys.stdin.read()
        except Exception:
            return
        _stop.set()
        for p in list(_live):
            try:
                p.kill()
            except OSError:
                pass
    if sys.stdin is not None:
        threading.Thread(target=guard, daemon=True).start()


# ---- snapshot diff / restore (root helper) ----------------------------------
import contextlib


def check_uuid(u):
    if not re.fullmatch(r"[0-9a-fA-F-]+", u):
        sys.exit("bad uuid")


def check_rel(p):
    if p.startswith("/") or ".." in p.split("/") or "," in p:
        sys.exit("bad path")


def mount_tmp(uuid, opts):
    """Mount UUID with `opts` on a fresh temp dir. If the mount fails the dir is removed again."""
    tmp = tempfile.mkdtemp(prefix="btrfs-space-")
    try:
        sh("mount", "-o", opts, f"UUID={uuid}", tmp)
    except BaseException:
        os.rmdir(tmp)
        raise
    return tmp


def unmount_tmp(tmp):
    """Undo mount_tmp. A busy mount must not mask the error that is already propagating."""
    subprocess.run(["umount", tmp])
    try:
        os.rmdir(tmp)
    except OSError:
        pass


@contextlib.contextmanager
def mounted(uuid, subpath, ro=True):
    check_uuid(uuid)
    check_rel(subpath)
    tmp = mount_tmp(uuid, f"{'ro' if ro else 'rw'},subvol=/{subpath},nodev,nosuid,noexec")
    try:
        yield tmp
    finally:
        unmount_tmp(tmp)


# ---- snapshot create / delete (root helper) ---------------------------------
@contextlib.contextmanager
def top(uuid, ro=False):
    """Top-level subvolume (id 5), read-write. Only used for explicit user actions."""
    check_uuid(uuid)
    tmp = mount_tmp(uuid, f"{'ro' if ro else 'rw'},subvolid=5,nodev,nosuid,noexec")
    try:
        yield tmp
    finally:
        unmount_tmp(tmp)


def inside(base, p):
    return (os.path.realpath(p) + os.sep).startswith(os.path.realpath(base) + os.sep)


def write_atomic(path, text, mode=0o644):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".btrfs-space-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def helper_path():
    """Run the root helper from a root-owned copy if one is installed, else this file."""
    try:
        st = os.stat(INSTALLED)
        if st.st_uid == 0 and not st.st_mode & 0o022:
            return INSTALLED
    except OSError:
        pass
    return os.path.abspath(__file__)


def _sha(p):
    import hashlib
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def helper_ok():
    """True if INSTALLED is a root-owned, non-writable copy identical to this file."""
    try:
        st = os.stat(INSTALLED)
        return (st.st_uid == 0 and not st.st_mode & 0o022
                and _sha(INSTALLED) == _sha(os.path.realpath(__file__)))
    except OSError:
        return False


def root_cmd(args):
    """pkexec command line. Normally runs the root-owned copy. If it is missing or outdated,
    one prompt installs it and then runs the same command from it (no second prompt)."""
    if helper_ok():
        return ["pkexec", PY, INSTALLED, *args]
    return ["pkexec", PY, os.path.realpath(__file__), "--install-helper", *args]


def install_helper():
    """Root-owned copy of this file at INSTALLED, which the systemd services run."""
    me = os.path.realpath(__file__)
    if me != os.path.realpath(INSTALLED):
        d = os.path.dirname(INSTALLED)
        os.makedirs(d, exist_ok=True)
        st = os.stat(d)
        if st.st_uid != 0 or st.st_mode & 0o022:
            sys.exit(f"{d} must be owned by root and not writable by others")
        shutil.copyfile(me, INSTALLED + ".new")
        os.chmod(INSTALLED + ".new", 0o755)
        os.replace(INSTALLED + ".new", INSTALLED)
        if shutil.which("restorecon"):
            subprocess.run(["restorecon", "-F", INSTALLED], capture_output=True)


# ---- applications-menu entry (per user, no root) ----------------------------
def _data_home():
    return os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")


def desktop_entry_path():
    return os.path.join(_data_home(), "applications", APP_ID + ".desktop")


def user_copy_path():
    """Where the menu entry's own copy of the script lives, so the entry keeps working
    if the file it was started from is moved or deleted."""
    return os.path.join(_data_home(), "btrfs-space", "btrfs-space.py")


def _exec_arg(a):
    """One Exec= argument: quoted, with the double escaping the desktop-entry spec asks for."""
    q = re.sub(r'(["`$\\])', r"\\\1", a).replace("%", "%%")
    return '"' + q.replace("\\", "\\\\") + '"'


def desktop_entry_text(script=None):
    return ("[Desktop Entry]\nType=Application\nName=Btrfs Space\n"
            "Comment=See where the space on a Btrfs filesystem went\n"
            f"Exec={_exec_arg(PY)} {_exec_arg(script or user_copy_path())}\n"
            "Icon=drive-harddisk\nTerminal=false\nStartupNotify=true\n"
            "Categories=System;Filesystem;\n")


def desktop_entry_installed():
    return os.path.isfile(desktop_entry_path())


def _refresh_desktop_db(d):
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", d], capture_output=True)


def add_desktop_entry():
    """Show the app in the user's applications menu: copy this script to the user's data
    directory (replacing an older copy) and write a launcher that runs that copy."""
    me, dest = os.path.realpath(__file__), user_copy_path()
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if me != os.path.realpath(dest):
        shutil.copyfile(me, dest + ".new")
        os.chmod(dest + ".new", 0o755)
        os.replace(dest + ".new", dest)
    p = desktop_entry_path()
    d = os.path.dirname(p)
    os.makedirs(d, exist_ok=True)
    with open(p + ".new", "w", encoding="utf-8") as f:
        f.write(desktop_entry_text())
    os.chmod(p + ".new", 0o644)
    os.replace(p + ".new", p)
    _refresh_desktop_db(d)


def remove_desktop_entry():
    """Remove the launcher and our copy of the script. The file you ran it from stays."""
    p, c = desktop_entry_path(), user_copy_path()
    for f in (p, c):
        try:
            os.unlink(f)
        except FileNotFoundError:
            pass
    try:
        os.rmdir(os.path.dirname(c))  # only if empty
    except OSError:
        pass
    _refresh_desktop_db(os.path.dirname(p))


# ---------------------------------------------------------------- helper (root)
def scan(uuid):
    """Runs as root via pkexec. Streams JSON lines. Read-only mount."""
    from concurrent.futures import ThreadPoolExecutor
    if not re.fullmatch(r"[0-9a-fA-F-]+", uuid):
        sys.exit("bad uuid")
    lock = threading.Lock()
    stop_on_eof()

    def emit(o):
        with lock:
            print(json.dumps(o), flush=True)

    tmp = mount_tmp(uuid, "subvolid=5,ro,nodev,nosuid,noexec")
    try:
        usage = sh("btrfs", "filesystem", "usage", "-b", tmp)
        subs = []
        for line in sh("btrfs", "subvolume", "list", "-q", "-u", "-g", tmp).splitlines():
            if " path " not in line:
                continue
            path = line.split(" path ", 1)[1].removeprefix("<FS_TREE>/")
            g = lambda p: (re.search(p, line) or [None, "-"])[1]
            subs.append({"id": int(g(r"ID (\d+)")), "path": path,
                         "uuid": g(r" uuid (\S+)"), "parent": g(r"parent_uuid (\S+)"),
                         "gen": g(r" gen (\d+)")})
        by_uuid = {s["uuid"]: s["path"] for s in subs}
        for s in subs:
            s["snapshot_of"] = by_uuid.get(s["parent"])
            s["is_snap"] = s["parent"] != "-"  # true even if its source was deleted

        num = lambda p: int((re.search(p, usage, re.M) or [0, 0])[1])
        chunks = [{"kind": m[0], "profile": m[1], "size": int(m[2]), "used": int(m[3])}
                  for m in re.findall(
                      r"^(Data|Metadata|System),(\w+): Size:(\d+), Used:(\d+)", usage, re.M)]
        mu = re.search(r"Device unallocated:\s+(\d+)", usage)
        emit({"type": "overview", "size": num(r"Device size:\s+(\d+)"),
              "unalloc": int(mu[1]) if mu else None,
              "used": num(r"^\s+Used:\s+(\d+)"),
              "free": num(r"Free \(estimated\):\s+(\d+)"),
              "chunks": chunks, "subvols": subs})

        quota = {}  # fast path: qgroups, only if already enabled
        try:
            for line in sh("btrfs", "qgroup", "show", "--raw", tmp).splitlines():
                m = re.match(r"0/(\d+)\s+(\d+)\s+(\d+)", line)
                if m:
                    quota[int(m[1])] = (int(m[2]), int(m[3]))
        except Exception:
            pass
        emit({"type": "quota", "on": bool(quota)})  # the GUI offers to turn it on when off

        # `btrfs filesystem du` on a subvolume also walks into subvolumes nested inside it
        # (root/swap inside root), which would count their data twice. So measure the deepest
        # first and let each parent subtract its direct children's raw numbers. Qgroup numbers
        # are per subvolume already and need no correction.
        paths = {s["path"]: s for s in subs}

        def parent_id(path):
            while "/" in path:
                path = path.rsplit("/", 1)[0]
                if path in paths:
                    return paths[path]["id"]

        kids = {s["id"]: [] for s in subs}
        for s in subs:
            pid = parent_id(s["path"])
            if pid is not None:
                kids[pid].append(s["id"])
        raw = {}  # id -> (total, exclusive) exactly as du reported them
        measured = {s["id"]: threading.Event() for s in subs}

        def adjusted(s, rawmap):
            total, excl = rawmap[s["id"]]
            for k in kids[s["id"]]:
                t, e = rawmap.get(k, (0, 0))
                total, excl = max(total - t, 0), max(excl - e, 0)
            return total, excl

        def report(s, total, excl, **extra):
            emit({"type": "size", "id": s["id"], "total": total, "exclusive": excl,
                  "shared": total - excl, **extra})

        # Cache of the last complete scan. A snapshot's "exclusive" depends on every other
        # subvolume, so numbers are only reused as final when no subvolume anywhere changed
        # (same ids, uuids and generations). Otherwise they are shown at once as "cached"
        # and every subvolume is measured again.
        key = lambda s: f"{s['id']}:{s['uuid']}"
        sig = [[s["id"], s["uuid"], s["gen"]] for s in sorted(subs, key=lambda s: s["id"])]
        old = cache_load(uuid) if not quota else None
        cached = {}
        if old:
            for s in subs:
                v = old["sizes"].get(key(s))
                if isinstance(v, list) and len(v) == 2:
                    cached[s["id"]] = (int(v[0]), int(v[1]))
        exact = bool(old) and old["sig"] == sig and len(cached) == len(subs)
        if cached and exact:
            raw.update(cached)
        todo = subs
        if exact:
            todo = []
            for s in subs:
                report(s, *adjusted(s, cached))
                measured[s["id"]].set()
        elif cached and len(cached) == len(subs):
            for s in subs:
                report(s, *adjusted(s, cached), cached=True)

        def measure(s):
            try:
                failed = False
                if s["id"] in quota:
                    total, excl = quota[s["id"]]
                else:
                    try:
                        out = shc(*SCAN_LOW, "btrfs", "filesystem", "du", "-s", "--raw",
                                  os.path.join(tmp, s["path"])).strip().splitlines()[-1]
                        total, excl = (int(x) for x in out.split(None, 3)[:2])
                        raw[s["id"]] = (total, excl)
                    except Exception:
                        total = excl = 0
                        failed = True  # not "0 B": the GUI says it could not measure
                    for k in kids[s["id"]] if not failed else ():  # children are already done:
                        measured[k].wait()  # they were queued first (deepest first)
                        t, e = raw.get(k, (0, 0))
                        total, excl = max(total - t, 0), max(excl - e, 0)
                if _stop.is_set():
                    return
                report(s, total, excl, **({"failed": True} if failed else {}))
            finally:
                measured[s["id"]].set()

        with ThreadPoolExecutor(SCAN_JOBS) as ex:
            list(ex.map(measure, sorted(todo, key=lambda s: -s["path"].count("/"))))
        if not quota and not exact and not _stop.is_set() and len(raw) == len(subs):
            cache_save(uuid, {"sig": sig, "sizes": {key(s): list(raw[s["id"]]) for s in subs}})
    finally:
        unmount_tmp(tmp)


def snapshot_family(subs, s):
    """`s` plus every subvolume that shares its origin: its source and all snapshots of it."""
    by_path = {x["path"]: x for x in subs}

    def origin(x):
        seen = set()
        while x["snapshot_of"] in by_path and x["path"] not in seen:
            seen.add(x["path"])
            x = by_path[x["snapshot_of"]]
        return x["path"]
    o = origin(s)
    return [x for x in subs if origin(x) == o]


def family_frees(fam):
    """About how much deleting the whole family frees, or None if unknown or a family of one.

    Each member's exclusive size misses what the members only share with each other. That
    is at most the biggest member's shared size, so add it. Data a member also shares with
    something outside the family makes this an upper estimate.
    """
    if len(fam) < 2 or any("exclusive" not in x or x.get("failed") for x in fam):
        return None
    return min(sum(x["exclusive"] for x in fam) + max(x["shared"] for x in fam),
               sum(x["total"] for x in fam))


def parse_change(line, sub):
    """rsync --itemize line (snapshot -> live, dry run) -> change dict or None."""
    line = line.rstrip("\n")
    m = re.match(r"\*deleting\s+(.+)$", line)
    if m:  # exists in live, not in snapshot
        name, kind = m[1], "add"
    else:
        m = re.match(r"^([<>ch.*])([fdLDS])(\S{9}) (.+)$", line)
        if not m or m[2] == "d" or m[1] not in "<>c":
            return None
        name = m[4].split(" -> ")[0] if m[2] == "L" else m[4]
        kind = "del" if m[3].startswith("+") else "mod"
    if name.endswith("/"):
        return None
    return {"k": kind, "p": f"{sub}/{name}" if sub else name}


def is_hidden(p):
    """True if any component of the relative path p starts with a dot (dotfile or dotdir)."""
    return any(part.startswith(".") for part in p.split("/") if part not in ("", ".", ".."))


def order_folders(rows, sort="default"):
    """rows: [(count, path, counts)]. Normal folders first, biggest first; hidden ones
    (.cache, .config, anything below a dot folder) after them, so the important changes
    are not buried under cache churn. sort="name" orders by name instead of by count."""
    if sort == "name":
        return sorted(rows, key=lambda r: (is_hidden(r[1]), r[1].lower()))
    return sorted(rows, key=lambda r: (is_hidden(r[1]), -r[0], r[1]))


SORT_MODES = (("default", "Default order"), ("name", "Name"),
              ("size", "Size, largest first"), ("kind", "Added, changed, deleted"))


def order_changes(changes, sort="default"):
    """Change dicts, hidden paths always after normal ones. Inside each group:
    default = as found, name = by path, size = largest first (unknown sizes last),
    kind = added, then changed, then deleted."""
    keys = {"name": lambda c: c["p"].lower(),
            "size": lambda c: (-c["s"] if "s" in c else 1, c["p"].lower()),
            "kind": lambda c: ({"add": 0, "mod": 1, "del": 2}.get(c["k"], 3), c["p"].lower())}
    key = keys.get(sort)
    out = []
    for hid in (False, True):
        grp = [c for c in changes if is_hidden(c["p"]) == hid]
        out += sorted(grp, key=key) if key else grp
    return out


def new_tally():
    """Per-directory change counts, for browsing a diff folder by folder.
    rec: dir -> counts of everything below it; here: dir -> counts of files directly in it;
    kids: dir -> set of its sub-directories that contain changes. "" is the top."""
    return {"rec": {}, "here": {}, "kids": {}}


def tally_add(t, p, kind):
    parts = p.split("/")
    d = ""
    for part in parts[:-1]:
        t["rec"].setdefault(d, {"add": 0, "mod": 0, "del": 0})[kind] += 1
        nd = f"{d}/{part}" if d else part
        t["kids"].setdefault(d, set()).add(nd)
        d = nd
    t["rec"].setdefault(d, {"add": 0, "mod": 0, "del": 0})[kind] += 1
    t["here"].setdefault(d, {"add": 0, "mod": 0, "del": 0})[kind] += 1


def tally_view(t, d, kind="all"):
    """(sub-directories of d as [(path, counts)], number of changed files directly in d),
    both restricted to `kind` ('all', 'add', 'mod' or 'del')."""
    def n(c):
        return sum(v for k, v in c.items() if kind in ("all", k))
    subs = [(s, t["rec"][s]) for s in t["kids"].get(d, ()) if n(t["rec"][s])]
    return subs, n(t["here"].get(d, {}))


def tally_descend(t, d, kind="all"):
    """Skip over folders that only lead to one other folder (/home/you/... → you), so
    the list starts where the changes actually branch out."""
    while True:
        subs, files = tally_view(t, d, kind)
        if files or len(subs) != 1:
            return d
        d = subs[0][0]


def change_size(snap_root, live_root, c):
    """Size in bytes of the changed file: the live one, or the snapshot's if it was deleted.
    None if it cannot be read (a race with a change, a dangling link, ...)."""
    try:
        return os.lstat(os.path.join(live_root if c["k"] != "del" else snap_root, c["p"])).st_size
    except OSError:
        return None


# Normal paths first, then dot paths, so .cache churn does not come before the real changes.
DIFF_PASSES = (["--exclude=.*"],
               ["--include=.*", "--include=**/.*/***", "--include=.*/***", "--include=*/",
                "--exclude=*"])


def diff(uuid, snap, live, sub):
    sub = "" if sub == "." else sub.strip("/")
    check_rel(sub)
    stop_on_eof()
    with mounted(uuid, snap) as a, mounted(uuid, live) as b:
        sa, sb = os.path.join(a, sub), os.path.join(b, sub)
        if not inside(a, sa) or not inside(b, sb):  # a symlink must not lead out of the mount
            sys.exit("path escapes subvolume")
        for filt in DIFF_PASSES:
            # -8: keep non-ASCII names as they are (pkexec's C locale would turn them into \#303\#251)
            # SCAN_LOW, not LOW: someone is waiting on this
            p = subprocess.Popen([*SCAN_LOW, "rsync", "-8rlnix", "--delete", *filt, sa + "/", sb + "/"],
                                 stdout=subprocess.PIPE, text=True, encoding="utf-8",
                                 errors="surrogateescape")
            _live.add(p)
            try:
                for line in p.stdout:
                    c = parse_change(line, sub)
                    if c:
                        n = change_size(a, b, c)
                        if n is not None:
                            c["s"] = n
                        print(json.dumps(c), flush=True)
                rc = p.wait()
            finally:
                if p.poll() is None:  # an error above: stop rsync before the mounts go away
                    p.kill()
                    p.wait()
                p.stdout.close()
                _live.discard(p)
            if rc:
                sys.exit(rc)


# ---- health watcher (root helper) -------------------------------------------
def parse_devstats(out):
    ds = {}
    for l in out.splitlines():
        m = re.match(r"\[(.+?)\]\.(\w+)\s+(\d+)", l)
        if m:
            ds.setdefault(m[1], {})[m[2]] = int(m[3])
    return ds


def parse_scrub(out):
    kv = {}
    for l in out.splitlines():
        m = re.match(r"\s*([A-Za-z_ ]+?):\s+(.*)$", l)
        if m:
            kv[m[1].strip().lower().replace(" ", "_")] = m[2].strip()
    return kv


def parse_balance(out):
    if "cancel requested" in out:
        state = "cancelling"
    elif "is paused" in out:
        state = "paused"
    elif "is running" in out:
        state = "running"
    else:
        return {"state": "idle"}
    m = re.search(r"(\d+) out of about (\d+) chunks balanced", out)
    return {"state": state, "done": int(m[1]) if m else 0, "total": int(m[2]) if m else 0}


def watch(uuid, mnt):
    """Emit health JSON every 3 s; read 'start'/'cancel' from stdin; exit on EOF."""
    import select
    check_uuid(uuid)
    if sh("findmnt", "-n", "-o", "UUID,FSTYPE", "--mountpoint", mnt).split() != [uuid, "btrfs"]:
        sys.exit("not that filesystem")
    bal, buf = None, b""
    while True:
        ds, sc, err, usage, end = {}, {}, "", {}, None
        for what in ("dev", "scrub"):
            try:
                if what == "dev":
                    ds = parse_devstats(sh("btrfs", "device", "stats", mnt))
                else:
                    sc = parse_scrub(sh("btrfs", "scrub", "status", "-R", mnt))
            except subprocess.CalledProcessError as e:
                err = (e.stderr or str(e)).strip()
        try:
            m = re.search(r"Device unallocated:\s+(\d+)",
                          sh("btrfs", "filesystem", "usage", "-b", mnt))
            usage = {"unalloc": int(m[1])} if m else {}
        except subprocess.CalledProcessError:
            pass
        if bal and bal.poll() is not None:
            end = {"rc": bal.returncode, "err": (bal.errf.seek(0), bal.errf.read())[1].strip()}
            bal = None
        r = subprocess.run(["btrfs", "balance", "status", mnt], capture_output=True, text=True)
        print(json.dumps({"type": "health", "devices": ds, "scrub": sc, "error": err,
                          "usage": usage, "balance": parse_balance(r.stdout),
                          "balance_end": end}), flush=True)
        if select.select([0], [], [], 3)[0]:
            chunk = os.read(0, 4096)
            if not chunk:
                return  # GUI closed the pipe (a running balance keeps going in the kernel)
            buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            cmd = line.decode("utf-8", "replace").strip()
            if cmd in ("start", "cancel"):
                subprocess.run(["btrfs", "scrub", cmd, mnt], capture_output=True)
            elif cmd == "balance-cancel":
                subprocess.run(["btrfs", "balance", "cancel", mnt], capture_output=True)
            else:
                m = re.fullmatch(r"balance (\d{1,2})", cmd)
                if m and int(m[1]) <= 90 and (bal is None or bal.poll() is not None):
                    n = int(m[1])
                    errf = tempfile.TemporaryFile("w+")
                    bal = subprocess.Popen(
                        ["btrfs", "balance", "start", f"-dusage={n}", f"-musage={n}", mnt],
                        stdout=subprocess.DEVNULL, stderr=errf, text=True)
                    bal.errf = errf


def mkdirs_like(dst_dir, a, b):
    """makedirs for dst_dir (under b); each new directory gets the owner and mode of its twin
    in the snapshot (under a), not root:root."""
    todo, d = [], dst_dir
    while not os.path.isdir(d):
        todo.append(d)
        d = os.path.dirname(d)
    for d in reversed(todo):
        os.mkdir(d)
        try:
            st = os.stat(os.path.join(a, os.path.relpath(d, b)))
            os.chown(d, st.st_uid, st.st_gid)
            os.chmod(d, st.st_mode & 0o7777)
        except OSError:
            pass


def open_dir_beneath(base, parts, like=None):
    """Directory fd for base/parts, one O_NOFOLLOW step at a time, so a symlink swapped in by
    someone else can never lead outside base. Missing directories are created (owner and mode
    copied from their twin under `like`, the read-only snapshot, when given)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(base, flags)
    try:
        for i, part in enumerate(parts):
            try:
                nfd = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                os.mkdir(part, dir_fd=fd)
                nfd = os.open(part, flags, dir_fd=fd)
                if like:
                    try:
                        st = os.stat(os.path.join(like, *parts[:i + 1]))
                        os.fchown(nfd, st.st_uid, st.st_gid)
                        os.fchmod(nfd, st.st_mode & 0o7777)
                    except OSError:
                        pass
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def restore_into(a, b, rel, mode):
    """Copy rel from snapshot mount a into live mount b. Returns the restored relative path."""
    parts = rel.split("/")
    name, dirs = parts[-1], parts[:-1]
    if not name or name in (".", ".."):
        sys.exit("bad path")
    src = os.path.join(a, rel)
    if not inside(a, os.path.dirname(src)):  # snapshot is read-only, so a check is race-free
        sys.exit("path escapes subvolume")
    try:
        fd = open_dir_beneath(b, dirs, like=a)
    except OSError as e:
        sys.exit(f"cannot open the target folder safely: {e.strerror or e}")
    try:
        exists = lambda n: _lexists(fd, n)
        if mode == "copy" and exists(name):  # never clobber
            name += ".restored"
            while exists(name):
                name += "~"
        tmp = name + ".restoring"
        if exists(tmp):
            sys.exit("leftover " + tmp + " next to the target; remove it first")
        via = f"/proc/self/fd/{fd}/{tmp}"
        try:  # copy beside the target, then rename over it: a failed copy never loses the file
            subprocess.run(["cp", "-a", "--reflink=auto", "--", src, via], check=True,
                           pass_fds=(fd,))
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            subprocess.run(["rm", "-rf", "--", via], pass_fds=(fd,))
            raise
        return "/".join(dirs + [name])
    finally:
        os.close(fd)


def _lexists(fd, n):
    try:
        os.stat(n, dir_fd=fd, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def restore(uuid, snap, live, rel, mode):
    check_rel(rel)
    if not rel or mode not in ("copy", "overwrite"):
        sys.exit("bad arguments")
    with mounted(uuid, snap) as a, mounted(uuid, live, ro=False) as b:
        print(json.dumps({"dest": restore_into(a, b, rel, mode)}))


def export_file(a, rel, uid):
    """Copy the regular file rel out of the read-only mount a into a fresh private directory
    under /var/tmp, owned by uid, so the user's own apps can open it. Returns (dir, file)."""
    import stat
    src = os.path.join(a, rel)
    name = os.path.basename(rel)
    if not name or not inside(a, os.path.dirname(src)):
        sys.exit("path escapes subvolume")
    if not os.path.lexists(src):
        sys.exit("not in this snapshot")
    if not stat.S_ISREG(os.lstat(src).st_mode):
        sys.exit("only regular files can be opened (not links or folders)")
    d = tempfile.mkdtemp(prefix="btrfs-space-view-", dir="/var/tmp")
    try:
        dest = os.path.join(d, name)
        subprocess.run(["cp", "-a", "--reflink=auto", "--", src, dest], check=True)
        os.chown(dest, uid, -1)
        os.chown(d, uid, -1)
        return d, dest
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise


def export(uuid, subvol, rel, uid):
    check_rel(rel)
    if not rel or not uid.isdigit():
        sys.exit("bad arguments")
    with mounted(uuid, subvol) as a:
        d, dest = export_file(a, rel, int(uid))
    print(json.dumps({"dir": d, "path": dest}))


BROWSE_DIR = "/run/btrfs-space"


def snap_browse(uuid, subvol):
    """Mount a snapshot read-only in the real namespace so Files can show it; unmount on stdin EOF."""
    check_uuid(uuid)
    subvol = subvol.strip("/")
    check_rel(subvol)
    if not subvol:
        sys.exit("bad path")
    os.makedirs(BROWSE_DIR, mode=0o755, exist_ok=True)
    os.chmod(BROWSE_DIR, 0o755)
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", subvol)[-40:].strip("_") or "snapshot"
    mnt = tempfile.mkdtemp(prefix=name + "-", dir=BROWSE_DIR)
    mounted_ok = False
    try:
        os.chmod(mnt, 0o755)
        sh("mount", "-o", f"ro,subvol=/{subvol},nodev,nosuid,noexec", f"UUID={uuid}", mnt)
        mounted_ok = True
        print(json.dumps({"path": mnt}), flush=True)
        try:
            sys.stdin.read()
        except Exception:
            pass
    finally:
        # lazy unmount if a file manager still has it open
        if mounted_ok and subprocess.run(["umount", mnt]).returncode:
            subprocess.run(["umount", "-l", mnt])
        try:
            os.rmdir(mnt)
        except OSError:
            pass


def snap_create(uuid, src, dest, mode):
    src, dest = src.strip("/"), dest.strip("/")
    check_rel(src)
    check_rel(dest)
    if not src or not dest or mode not in ("ro", "rw"):
        sys.exit("bad arguments")
    with top(uuid) as t:
        s, d = os.path.join(t, src), os.path.join(t, dest)
        if not inside(t, s) or not inside(t, os.path.dirname(d)):
            sys.exit("path escapes the filesystem")
        if os.path.lexists(d):
            sys.exit("destination already exists")
        sh("btrfs", "subvolume", "show", s)  # must be a subvolume
        os.makedirs(os.path.dirname(d), exist_ok=True)
        sh("btrfs", "subvolume", "snapshot", *(["-r"] if mode == "ro" else []), s, d)
    print(json.dumps({"dest": dest}))


def quota_enable(uuid):
    """Turn on qgroup accounting, then wait for the first rescan. After that scans read sizes
    from the qgroups instead of walking every file. Undo: btrfs quota disable <mountpoint>."""
    with top(uuid) as t:
        sh("btrfs", "quota", "enable", t)
        subprocess.run(["btrfs", "quota", "rescan", "-w", t], capture_output=True)  # -w: wait
        sh("btrfs", "qgroup", "show", "--raw", t)  # fails if quotas did not come on
    print(json.dumps({"enabled": True}))


def snap_delete(uuid, path):
    path = path.strip("/")
    check_rel(path)
    if not path:
        sys.exit("bad path")
    with top(uuid) as t:
        p = os.path.join(t, path)
        if not inside(t, os.path.dirname(p)):
            sys.exit("path escapes the filesystem")
        m = re.search(r"Parent UUID:\s+(\S+)", sh("btrfs", "subvolume", "show", p))
        if not m or m[1] == "-":
            sys.exit("Refusing: this is not a snapshot.")
        for line in sh("btrfs", "subvolume", "list", t).splitlines():
            if re.search(r" path (<FS_TREE>/)?" + re.escape(path) + "/", line):
                sys.exit("Refusing: it contains other subvolumes.")
        sh("btrfs", "subvolume", "delete", p)
    print(json.dumps({"deleted": path}))


# ---- scheduled snapshots (root helper) ---------------------------------------
SCHED_DIR = "_btrfs-space-auto"  # top-level directory holding every snapshot we make
SCHED_CONF = "/etc/btrfs-space/schedule.json"
SCHED_UNIT = "btrfs-space-snap"
UNIT_DIR = "/etc/systemd/system"
SNAP_RE = re.compile(r"auto-\d{8}-\d{6}")


def sched_conf(uuid, c):
    """Validate a schedule (also re-validated by the unattended run). Exits if bad."""
    check_uuid(uuid)
    subs = c.get("subvols")
    nums = [c.get(k) for k in ("keep", "min_free_gib", "hour", "minute")]
    if not (isinstance(subs, list) and 1 <= len(subs) <= 8 and len(set(subs)) == len(subs)
            and all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9._@-]+", s)
                    and s not in (".", "..", SCHED_DIR) for s in subs)
            and all(type(n) is int for n in nums)
            and 1 <= nums[0] <= 365 and 0 <= nums[1] <= 100000
            and 0 <= nums[2] <= 23 and 0 <= nums[3] <= 59):
        sys.exit("bad schedule")
    return {"uuid": uuid, "subvols": subs, "keep": nums[0], "min_free_gib": nums[1],
            "hour": nums[2], "minute": nums[3]}


def sched_saved():
    """The saved schedule, validated, or None if it is missing or unusable. Never exits."""
    try:
        with open(SCHED_CONF) as f:
            raw = json.load(f)
        return sched_conf(str(raw.get("uuid", "")), raw)
    except (OSError, ValueError, AttributeError, SystemExit):
        return None


def sched_install(uuid, raw):
    try:
        c = json.loads(raw)
    except ValueError:
        sys.exit("bad schedule")
    c = sched_conf(uuid, c if isinstance(c, dict) else {})
    svc = ("[Unit]\nDescription=Btrfs Space scheduled snapshots (created by btrfs-space)\n\n"
           "[Service]\nType=oneshot\nNice=19\nIOSchedulingClass=idle\n"
           f"ExecStart={PY} {INSTALLED} --sched-run\n")
    tim = ("[Unit]\nDescription=Btrfs Space scheduled snapshots (created by btrfs-space)\n\n"
           f"[Timer]\nOnCalendar=*-*-* {c['hour']:02d}:{c['minute']:02d}:00\nPersistent=true\n\n"
           "[Install]\nWantedBy=timers.target\n")
    paths = (SCHED_CONF, f"{UNIT_DIR}/{SCHED_UNIT}.service", f"{UNIT_DIR}/{SCHED_UNIT}.timer")
    prev = {}
    for p in paths:  # what is there now, so a failed update can put it back
        try:
            with open(p) as f:
                prev[p] = f.read()
        except OSError:
            prev[p] = None
    install_helper()  # root-owned copy the service will run (checks the directory too)
    try:
        os.makedirs(os.path.dirname(SCHED_CONF), exist_ok=True)
        write_atomic(SCHED_CONF, json.dumps(c, indent=1) + "\n")
        write_atomic(f"{UNIT_DIR}/{SCHED_UNIT}.service", svc)
        write_atomic(f"{UNIT_DIR}/{SCHED_UNIT}.timer", tim)
        sh("systemctl", "daemon-reload")
        sh("systemctl", "enable", f"{SCHED_UNIT}.timer")
        sh("systemctl", "restart", f"{SCHED_UNIT}.timer")  # pick up a changed time
    except (OSError, subprocess.CalledProcessError) as e:
        if all(v is None for v in prev.values()):
            sched_remove(quiet=True)  # first install: never leave a half-installed schedule
        else:  # an update: put the previous, working schedule back
            for p, text in prev.items():
                try:
                    if text is None:
                        os.unlink(p)
                    else:
                        write_atomic(p, text)
                except OSError:
                    pass
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
            subprocess.run(["systemctl", "restart", f"{SCHED_UNIT}.timer"], capture_output=True)
        sys.exit("install failed: " + str(getattr(e, "stderr", None) or e).strip())
    print(json.dumps({"installed": True}))


def sched_remove(quiet=False):
    """Remove timer, service and config. Snapshots and the installed helper stay."""
    subprocess.run(["systemctl", "disable", "--now", f"{SCHED_UNIT}.timer"], capture_output=True)
    for p in (f"{UNIT_DIR}/{SCHED_UNIT}.timer", f"{UNIT_DIR}/{SCHED_UNIT}.service", SCHED_CONF):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    if not quiet:
        print(json.dumps({"removed": True}))


def free_bytes(mnt):
    m = re.search(r"Free \(estimated\):\s+(\d+)", sh("btrfs", "filesystem", "usage", "-b", mnt))
    if not m:
        sys.exit("cannot read free space")
    return int(m[1])


def sched_managed(d):
    """Snapshots this feature made in directory d, oldest first. Anything else is ignored:
    the name must match, and it must be a read-only snapshot with no subvolumes inside."""
    out = []
    for n in sorted(os.listdir(d)):
        p = os.path.join(d, n)
        if not SNAP_RE.fullmatch(n) or os.path.islink(p) or not os.path.isdir(p):
            continue
        try:
            info = sh("btrfs", "subvolume", "show", p)
            nested = sh("btrfs", "subvolume", "list", "-o", p).strip()
        except subprocess.CalledProcessError:
            continue
        m = re.search(r"Parent UUID:\s+(\S+)", info)
        if m and m[1] != "-" and re.search(r"Flags:.*readonly", info) and not nested:
            out.append(p)
    return out


def sched_run(dry=False):
    """Unattended run (systemd) or preview (dry): snapshot, then prune. Exit 1 on skip/error."""
    import datetime
    try:
        with open(SCHED_CONF) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        sys.exit("no schedule configured")
    c = sched_conf(str(raw.get("uuid", "")) if isinstance(raw, dict) else "",
                   raw if isinstance(raw, dict) else {})
    emit = lambda **o: print(json.dumps(o), flush=True)
    rc = 0
    with top(c["uuid"], ro=dry) as t:
        base = os.path.join(t, SCHED_DIR)
        if os.path.lexists(base) and (os.path.islink(base) or not os.path.isdir(base)):
            sys.exit("unexpected " + SCHED_DIR)
        need = c["min_free_gib"] * 1024 ** 3
        stamp = datetime.datetime.now().strftime("auto-%Y%m%d-%H%M%S")
        for name in c["subvols"]:
            src, d = os.path.join(t, name), os.path.join(base, name)
            rel = f"{SCHED_DIR}/{name}/{stamp}"
            try:
                if os.path.islink(src) or not inside(t, d):
                    raise ValueError("bad path")
                sh("btrfs", "subvolume", "show", src)  # must be a subvolume
                keep = c["keep"]
                free = free_bytes(t)
                if free < need:
                    emit(event="skip", subvol=name, free=free, need=need)
                    rc = 1
                elif dry:
                    emit(event="would_create", subvol=name, path=rel)
                    keep -= 1  # the new one counts
                else:
                    os.makedirs(d, exist_ok=True)
                    sh("btrfs", "subvolume", "snapshot", "-r", src, os.path.join(d, stamp))
                    emit(event="created", subvol=name, path=rel)
                have = sched_managed(d) if os.path.isdir(d) else []
                for p in have[:max(0, len(have) - keep)]:
                    if dry:
                        emit(event="would_delete", path=os.path.relpath(p, t))
                    else:
                        sh("btrfs", "subvolume", "delete", p)
                        emit(event="deleted", path=os.path.relpath(p, t))
            except (subprocess.CalledProcessError, ValueError, OSError) as e:
                emit(event="error", subvol=name,
                     error=str(getattr(e, "stderr", None) or e).strip()[-200:])
                rc = 1
    sys.exit(rc)


# ---- btrbk backups (root helper): the app writes btrbk's config and runs btrbk ---
BK_CONF = "/etc/btrfs-space/btrbk.conf"
BK_JSON = "/etc/btrfs-space/backup.json"  # the app's own settings; the only input the runs trust
BK_RUN = "/run/btrfs-space"
BK_SRC, BK_DST = BK_RUN + "/src", BK_RUN + "/dst"  # private mounts, only inside our namespace
BK_SNAPDIR = "_btrfs-space-btrbk"
BK_UNIT = "btrfs-space-backup"


def bk_conf(uuid, c):
    """Validate backup settings (re-validated on every run). Exits if bad."""
    check_uuid(uuid)
    subs, dest, ddir = c.get("subvols"), c.get("dest_uuid", ""), c.get("dest_dir")
    nums = [c.get("snap_days"), c.get("keep_days")]
    auto, hh, mm = c.get("auto", False), c.get("hour", 3), c.get("minute", 30)
    if dest and isinstance(dest, str):  # non-strings are rejected by the check below
        check_uuid(dest)
    if not (isinstance(subs, list) and 1 <= len(subs) <= 8 and len(set(subs)) == len(subs)
            and all(isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9._@-]+", s)
                    and s not in (".", "..", SCHED_DIR, BK_SNAPDIR) for s in subs)
            and isinstance(dest, str) and dest.lower() != uuid.lower()
            and isinstance(ddir, str) and re.fullmatch(r"[A-Za-z0-9._-]+", ddir)
            and ddir not in (".", "..")
            and all(type(n) is int for n in nums)
            and type(auto) is bool and type(hh) is int and type(mm) is int
            and 0 <= hh <= 23 and 0 <= mm <= 59
            and 1 <= nums[0] <= 365 and 1 <= nums[1] <= 3650):
        sys.exit("bad backup settings (the destination must be a different filesystem)")
    return {"uuid": uuid, "subvols": subs, "dest_uuid": dest, "dest_dir": ddir,
            "snap_days": nums[0], "keep_days": nums[1],
            "auto": auto, "hour": hh, "minute": mm}


def bk_saved():
    """The saved backup settings, validated, or None if missing or unusable. Never exits."""
    try:
        with open(BK_JSON) as f:
            raw = json.load(f)
        return bk_conf(str(raw.get("uuid", "")), raw)
    except (OSError, ValueError, AttributeError, SystemExit):
        return None


def bk_text(c):
    out = ["# Written by btrfs-space. Change it in the app; the app rewrites this file.",
           "timestamp_format        long",
           f"snapshot_preserve_min   {c['snap_days']}d", "snapshot_preserve       no",
           f"target_preserve_min     {c['keep_days']}d", "target_preserve         no",
           "incremental             yes", "",
           f"volume {BK_SRC}", f"  snapshot_dir {BK_SNAPDIR}"]
    if c["dest_uuid"]:
        out.append(f"  target send-receive {BK_DST}/{c['dest_dir']}")
    out += [f"  subvolume {s}" for s in c["subvols"]]
    return "\n".join(out) + "\n"


@contextlib.contextmanager
def bk_mounts(c, ro):
    """Mount source (and destination) top levels at fixed paths; gone with our namespace."""
    mounts = [(c["uuid"], BK_SRC)] + ([(c["dest_uuid"], BK_DST)] if c["dest_uuid"] else [])
    done = []
    os.makedirs(BK_RUN, mode=0o700, exist_ok=True)
    try:
        for u, d in mounts:
            os.makedirs(d, exist_ok=True)
            sh("mount", "-o", f"{'ro' if ro else 'rw'},subvolid=5,nodev,nosuid,noexec", f"UUID={u}", d)
            done.append(d)
        yield
    finally:
        for d in reversed(done):
            subprocess.run(["umount", d])


def bk_timer(c):
    """Install (c["auto"]) or remove the daily backup timer."""
    names = [f"{UNIT_DIR}/{BK_UNIT}.{e}" for e in ("service", "timer")]
    if not c["auto"]:
        subprocess.run(["systemctl", "disable", "--now", f"{BK_UNIT}.timer"], capture_output=True)
        for n in names:
            try:
                os.unlink(n)
            except FileNotFoundError:
                pass
        subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        return
    desc = "Description=Btrfs Space backups via btrbk (created by btrfs-space)\n\n"
    svc = ("[Unit]\n" + desc + "[Service]\nType=oneshot\nNice=19\nIOSchedulingClass=idle\n"
           f"TimeoutStartSec=infinity\nExecStart={PY} {INSTALLED} --bk-auto\n")
    tim = ("[Unit]\n" + desc + f"[Timer]\nOnCalendar=*-*-* {c['hour']:02d}:{c['minute']:02d}:00\n"
           "Persistent=true\n\n[Install]\nWantedBy=timers.target\n")
    try:
        install_helper()
        write_atomic(names[0], svc)
        write_atomic(names[1], tim)
        sh("systemctl", "daemon-reload")
        sh("systemctl", "enable", f"{BK_UNIT}.timer")
        sh("systemctl", "restart", f"{BK_UNIT}.timer")
    except (OSError, subprocess.CalledProcessError) as e:
        sys.exit("settings saved, but the timer failed: " + str(getattr(e, "stderr", None) or e).strip())


def bk_write(uuid, raw):
    try:
        c = json.loads(raw)
    except ValueError:
        sys.exit("bad backup settings")
    c = bk_conf(uuid, c if isinstance(c, dict) else {})
    if not shutil.which("btrbk"):
        sys.exit("btrbk is not installed")
    os.makedirs(os.path.dirname(BK_CONF), exist_ok=True)
    with bk_mounts(c, ro=False):
        os.makedirs(os.path.join(BK_SRC, BK_SNAPDIR), exist_ok=True)  # btrbk won't create it
        if c["dest_uuid"]:
            os.makedirs(os.path.join(BK_DST, c["dest_dir"]), exist_ok=True)
        write_atomic(BK_CONF + ".new", bk_text(c))
        r = subprocess.run(["btrbk", "-c", BK_CONF + ".new", "config", "print"],
                           capture_output=True, text=True)
        if r.returncode:  # keep any earlier good config
            os.unlink(BK_CONF + ".new")
            sys.exit("btrbk rejected the config: " + (r.stderr or r.stdout).strip()[-300:])
        os.replace(BK_CONF + ".new", BK_CONF)
        write_atomic(BK_JSON, json.dumps(c, indent=1) + "\n")
    bk_timer(c)
    print(json.dumps({"saved": True}))


def bk_remove():
    """Remove our btrbk config and timer. Snapshots and backups already made stay."""
    bk_timer({"auto": False})
    for p in (BK_CONF, BK_JSON):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    print(json.dumps({"removed": True}))


def bk_exec(action, interactive=False):
    """interactive (the app): JSON lines out, and EOF on stdin (Cancel, or the app closing)
    stops btrbk. Unattended (systemd): plain lines for the journal."""
    import signal
    try:
        with open(BK_JSON) as f:
            raw = json.load(f)
    except (OSError, ValueError):
        sys.exit("backups are not configured")
    c = bk_conf(str(raw.get("uuid", "")) if isinstance(raw, dict) else "",
                raw if isinstance(raw, dict) else {})
    with bk_mounts(c, ro=(action == "dryrun")):
        p = subprocess.Popen([*LOW, "btrbk", "-c", BK_CONF, action], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, start_new_session=True)
        if interactive:
            def guard():
                sys.stdin.read()
                try:
                    os.killpg(p.pid, signal.SIGTERM)  # btrbk and its send/receive together
                except OSError:
                    pass
            threading.Thread(target=guard, daemon=True).start()
        for line in p.stdout:  # btrbk's own text, shown as is: nothing to mis-parse
            line = line.rstrip("\n")
            print(json.dumps({"line": line}) if interactive else line, flush=True)
        sys.exit(p.wait())


# ---- btrfsmaintenance (root helper): edit its sysconfig file, regenerate its timers ----
BM_CONF = "/etc/sysconfig/btrfsmaintenance"
BM_REFRESH = "btrfsmaintenance-refresh.service"
BM_JOBS = {"scrub": ("none", "weekly", "monthly"),
           "balance": ("none", "daily", "weekly", "monthly"),
           "trim": ("none", "daily", "weekly", "monthly")}
BM_KEYS = [f"BTRFS_{j.upper()}_{k}" for j in BM_JOBS for k in ("PERIOD", "MOUNTPOINTS")]
BM_LINE = re.compile(r"""^(BTRFS_(?:SCRUB|BALANCE|TRIM)_(?:PERIOD|MOUNTPOINTS))=("[^"\n]*"|'[^'\n]*'|[^\s"'$`\;#]*)[ \t]*$""")


def bm_eval(path=None):
    """What the package itself sees: source the file in a clean sh and print our keys.
    None if the shell cannot read it. Unset keys come back as ''."""
    prog = '. "$1" >/dev/null 2>&1 || exit 1\n' + "".join(
        f'printf "%s\\0" "${{{k}-}}"\n' for k in BM_KEYS)
    r = subprocess.run(["env", "-i", "sh", "-c", prog, "sh", path or BM_CONF], capture_output=True)
    if r.returncode:
        return None
    return dict(zip(BM_KEYS, r.stdout.decode().split("\0")[:-1]))


def bm_check(changes):
    """changes: {job: {"period": str, "mounts": str}} (either field optional) -> {KEY: value}."""
    if not isinstance(changes, dict) or not changes:
        sys.exit("bad settings")
    kv = {}
    for job, c in changes.items():
        if job not in BM_JOBS or not isinstance(c, dict) or not c or set(c) - {"period", "mounts"}:
            sys.exit("bad settings")
        if "period" in c:
            if c["period"] not in BM_JOBS[job]:
                sys.exit(f"bad {job} period")
            kv[f"BTRFS_{job.upper()}_PERIOD"] = c["period"]
        if "mounts" in c:
            m = c["mounts"]
            if not isinstance(m, str) or not m:
                sys.exit(f"bad {job} mount points")
            if m != "auto":
                for d in m.split(":"):
                    if not re.fullmatch(r"/[A-Za-z0-9._/@+-]*", d) or ".." in d.split("/"):
                        sys.exit(f"bad mount point: {d}")
                    r = subprocess.run(["findmnt", "-n", "-o", "FSTYPE", "--mountpoint", d],
                                       capture_output=True, text=True)
                    if r.stdout.strip() != "btrfs":
                        sys.exit(f"{d} is not a mounted btrfs filesystem")
            kv[f"BTRFS_{job.upper()}_MOUNTPOINTS"] = m
    return kv


def bm_edit(text, kv):
    """Replace the KEY="value" lines in kv (last occurrence), append missing ones. Nothing else changes."""
    lines = text.split("\n")
    last = {}
    for i, l in enumerate(lines):
        m = BM_LINE.match(l)
        if m and m[1] in kv:
            last[m[1]] = i
    for k, i in last.items():
        lines[i] = f'{k}="{kv[k]}"'
    extra = [f'{k}="{v}"' for k, v in kv.items() if k not in last]
    if extra:
        if lines and lines[-1] == "":
            lines[-1:] = extra + [""]
        else:
            lines += extra
    return "\n".join(lines)


def bm_apply(raw):
    try:
        changes = json.loads(raw)
    except ValueError:
        sys.exit("bad settings")
    kv = bm_check(changes)
    try:
        with open(BM_CONF) as f:
            old = f.read()
    except OSError:
        sys.exit("btrfsmaintenance is not installed")
    new = bm_edit(old, kv)
    mode = os.stat(BM_CONF).st_mode & 0o777
    if not os.path.exists(BM_CONF + ".bak"):
        shutil.copyfile(BM_CONF, BM_CONF + ".bak")
    write_atomic(BM_CONF, new, mode)
    got = bm_eval()
    if got is None or any(got.get(k) != v for k, v in kv.items()):
        write_atomic(BM_CONF, old, mode)  # the shell must see exactly what we meant
        sys.exit("config restored: the file does not evaluate to the new values "
                 "(unusual syntax in it?). Edit it by hand.")
    r = subprocess.run(["systemctl", "start", BM_REFRESH], capture_output=True, text=True)
    if r.returncode:
        write_atomic(BM_CONF, old, mode)  # never leave a config its own tool rejected
        sys.exit("btrfsmaintenance-refresh failed, config restored: "
                 + (r.stderr or r.stdout).strip()[-300:])
    warn = []
    for k, v in kv.items():
        if k.endswith("_PERIOD"):
            job = k[6:-7].lower()
            on = subprocess.run(["systemctl", "is-active", f"btrfs-{job}.timer"],
                                capture_output=True, text=True).stdout.strip() == "active"
            if on != (v != "none"):
                warn.append(f"btrfs-{job}.timer is {'active' if on else 'not active'}, "
                            f"expected {'off' if v == 'none' else 'on'}")
    print(json.dumps({"applied": sorted(kv), "warn": warn}))


def serve(allowed):
    """Root session for the GUI: ONE password prompt, then many requests as JSON lines on
    stdin: {"id", "args"} starts a helper command, {"id", "stdin"} / {"id", "close"} talk to it.
    Output goes back as {"id", "o"} lines and a final {"id", "done", "err"}. Each command runs
    as its own process (so it keeps its own mount namespace and cancel-on-EOF behaviour).
    Exits after IDLE seconds with nothing running, or when the GUI goes away."""
    import time
    IDLE = 600
    allowed = set(allowed) - {"--serve", "--install-helper"}
    out_lock, kids, last = threading.Lock(), {}, [time.monotonic()]

    def emit(o):
        with out_lock:
            print(json.dumps(o), flush=True)

    def pump(rid, p):
        errs = []
        t = threading.Thread(target=lambda: errs.append(p.stderr.read()), daemon=True)
        t.start()
        for line in p.stdout:
            emit({"id": rid, "o": line})
        rc = p.wait()
        t.join()
        kids.pop(rid, None)
        last[0] = time.monotonic()
        emit({"id": rid, "done": rc, "err": errs[0] if errs else ""})

    def watchdog():
        while True:
            time.sleep(15)
            if not kids and time.monotonic() - last[0] > IDLE:
                os._exit(0)
    threading.Thread(target=watchdog, daemon=True).start()

    for line in sys.stdin:
        try:
            m = json.loads(line)
            rid = m["id"]
        except (ValueError, KeyError, TypeError):
            continue
        last[0] = time.monotonic()
        if "args" in m:
            a = m["args"]
            if not (isinstance(a, list) and a and all(isinstance(x, str) for x in a)
                    and a[0] in allowed):
                emit({"id": rid, "done": 2, "err": "refused"})
                continue
            p = subprocess.Popen([PY, INSTALLED, *a], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 errors="replace")
            kids[rid] = p
            threading.Thread(target=pump, args=(rid, p), daemon=True).start()
        else:
            p = kids.get(rid)
            try:
                if p and isinstance(m.get("stdin"), str):
                    p.stdin.write(m["stdin"])
                    p.stdin.flush()
                elif p and m.get("close"):
                    p.stdin.close()
            except (OSError, ValueError):
                pass
    for p in list(kids.values()):  # GUI gone: EOF makes each helper stop its children
        try:
            p.stdin.close()
        except (OSError, ValueError):
            pass
    time.sleep(2)
    for p in list(kids.values()):
        p.kill()


# ------------------------------------------------------------------------- GUI
def pkg_hint(pkg):
    """Install command for this distro's package manager."""
    for tool, cmd in (("apt", "sudo apt install"), ("dnf", "sudo dnf install"),
                      ("zypper", "sudo zypper install"), ("pacman", "sudo pacman -S")):
        if shutil.which(tool):
            return f"{cmd} {pkg}"
    return f"install the {pkg} package"


def restrict_filesystems(fs, only):
    """Guard rail for testing. fs: {uuid: [mount targets]}; only: "/mnt/a,/mnt/b" or empty.
    Keeps just the filesystems mounted at one of those exact mount points."""
    if not only:
        return fs
    wanted = {os.path.realpath(p.strip()) for p in only.split(",") if p.strip()}
    return {u: t for u, t in fs.items() if wanted & {os.path.realpath(x) for x in t}}


def list_filesystems():
    out = json.loads(sh("findmnt", "-lJ", "-t", "btrfs", "-o", "TARGET,UUID"))
    fs = {}
    for f in out.get("filesystems", []):
        if not f.get("uuid") or not f.get("target"):
            continue
        fs.setdefault(f["uuid"], []).append(f["target"])
    fs = restrict_filesystems(fs, os.environ.get("BTRFS_SPACE_ONLY", ""))
    return {u: ("/" if "/" in t else t[0]) for u, t in fs.items()}


def live_file_path(live, rel, uuid, mounts):
    """Where the live copy of rel (inside subvolume `live`) can be seen in the running system.
    mounts: findmnt rows with target/uuid/fsroot. The deepest mounted ancestor of the
    subvolume wins. None if that part of the filesystem is not mounted anywhere."""
    want = "/" + live.strip("/")
    best = None
    for m in mounts:
        root = (m.get("fsroot") or "").rstrip("/")
        if (m.get("uuid") or "").lower() != uuid.lower() or not m.get("target"):
            continue
        if want == root or want.startswith(root + "/"):
            if best is None or len(root) > len(best[0]):
                best = (root, m["target"])
    if not best:
        return None
    return os.path.normpath(os.path.join(best[1], want[len(best[0]):].lstrip("/"), rel))


def main():
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gio, GLib, Gtk

    size = lambda n: GLib.format_size_full(n, GLib.FormatSizeFlags.IEC_UNITS)
    esc = GLib.markup_escape_text
    SUB_NOTE = ("“Frees” = what deleting only this item gets back. Data shared with a "
                "snapshot is freed only when all of them are deleted. Estimate.")

    def ui(fn, *a):
        """idle_add callback: run fn once on the GUI thread; never reschedule, never raise."""
        try:
            fn(*a)
        except Exception:
            import traceback
            traceback.print_exc()
        return False

    def bg(work, then):
        """Run work() off the GUI thread, then then(result) on it (result None on error)."""
        def run():
            try:
                res = work()
            except Exception:
                res = None
            GLib.idle_add(ui, then, res)
        threading.Thread(target=run, daemon=True).start()

    def label(text, css="dim-label"):
        l = Gtk.Label(label=text, valign=Gtk.Align.CENTER)
        l.add_css_class(css)
        return l

    def row(title, sub=None, value=None, css="dim-label"):
        r = Adw.ActionRow(title=esc(title))
        if sub:
            r.set_subtitle(esc(sub))
        if value:
            r.add_suffix(label(value, css))
        return r

    def time_row(hh, mm):
        """Hour : minute spinners. Nothing to mistype, so nothing to reject."""
        r = Adw.ActionRow(title="Time of day", subtitle="24-hour clock, this computer's time")
        pad = lambda sb: (sb.set_text(f"{sb.get_value_as_int():02d}"), True)[1]
        spins = []
        for hi in (23, 59):
            sb = Gtk.SpinButton.new_with_range(0, hi, 1)
            sb.set_wrap(True)
            sb.set_numeric(True)
            sb.set_width_chars(2)
            sb.set_valign(Gtk.Align.CENTER)
            sb.connect("output", pad)
            spins.append(sb)
        spins[0].set_value(hh)
        spins[1].set_value(mm)
        r.add_suffix(spins[0])
        r.add_suffix(label(":", "heading"))
        r.add_suffix(spins[1])
        return r, spins[0], spins[1]

    def sub_text(s, subs=None):
        kind = ("Snapshot of " + (s["snapshot_of"] or "a deleted subvolume")
                if s["is_snap"] else "Subvolume")
        if s.get("failed"):
            return f"{kind} · could not measure"
        if "exclusive" not in s:
            return f"{kind} · measuring…"
        text = f"{kind} · {size(s['total'])} visible · {size(s['shared'])} shared"
        fam = snapshot_family(list(subs.values()), s) if subs else []
        both = family_frees(fam)
        if both is not None:
            names = [x["path"].rsplit("/", 1)[-1] for x in fam if x["path"] != s["path"]]
            more = f" +{len(names) - 2} more" if len(names) > 2 else ""
            text += f"\nTogether with {', '.join(names[:2])}{more}: {size(both)}"
        return text

    class Hold(list):
        """Holds the helper Popen; closed=True means cancel it as soon as it exists."""
        closed = False

    def stop_hold(h):
        """Closing the helper's stdin makes it kill its btrfs/rsync children and exit."""
        if h is None:
            return
        h.closed = True
        if h:
            try:
                h[0].stdin.close()
            except (OSError, ValueError):
                pass

    def usage_bar(value, mx):
        mx = max(mx, 1)
        b = Gtk.LevelBar(min_value=0, max_value=mx, value=min(max(value, 0), mx),
                         width_request=140, valign=Gtk.Align.CENTER)
        for n in ("low", "high", "full"):  # plain bar: no red/yellow "level" colours
            try:
                b.remove_offset_value(n)
            except Exception:
                pass
        return b

    class Session:
        """One long-lived root helper (`--serve`): one password prompt, many requests."""

        def __init__(self):
            self.p, self.n, self.reqs, self.lock = None, 0, {}, threading.RLock()

        def _start(self):
            p = subprocess.Popen(root_cmd(["--serve"]), stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 errors="replace")
            errs = []
            et = threading.Thread(target=lambda: errs.append(p.stderr.read()), daemon=True)
            et.start()
            threading.Thread(target=self._read, args=(p, et, errs), daemon=True).start()
            return p

        def _read(self, p, et, errs):
            for line in p.stdout:
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                with self.lock:
                    r = self.reqs.get(m.get("id"))
                    if r and "done" in m:
                        self.reqs.pop(m["id"], None)
                if not r:
                    continue
                if "o" in m:
                    if m["o"].lstrip().startswith("{"):  # helpers speak JSON lines
                        GLib.idle_add(ui, r["line"], m["o"])
                elif "done" in m:
                    GLib.idle_add(ui, r["done"], m["done"], m.get("err") or "")
            rc = p.wait()
            et.join()
            with self.lock:
                if self.p is p:
                    self.p = None
                dead = [r for r in self.reqs.values() if r.get("p") is p]
                self.reqs = {i: r for i, r in self.reqs.items() if r.get("p") is not p}
            msg = ({126: "Password prompt cancelled.", 127: "Not authorised (wrong password?)."}
                   .get(rc) or (errs[0].strip()[-300:] if errs else "") or "The root helper stopped.")
            for r in dead:
                GLib.idle_add(ui, r["done"], rc or 1, msg)

        def send(self, m):
            with self.lock:
                p = self.p
                if p is None:
                    raise OSError("no session")
                p.stdin.write(json.dumps(m) + "\n")
                p.stdin.flush()

        def request(self, args, r):
            with self.lock:
                for _ in range(2):  # the session may have just timed out: start a new one
                    rid = None
                    try:
                        if self.p is None or self.p.poll() is not None:
                            self.p = self._start()
                        self.n += 1
                        rid = self.n
                        r["p"] = self.p
                        self.reqs[rid] = r
                        self.send({"id": rid, "args": args})
                        return rid
                    except OSError:
                        self.reqs.pop(rid, None)
                        self.p = None
            GLib.idle_add(ui, r["done"], 1, "Could not start the root helper.")
            return None

    class Chan:
        """Looks like a Popen to the callers: .stdin.write/flush/close reach the helper."""
        def __init__(self, rid):
            self.stdin, self.rid = self, rid

        def write(self, t):
            session.send({"id": self.rid, "stdin": t})

        def flush(self):
            pass

        def close(self):
            session.send({"id": self.rid, "close": True})

    session = Session()

    def run_root(args, on_line, on_done, hold=None):
        """Run a helper command in the root session; stream stdout lines to the GUI thread."""
        def done(rc, err):
            if rc == 126:
                err = "Password prompt cancelled."
            elif rc == 127:
                err = "Not authorised (wrong password?)."
            on_done(rc, err)
        rid = session.request(args, {"line": on_line, "done": done})
        if hold is not None and rid is not None:
            hold.append(Chan(rid))
            if getattr(hold, "closed", False):
                try:
                    hold[0].close()
                except OSError:
                    pass

    class Win(Adw.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, default_width=900,
                             title="Btrfs Space" + (" (restricted)" if os.environ.get(
                                 "BTRFS_SPACE_ONLY") else ""),
                             default_height=760)
            self.gen, self.wp, self.used, self.watch_uuid = 0, None, 0, None
            self.set_size_request(360, 400)  # required by the narrow-window breakpoint
            self.busy = None
            self.view_dirs = []
            self.browsed = {}  # snapshot path -> its mount helper
            self.info_updaters = {}  # open snapshot pages: redraw their size rows
            view = Adw.ToolbarView()
            header = Adw.HeaderBar()
            self.drop = Gtk.DropDown()
            header.pack_start(self.drop)
            self.vs = Adw.ViewStack()
            self.switcher = Adw.ViewSwitcher(policy=Adw.ViewSwitcherPolicy.NARROW, stack=self.vs)
            header.set_title_widget(self.switcher)
            self.btn_scan = btn = Gtk.Button(icon_name="view-refresh-symbolic",
                                             tooltip_text="Scan (F5)")
            btn.connect("clicked", lambda *_: self.refresh())
            header.pack_start(btn)
            menu = Gio.Menu()
            menu.append("Show in applications menu", "win.menu-entry")
            menu.append("About Btrfs Space", "win.about")
            header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu,
                                           tooltip_text="Menu"))
            act = Gio.SimpleAction.new_stateful(
                "menu-entry", None, GLib.Variant.new_boolean(desktop_entry_installed()))
            act.connect("change-state", self.on_menu_entry)
            self.add_action(act)
            about = Gio.SimpleAction.new("about", None)
            about.connect("activate", lambda *_: self.show_about())
            self.add_action(about)
            view.add_top_bar(header)
            if hasattr(Adw, "Breakpoint"):  # narrow window: tabs move to a bottom bar
                vbar = Adw.ViewSwitcherBar(stack=self.vs)
                view.add_bottom_bar(vbar)
                bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 960sp"))
                bp.add_setter(vbar, "reveal", True)
                bp.add_setter(self.switcher, "visible", False)
                self.add_breakpoint(bp)
            self.stack = Gtk.Stack()
            load = Adw.StatusPage(title="Reading filesystem…", description=
                                  "A password prompt may be open behind this window. "
                                  "Measuring sizes can take a minute on a big disk.")
            spin = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=True)
            cancel = Gtk.Button(label="Cancel", halign=Gtk.Align.CENTER)
            cancel.add_css_class("pill")
            cancel.connect("clicked", lambda *_: self.cancel_scan())
            lbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24,
                           halign=Gtk.Align.CENTER)
            lbox.append(spin)
            lbox.append(cancel)
            load.set_child(lbox)
            self.scroll = Gtk.ScrolledWindow()
            self.error = Adw.StatusPage(icon_name="dialog-warning-symbolic")
            self.retry = Gtk.Button(label="Try again", halign=Gtk.Align.CENTER)
            self.retry.add_css_class("pill")
            self.retry.connect("clicked", lambda *_: self.refresh())
            self.error.set_child(self.retry)
            for name, w in (("idle", self.placeholder()), ("load", load), ("ok", self.scroll),
                            ("err", self.error)):
                self.stack.add_named(w, name)
            self.vs.add_titled_with_icon(self.stack, "space", "Space", "drive-harddisk-symbolic")
            self.snap_scroll = Gtk.ScrolledWindow()
            self.snap_scroll.set_child(self.placeholder())
            self.nav = Adw.NavigationView()
            self.nav.add(Adw.NavigationPage(child=self.snap_scroll, title="Snapshots"))
            self.vs.add_titled_with_icon(self.nav, "snaps", "Snapshots",
                                         "document-open-recent-symbolic")
            self.vs.add_titled_with_icon(self.build_health(), "health", "Health",
                                         "security-high-symbolic")
            self.maint_scroll = Gtk.ScrolledWindow(child=self.placeholder())
            self.vs.add_titled_with_icon(self.maint_scroll, "maint", "Maintenance",
                                         "emblem-system-symbolic")
            self.vs.connect("notify::visible-child-name", self.tab_changed)
            self.connect("close-request", self.on_close)
            self.toasts = Adw.ToastOverlay(child=self.vs)
            view.set_content(self.toasts)
            self.set_content(view)
            sc = Gtk.ShortcutController()
            sc.add_shortcut(Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string("F5|<Control>r"),
                Gtk.CallbackAction.new(lambda *_: self.refresh() or True)))
            self.add_controller(sc)
            try:
                self.fs = list_filesystems()
            except Exception as e:
                return self.fail(f"Could not list btrfs filesystems: {e}")
            if not self.fs:
                return self.fail("No mounted btrfs filesystems found.")
            self.uuids = list(self.fs)
            self.drop.set_model(Gtk.StringList.new(
                [f"{self.fs[u]}  ({u[:8]})" for u in self.uuids]))
            self.cur = self.uuids[0]
            self.drop.connect("notify::selected", self.reset_view)
            self.show_idle()
            self.update_bm()

        def show_about(self):
            Adw.AboutDialog(
                application_icon="drive-harddisk", application_name="Btrfs Space", version=VERSION,
                developer_name=DEVELOPER, developers=[DEVELOPER], website=REPO_URL,
                issue_url=REPO_URL + "/issues", license_type=Gtk.License.GPL_3_0).present(self)

        def on_menu_entry(self, act, val):
            want = val.get_boolean()
            try:
                add_desktop_entry() if want else remove_desktop_entry()
            except OSError as e:
                self.notify(Adw.Toast(title=esc(f"Could not change the menu entry: {e}")))
                return
            act.set_state(val)
            self.notify(Adw.Toast(title="Added to the applications menu" if want
                                  else "Removed from the applications menu"))

        def notify(self, toast):
            """Show a toast; failures stay longer so they can actually be read."""
            if re.search(r"fail|could not|not authori|error|stopped", toast.get_title() or "", re.I):
                toast.set_timeout(10)
            self.toasts.add_toast(toast)

        def on_close(self, *_):
            if getattr(self, "bk_hold", None) is not None and not getattr(self, "_quit_ok", False):
                self.ask("Quit and stop the backup?",
                         "A backup is still running. Closing the app stops it.",
                         "Quit", self.force_quit)
                return True
            self.stop_watch()
            for b in self.browsed.values():
                stop_hold(b["hold"])
            for d in self.view_dirs:  # temporary copies made by "Open snapshot version"
                shutil.rmtree(d, ignore_errors=True)
            return False

        def force_quit(self):
            self._quit_ok = True
            self.close()

        def cancel_scan(self):
            if getattr(self, "got", False):  # partial results: start clean
                self.reset_view()
                return
            self.gen += 1
            stop_hold(getattr(self, "scan_hold", None))
            self.busy = None
            self.btn_scan.set_sensitive(True)
            if getattr(self, "page", None):
                self.stack.set_visible_child_name("ok")
            else:
                self.show_idle()

        def set_btns(self, btns, on):
            for b in btns:
                b.set_sensitive(on)

        def fullness_row(self, used, tot):
            pct = round(100 * used / tot) if tot else 0
            r = Adw.ActionRow(title="Disk usage", subtitle=esc(f"{size(used)} of {size(tot)} used"))
            r.add_suffix(label(f"{pct} %", "error" if pct >= 90 else "warning" if pct >= 75
                               else "success"))
            r.add_suffix(usage_bar(used, tot))
            return r

        def quick_page(self):
            """Shown before any scan: what the kernel reports for free, no password."""
            page = Adw.PreferencesPage()
            g = Adw.PreferencesGroup(title="At a glance",
                                     description="Quick look, no password needed.")
            try:
                v = os.statvfs(self.fs[self.cur])
                tot, free = v.f_blocks * v.f_frsize, v.f_bavail * v.f_frsize
                g.add(self.fullness_row(tot - v.f_bfree * v.f_frsize, tot))
                g.add(row("Available", "Estimated by the filesystem", size(free), "success"))
            except OSError:
                g.add(row("Could not read usage"))
            page.add(g)
            g = Adw.PreferencesGroup(description="The detailed scan lists every subvolume and "
                "snapshot and what deleting each would free. It asks for your password once; "
                "later actions reuse it for about 10 minutes.")
            b = Gtk.Button(label="Scan subvolumes and snapshots", halign=Gtk.Align.CENTER)
            b.add_css_class("suggested-action")
            b.add_css_class("pill")
            b.connect("clicked", lambda *_: self.refresh())
            g.add(b)
            page.add(g)
            return page

        def show_idle(self):
            old = self.stack.get_child_by_name("idle")
            if old:
                self.stack.remove(old)
            self.stack.add_named(Gtk.ScrolledWindow(child=self.quick_page()), "idle")
            self.stack.set_visible_child_name("idle")

        def placeholder(self):
            b = Gtk.Button(label="Scan filesystem", halign=Gtk.Align.CENTER)
            b.add_css_class("suggested-action")
            b.add_css_class("pill")
            b.connect("clicked", lambda *_: self.refresh())
            return Adw.StatusPage(
                icon_name="drive-harddisk-symbolic", title="Not scanned yet", child=b,
                description="Nothing is read until you press Scan. It asks for your password, "
                            "then measures each subvolume (a big disk can take a minute or two).")

        def reset_view(self, *_):
            """Another filesystem was chosen: drop old results, run nothing."""
            self.gen += 1
            stop_hold(getattr(self, "scan_hold", None))
            self.busy, self.got = None, False
            self.btn_scan.set_sensitive(True)
            self.cur = self.uuids[self.drop.get_selected()]
            self.stop_watch()
            for r in self.dev_rows.values():  # counters belong to the previous filesystem
                self.dev_group.remove(r)
            self.dev_rows.clear()
            self.dev_group.set_visible(False)
            self.set_connected(False)
            for b in (self.btn_start, self.btn_cancel):
                b.set_visible(False)
            self.sc_row.set_title("Not monitoring")
            self.sc_row.set_subtitle("Press Start monitoring to read scrub status. It may ask for your password.")
            self.page = self.maint_page = None
            self.snap_scroll.set_child(self.placeholder())
            self.maint_scroll.set_child(self.placeholder())
            while self.nav.pop():
                pass
            self.show_idle()

        def set_connected(self, on):
            for b in (getattr(self, "btn_connect", None), getattr(self, "un_conn", None)):
                if b:
                    b.set_visible(not on)

        def fail(self, msg, title="Something went wrong"):
            self.error.set_title(title)
            self.error.set_description(msg)
            self.retry.set_visible(bool(getattr(self, "uuids", None)))
            self.stack.set_visible_child_name("err")

        def refresh(self):
            if not getattr(self, "uuids", None):
                return
            uuid = self.uuids[self.drop.get_selected()]
            if self.busy == uuid:  # a scan (or its password prompt) is already running
                return
            stop_hold(getattr(self, "scan_hold", None))
            self.scan_hold = Hold()
            self.busy = uuid
            self.gen += 1
            gen = self.gen
            if getattr(self, "page", None):  # keep showing the old results while rescanning
                self.notify(Adw.Toast(title="Scanning…", timeout=2))
            else:
                self.stack.set_visible_child_name("load")
            self.btn_scan.set_sensitive(False)

            self.cur, self.got = uuid, False
            if self.wp and self.watch_uuid != uuid:
                self.stop_watch()

            def done(rc, err):
                if gen != self.gen:
                    return
                self.busy = None
                self.btn_scan.set_sensitive(True)
                if rc and not self.got:
                    pk = {126: ("Password prompt cancelled",
                                "Nothing was read. Press Try again when you're ready."),
                          127: ("Password not accepted",
                                "Wrong password, or this account can't administer the system.")}
                    if rc in pk:
                        self.fail(pk[rc][1], pk[rc][0])
                    else:
                        self.fail((err.strip() or "Scan failed.")[-400:])
                else:
                    if rc:
                        self.notify(Adw.Toast(title="Scan stopped early: some sizes are "
                                                    "missing. Press Scan to try again."))
                    self.on_event(gen, {"type": "done"})
            run_root(["--scan", uuid], lambda l: self.on_event(gen, json.loads(l)), done,
                     hold=self.scan_hold)

        # -- event handling ---------------------------------------------------
        def on_event(self, gen, ev):
            if gen != self.gen:
                return
            t = ev["type"]
            if t == "overview":
                self.got, self.used = True, ev["used"]
                self.build(ev)
            elif t == "quota":
                self.offer_quota(ev["on"])
            elif t == "size":
                if ev["id"] not in self.subs or ev["id"] not in self.rows:
                    return
                s = self.subs[ev["id"]]
                if ev.get("cached"):  # last scan's number, shown until the real one arrives
                    s.update(total=ev["total"], exclusive=ev["exclusive"], shared=ev["shared"],
                             stale=True)
                    stale = f"frees {size(s['exclusive'])} · last scan"
                    r, lbl = self.rows[ev["id"]]
                    lbl.set_label(stale)
                    sr = getattr(self, "snap_rows", {}).get(ev["id"])
                    if sr:
                        sr[0].set_subtitle(esc(f"of {sr[1]} · {stale}"))
                    mr = getattr(self, "mng_rows", {}).get(ev["id"])
                    if mr:
                        mr.set_subtitle(esc(stale))
                    for fn in list(self.info_updaters.values()):
                        fn()
                    return
                if ev.get("failed"):  # keep "exclusive" unset so nothing treats it as 0 B
                    s["failed"] = True
                else:
                    s.update(total=ev["total"], exclusive=ev["exclusive"], shared=ev["shared"])
                    s.pop("stale", None)
                self.n_done += 1
                self.sub_group.set_description(
                    f"Measured {self.n_done} of {len(self.subs)}. " + SUB_NOTE)
                r, lbl = self.rows[ev["id"]]
                r.set_subtitle(esc(sub_text(s, self.subs)))
                frees = "size unknown" if s.get("failed") else f"frees {size(s['exclusive'])}"
                lbl.set_label(frees)
                lbl.remove_css_class("dim-label")
                lbl.add_css_class("heading")
                sr = getattr(self, "snap_rows", {}).get(ev["id"])
                if sr:
                    sr[0].set_subtitle(esc(f"of {sr[1]} · {frees}"))
                mr = getattr(self, "mng_rows", {}).get(ev["id"])
                if mr:
                    mr.set_subtitle(esc(frees))
                for fn in list(self.info_updaters.values()):
                    fn()
            elif t == "done" and getattr(self, "page", None):
                for fn in list(self.info_updaters.values()):
                    fn()
                self.page.remove(self.sub_group)  # rebuild sorted, with bars
                self.sub_group = self.make_sub_group(final=True)
                self.page.add(self.sub_group)
                if getattr(self, "snap_page", None):  # re-sort by what each one frees
                    self.snap_page.remove(self.snap_group)
                    self.snap_group = self.make_snap_group(final=True)
                    self.snap_page.add(self.snap_group)
                self.show_wins()

        def offer_quota(self, on):
            """Sizes are slow without quotas (every file is walked): offer to turn them on."""
            g = getattr(self, "ov_group", None)
            old = getattr(self, "quota_row", None)
            if old is not None:
                try:
                    old.get_parent().remove(old)
                except (AttributeError, TypeError):
                    pass
                self.quota_row = None
            if on or g is None:
                return
            r = self.quota_row = Adw.ActionRow(
                title="Make size measuring fast",
                subtitle="Measuring walks every file of every snapshot, which can take very long. "
                         "Turning on Btrfs quotas lets it read the sizes directly. Costs a "
                         "one-time rescan and a little extra work when snapshots are deleted.")
            r.add_prefix(Gtk.Image(icon_name="speedometer-symbolic"))
            b = Gtk.Button(label="Turn on", valign=Gtk.Align.CENTER)
            b.add_css_class("suggested-action")
            b.connect("clicked", lambda *_: self.ask(
                "Turn on Btrfs quotas?",
                "This enables qgroup accounting on this filesystem and waits for the first "
                "rescan, which can take a few minutes. Your data is not touched. To undo it "
                "later run: sudo btrfs quota disable <mountpoint>", "Turn on", self.enable_quota))
            r.add_suffix(b)
            g.add(r)

        def enable_quota(self):
            self.notify(Adw.Toast(title="Turning on quotas… this can take a few minutes",
                                  timeout=5))

            def done(rc, err):
                if rc:
                    self.notify(Adw.Toast(title=esc("Could not turn on quotas: "
                                                    + err.strip()[-200:])))
                    return
                self.notify(Adw.Toast(title="Quotas are on. Scanning again…"))
                self.refresh()
            run_root(["--quota-enable", self.cur], lambda l: None, done)

        def build(self, d):
            page = self.page = Adw.PreferencesPage()
            g = Adw.PreferencesGroup(title="Overview",
                description="Btrfs hands out space in big chunks first, then fills them.")
            tot = d["size"]
            g.add(self.fullness_row(d["used"], tot))

            def brow(title, sub, val, css="dim-label"):
                r = row(title, sub, size(val), css)
                r.add_suffix(usage_bar(val, tot))
                return r
            g.add(brow("Free (estimated)", "What you can still write, roughly", d["free"], "success"))
            self.unalloc = d.get("unalloc")
            if self.unalloc is not None:
                g.add(brow("Unallocated", "Not yet handed out as chunks. Btrfs needs some "
                           "to grow; aim for 2 GiB or more.", self.unalloc,
                           "error" if self.unalloc < 2 * 1024 ** 3 else "success"))
            waste = self.waste = sum(c["size"] - c["used"] for c in d["chunks"])
            g.add(brow("Allocated but empty", "Reserved chunks with room left. Looks used to "
                       "df; a balance can give it back.", waste))
            tips = []
            if self.unalloc is not None and self.unalloc < 2 * 1024 ** 3:
                tips.append("Less than 2 GiB is unallocated, so writes can fail even though "
                            "space looks free. A balance (Maintenance) fixes this.")
            if tot and d["used"] / tot >= 0.9:
                tips.append("The disk is over 90% full. Deleting old snapshots (Snapshots tab) "
                            "is the quickest way to free space.")
            if waste > max(2 * 1024 ** 3, d["used"] // 10):
                tips.append("A lot of space is reserved but empty. A light balance "
                            "(Maintenance) can return it.")
            for t in tips:
                r = row("Suggestion", t)
                r.add_prefix(Gtk.Image(icon_name="dialog-information-symbolic"))
                g.add(r)
            page.add(g)
            self.ov_group, self.n_done = g, 0

            g = Adw.PreferencesGroup(title="Chunks")
            for c in d["chunks"]:
                g.add(row(f"{c['kind']} ({c['profile']})",
                          f"{size(c['used'])} used of {size(c['size'])} allocated"))
            page.add(g)

            old = getattr(self, "subs", {})  # a rescan: show the last sizes until new ones arrive
            for s in d["subvols"]:
                o = old.get(s["id"])
                if o and o["path"] == s["path"] and "exclusive" in o:
                    s.update(total=o["total"], exclusive=o["exclusive"], shared=o["shared"])
            self.subs = {s["id"]: s for s in d["subvols"]}
            self.sub_group = self.make_sub_group(final=False)
            page.add(self.sub_group)
            self.scroll.set_child(page)
            self.snap_page = Adw.PreferencesPage()
            self.snap_group = self.make_snap_group(final=False)  # added last, by build_maint
            self.snap_scroll.set_child(self.snap_page)
            self.build_maint()
            self.stack.set_visible_child_name("ok")

        def make_snap_group(self, final):
            """Every snapshot, including ones whose source subvolume is gone."""
            self.snap_rows = {}
            g = Adw.PreferencesGroup(title="Snapshots",
                description="Biggest first once measured. Open one to see what changed since "
                            "it was taken, use the folder button to browse it directly, "
                            "or the bin button to delete it.")
            snaps = [x for x in self.subs.values() if x["is_snap"]]
            snaps.sort(key=(lambda x: -x.get("exclusive", 0)) if final else (lambda x: x["path"]))
            for x in snaps:
                src = x["snapshot_of"] or "a deleted subvolume"
                fr = (" · size unknown" if x.get("failed") else
                      f" · frees {size(x['exclusive'])}" if "exclusive" in x else "")
                r = Adw.ActionRow(title=esc(x["path"]), subtitle=esc(f"of {src}{fr}"),
                                  activatable=True)
                self.snap_rows[x["id"]] = (r, src)
                ob = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Open snapshot in Files (no comparison)")
                ob.add_css_class("flat")
                ob.connect("clicked", lambda *_, x=x: self.browse_snapshot(x["path"]))
                r.add_suffix(ob)
                b = Gtk.Button(icon_name="user-trash-symbolic", valign=Gtk.Align.CENTER,
                               tooltip_text="Delete snapshot")
                b.add_css_class("flat")
                b.connect("clicked", lambda *_, x=x: self.ask_delete(x))
                r.add_suffix(b)
                r.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                r.connect("activated", lambda _r, x=x: self.open_diff(x["path"], x["snapshot_of"]))
                g.add(r)
            if not snaps:
                g.add(row("No snapshots found"))
            return g

        def show_wins(self):
            """After measuring: point at the quickest way to free space."""
            snaps = [x for x in self.subs.values() if x["is_snap"] and x.get("exclusive")]
            tot = sum(x["exclusive"] for x in snaps)
            if not snaps or tot < 256 * 1024 ** 2 or not getattr(self, "ov_group", None):
                return
            top = max(snaps, key=lambda x: x["exclusive"])
            r = Adw.ActionRow(title="Snapshots are the quickest way to free space",
                              activatable=True, subtitle=esc(
                f"Largest: {top['path']} frees {size(top['exclusive'])}. Deleting every "
                f"snapshot frees at least {size(tot)}."))
            r.add_prefix(Gtk.Image(icon_name="user-trash-symbolic"))
            r.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            r.connect("activated", lambda *_: self.vs.set_visible_child_name("snaps"))
            self.ov_group.add(r)

        def make_sub_group(self, final):
            g = Adw.PreferencesGroup(title="Subvolumes and snapshots", description=SUB_NOTE)
            subs = list(self.subs.values())
            peak = 1
            if final:
                subs.sort(key=lambda s: s.get("exclusive", 0), reverse=True)
                peak = max([s.get("exclusive", 0) for s in subs] + [1])
            self.rows = {}
            for s in subs:
                r = Adw.ActionRow(title=esc(s["path"]), subtitle=esc(sub_text(s, self.subs)))
                done = "exclusive" in s or s.get("failed")
                lbl = label("size unknown" if s.get("failed") else
                            f"frees {size(s['exclusive'])}" if done else "measuring…",
                            "heading" if done else "dim-label")
                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4,
                              valign=Gtk.Align.CENTER)
                box.append(lbl)
                if final:
                    box.append(Gtk.LevelBar(min_value=0, max_value=peak,
                                            value=s.get("exclusive", 0), width_request=110))
                r.add_suffix(box)
                g.add(r)
                self.rows[s["id"]] = (r, lbl)
            if not subs:
                g.add(row("No subvolumes found"))
            return g

        # -- maintenance: snapshot create / delete -----------------------------
        def build_maint(self):
            import datetime
            page = self.maint_page = Adw.PreferencesPage()
            sp = self.snap_page  # Snapshots tab: create, schedule, then the list
            paths = sorted(x["path"] for x in self.subs.values())
            g = Adw.PreferencesGroup(title="Create snapshot",
                description="Instant, and uses no extra space until files change.")
            src = Adw.ComboRow(title="Source subvolume", model=Gtk.StringList.new(paths))
            ro = Adw.SwitchRow(title="Read-only", active=True,
                subtitle="Recommended. It cannot be changed by accident, and it can be used "
                         "for backups later.")
            dest = Adw.EntryRow(title="Folder and name")
            where = Adw.ExpanderRow(title="Name and location")  # subtitle shows the path
            btn = Gtk.Button(label="Create", valign=Gtk.Align.CENTER)
            btn.add_css_class("suggested-action")
            where.add_suffix(btn)  # one click creates it with the suggested name
            where.add_row(row("Where it is saved",
                              "Relative to the top of the disk, not inside your usual folders. "
                              "Missing folders are created. Example: snapshots/home-before-upgrade"))
            where.add_row(dest)
            dest.connect("changed", lambda *_: where.set_subtitle(esc(dest.get_text())))
            parent = next((p for p in paths if p.split("/")[-1] in
                           (".snapshots", "@snapshots", "snapshots")), "snapshots")

            def suggest(*_):
                if paths:
                    now = datetime.datetime.now()
                    dest.set_text(f"{parent}/{paths[src.get_selected()].replace('/', '-')}"
                                  f"-{now:%Y-%m-%d_%H-%M}")
            src.connect("notify::selected", suggest)
            suggest()

            def create(*_):
                d = dest.get_text().strip().strip("/")
                if not paths or not btn.get_sensitive():
                    return
                if not d:
                    where.set_expanded(True)
                    self.notify(Adw.Toast(title="Enter a name for the snapshot."))
                    return
                if d in paths:
                    self.notify(Adw.Toast(title="A subvolume with that name already exists."))
                    return
                btn.set_sensitive(False)

                def done(rc, err):
                    btn.set_sensitive(True)
                    self.notify(Adw.Toast(title=esc(
                        f"Created {d}" if not rc
                        else "Could not create snapshot: " + err.strip()[-200:])))
                    if not rc:
                        self.refresh()
                run_root(["--snap-create", self.cur, paths[src.get_selected()], d,
                          "ro" if ro.get_active() else "rw"], lambda l: None, done)
            btn.connect("clicked", create)
            dest.connect("entry-activated", create)
            for w in (src, ro, where):
                g.add(w)
            sp.add(g)
            self.build_sched(sp)
            sp.add(self.snap_group)  # last, because it can be long
            g = Adw.PreferencesGroup(title="Reclaim space (balance)",
                description="Btrfs reserves disk in big chunks. With almost nothing "
                            "unallocated it can fail to write even when space looks free. "
                            "A light balance repacks mostly-empty chunks and gives them back. "
                            f"Up to about {size(self.waste)} is reserved but empty right now.")
            self.un_row = Adw.ActionRow(title="Unallocated space",
                                        subtitle="Aim for 2 GiB or more")
            self.un_lbl = label("–")
            self.set_unalloc(getattr(self, "unalloc", None))
            self.un_row.add_suffix(self.un_lbl)
            self.un_conn = Gtk.Button(label="Start monitoring", valign=Gtk.Align.CENTER)
            self.un_conn.add_css_class("suggested-action")
            self.un_conn.connect("clicked", self.start_watch)
            self.un_row.add_suffix(self.un_conn)
            self.bal_level = Adw.ComboRow(title="Repack chunks that are", model=Gtk.StringList.new(
                ["empty (safest, try first)", "under 10% full", "under 30% full",
                 "under 50% full (more disk work)"]))
            self.bal_level.set_selected(1)
            self.bal_row = Adw.ActionRow(title="Balance: idle", subtitle="Not running.")
            self.bal_bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=140,
                                           visible=False)
            self.bal_start = Gtk.Button(label="Start", valign=Gtk.Align.CENTER)
            self.bal_start.add_css_class("suggested-action")
            self.bal_cancel = Gtk.Button(label="Cancel", valign=Gtk.Align.CENTER, visible=False)
            self.set_connected(bool(self.wp))

            def start_bal(*_):
                if not self.wp:
                    self.notify(Adw.Toast(title="Press “Start monitoring” first (it may ask for your password)."))
                    return
                self.send(f"balance {[0, 10, 30, 50][self.bal_level.get_selected()]}")
            self.bal_start.connect("clicked", start_bal)
            self.bal_cancel.connect("clicked", lambda *_: self.send("balance-cancel"))
            for w in (self.bal_bar, self.bal_cancel, self.bal_start):
                self.bal_row.add_suffix(w)
            for w in (self.un_row, self.bal_level, self.bal_row):
                g.add(w)
            page.add(g)
            self.build_bm(page)
            self.build_backup(page)
            self.maint_scroll.set_child(page)

        # -- scheduled snapshots ---------------------------------------------
        def ask(self, heading, body, label=None, cb=None):
            new = hasattr(Adw, "AlertDialog")
            d = (Adw.AlertDialog if new else Adw.MessageDialog)(heading=heading, body=body)
            if not new:
                d.set_transient_for(self)
            d.add_response("cancel", "Cancel" if label else "Close")
            if label:
                d.add_response("ok", label)
                d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
                d.connect("response", lambda _d, r: r == "ok" and cb())
            d.set_close_response("cancel")
            d.present(self) if new else d.present()

        def sched_status(self, unit=SCHED_UNIT):
            def show(unit, *p):
                r = subprocess.run(["systemctl", "show", unit] + [x for n in p for x in ("-p", n)],
                                   capture_output=True, text=True)
                return dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
            return (show(f"{unit}.timer", "ActiveState", "NextElapseUSecRealtime"),
                    show(f"{unit}.service", "Result", "ExecMainExitTimestamp"))

        def update_sched(self):
            if not hasattr(self, "sc_next"):
                return
            want_bk = hasattr(self, "bk_next")
            bg(lambda: (self.sched_status(), self.sched_status(BK_UNIT) if want_bk else None),
               self._show_sched)

        def _show_sched(self, res):
            if res is None or not hasattr(self, "sc_next"):
                return
            (t, s), bkres = res
            nxt = t.get("NextElapseUSecRealtime", "").strip()
            if getattr(self, "sc_other", None):  # that timer is for another disk
                nxt = ""
            self.sc_next.set_subtitle(esc(nxt if t.get("ActiveState") == "active" and nxt
                                          else "Not scheduled"))
            if hasattr(self, "sc_exp") and not getattr(self, "sc_other", None):
                on = t.get("ActiveState") == "active" and nxt
                self.sc_exp.set_subtitle(esc(f"On · next run {nxt}" if on else "Off"))
            ts = s.get("ExecMainExitTimestamp", "").strip()
            self.sc_last.set_subtitle(esc(
                "Not run yet" if not ts else f"{ts} · " + (
                    "ok" if s.get("Result") == "success"
                    else f"failed or skipped. See: journalctl -u {SCHED_UNIT}")))
            if bkres and hasattr(self, "bk_next"):
                bt, bs = bkres
                bn = bt.get("NextElapseUSecRealtime", "").strip()
                self.bk_next.set_subtitle(esc(bn if bt.get("ActiveState") == "active" and bn
                                              else "Not scheduled"))
                bts = bs.get("ExecMainExitTimestamp", "").strip()
                self.bk_last.set_subtitle(esc("Not run yet" if not bts else f"{bts} · " + (
                    "ok" if bs.get("Result") == "success"
                    else f"failed. See: journalctl -u {BK_UNIT}")))

        def build_sched(self, page):
            cur = sched_saved()  # a corrupt file must not break the whole page
            self.sc_other = None
            if cur and cur["uuid"].lower() != self.cur.lower():
                # the one schedule belongs to another disk: don't show it as this disk's
                self.sc_other, cur = cur["uuid"], None
            cands = sorted(x["path"] for x in self.subs.values()
                           if "/" not in x["path"] and not x["is_snap"] and x["path"] != SCHED_DIR)
            sel = set(cur["subvols"]) if cur else {p for p in cands if p in ("home", "@home")}
            was = hasattr(self, "sc_exp") and self.sc_exp.get_expanded()
            g = Adw.PreferencesGroup()
            self.sc_exp = sx = Adw.ExpanderRow(
                title="Scheduled snapshots", subtitle="Daily · on" if cur else "Off")
            if self.sc_other:
                sx.set_subtitle(esc(f"Off · a schedule for another disk ({self.sc_other[:8]}) is "
                                    "installed; saving here replaces it"))
            sx.set_expanded(bool(was))  # a rescan must not fold it shut under the user
            g.add(sx)
            self.sc_on = Adw.SwitchRow(
                title="Automatic snapshots", active=bool(cur),
                subtitle=f"A daily read-only snapshot kept in {SCHED_DIR}/. Only snapshots "
                         "made by this schedule are ever pruned.")
            self.sc_time, self.sc_hh, self.sc_mm = time_row(
                *((cur["hour"], cur["minute"]) if cur else (3, 0)))
            self.sc_keep = Adw.SpinRow.new_with_range(1, 365, 1)
            self.sc_keep.set_title("Keep the newest")
            self.sc_keep.set_subtitle("daily snapshots per subvolume")
            self.sc_keep.set_value(cur["keep"] if cur else 3)
            self.sc_free = Adw.SpinRow.new_with_range(0, 100000, 1)
            self.sc_free.set_title("Skip when free space is under")
            self.sc_free.set_subtitle("In GiB, for the whole disk. Keeps snapshots from filling it up.")
            self.sc_free.set_value(cur["min_free_gib"] if cur else 20)
            for w in (self.sc_on, self.sc_time, self.sc_keep, self.sc_free):
                sx.add_row(w)
            try:
                with open(BK_JSON) as f:
                    bkj = json.load(f)
                bk_sel = set(bkj["subvols"]) if bkj.get("uuid") == self.cur else set()
            except (OSError, ValueError, KeyError, AttributeError):
                bk_sel = set()
            self.sc_subs = {}
            for p in cands:
                r = Adw.SwitchRow(title=esc(p), subtitle="Include in the schedule",
                                  active=p in sel)
                if p in bk_sel and p not in sel:
                    r.set_subtitle("Already handled by Backups (btrbk)")
                    r.set_sensitive(False)
                self.sc_subs[p] = r
                sx.add_row(r)
            self.sc_next = Adw.ActionRow(title="Next run")
            self.sc_last = Adw.ActionRow(title="Last run")
            act = Adw.ActionRow(title="Apply or test",
                                subtitle="Preview and Run now use the installed schedule")
            self.sc_btns = []
            for text, fn, css in (("Preview", self.sched_preview, None),
                                  ("Run now", self.sched_runnow, None),
                                  ("Apply", self.sched_apply, "suggested-action")):
                b = Gtk.Button(label=text, valign=Gtk.Align.CENTER)
                if css:
                    b.add_css_class(css)
                else:
                    b.set_sensitive(bool(cur))
                    self.sc_btns.append(b)
                b.connect("clicked", fn)
                act.add_suffix(b)
            mine = sorted((x for x in self.subs.values()
                           if x["path"].startswith(SCHED_DIR + "/")), key=lambda x: x["path"])
            exp = Adw.ExpanderRow(title="Managed snapshots", subtitle=f"{len(mine)} found")
            self.mng_rows = {}
            for x in mine:
                fr = ("size unknown" if x.get("failed") else
                      f"frees {size(x['exclusive'])}" if "exclusive" in x else "measuring…")
                mrow = Adw.ActionRow(title=esc(x["path"]), subtitle=esc(fr))
                self.mng_rows[x["id"]] = mrow
                exp.add_row(mrow)
            for w in (self.sc_next, self.sc_last, act, exp):
                sx.add_row(w)
            page.add(g)
            self.update_sched()

        # -- btrfsmaintenance --------------------------------------------------
        def bm_conf(self):
            if not os.path.exists(BM_CONF):
                return None
            return bm_eval() or {}  # {} = the file exists but sh cannot read it

        def bm_timer(self, job):
            r = subprocess.run(["systemctl", "show", f"btrfs-{job}.timer", "-p", "ActiveState",
                                "-p", "NextElapseUSecRealtime", "-p", "LastTriggerUSec"],
                               capture_output=True, text=True)
            d = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
            val = lambda k: (d.get(k, "").strip() if d.get(k, "").strip() not in ("", "n/a", "0")
                             else None)
            return d.get("ActiveState") == "active", val("NextElapseUSecRealtime"), val("LastTriggerUSec")

        def build_bm(self, page):
            g = Adw.PreferencesGroup(title="Periodic maintenance (btrfsmaintenance)",
                description="Scrub, balance and trim timers, configured through the "
                            "btrfsmaintenance package. Apply rewrites only the changed lines in "
                            f"{BM_CONF} and lets its own tool regenerate the timers.")
            self.bm_cur = self.bm_conf()
            if self.bm_cur is None:
                g.add(row("btrfsmaintenance is not installed",
                          f"Install it with: {pkg_hint('btrfsmaintenance')}"))
                page.add(g)
                self.bm_w = {}
                return
            self.bm_w = {}
            if not self.bm_cur:
                g.add(row("Cannot read the config", f"{BM_CONF} has a shell syntax error"))
                page.add(g)
                return
            for job in BM_JOBS:
                cur = self.bm_cur.get(f"BTRFS_{job.upper()}_PERIOD", "")
                opts = list(BM_JOBS[job]) + ([cur] if cur and cur not in BM_JOBS[job] else [])
                combo = Adw.ComboRow(title=f"{job.capitalize()} period", model=Gtk.StringList.new(
                    [o if o in BM_JOBS[job] else f"{o} (custom)" for o in opts]))
                if cur in opts:
                    combo.set_selected(opts.index(cur))
                ent = Adw.EntryRow(title=f"{job.capitalize()} mount points ('auto' or /a:/b)")
                ent.set_text(self.bm_cur.get(f"BTRFS_{job.upper()}_MOUNTPOINTS") or "/")
                st = Adw.ActionRow(title=f"{job.capitalize()} timer")
                for w in (combo, ent, st):
                    g.add(w)
                self.bm_w[job] = (combo, opts, ent, st)
            act = Adw.ActionRow(title="Apply", subtitle="Shows exactly what will change first.")
            b = Gtk.Button(label="Apply", valign=Gtk.Align.CENTER)
            b.add_css_class("suggested-action")
            b.connect("clicked", self.bm_ask)
            act.add_suffix(b)
            g.add(act)
            page.add(g)
            self.update_bm()

        def update_bm(self):
            def work():
                cur = self.bm_conf()
                return cur, ({j: self.bm_timer(j) for j in BM_JOBS} if cur else {})
            bg(work, self._show_bm)

        def _show_bm(self, res):
            if res is None:
                return
            cur, timers = res
            hs = getattr(self, "hs_row", None)
            if not cur:
                if hs:
                    hs.set_subtitle("Cannot read " + BM_CONF if cur == {} else
                                    "btrfsmaintenance is not installed "
                                    f"({pkg_hint('btrfsmaintenance')}). Monthly is sensible.")
                return
            self.bm_cur = cur
            for job in BM_JOBS:
                per = cur.get(f"BTRFS_{job.upper()}_PERIOD") or "?"
                on, nxt, last = timers.get(job) or (False, None, None)
                if per == "none":
                    txt = "Off"
                elif not on:
                    txt = f"{per} · timer not active (Apply to regenerate it)"
                else:
                    txt = f"{per} · next {nxt or '?'} · last {last or 'never'}"
                w = (getattr(self, "bm_w", None) or {}).get(job)
                if w:
                    w[3].set_subtitle(esc(txt))
                if job == "scrub" and hs:
                    hs.set_subtitle(esc(txt + " · change it in Maintenance"))

        def bm_ask(self, *_):
            ch, lines = {}, []
            for job, (combo, opts, ent, _st) in self.bm_w.items():
                kP, kM = f"BTRFS_{job.upper()}_PERIOD", f"BTRFS_{job.upper()}_MOUNTPOINTS"
                per, mnt = opts[combo.get_selected()], ent.get_text().strip()
                if per != self.bm_cur.get(kP):
                    ch.setdefault(job, {})["period"] = per
                    lines.append(f"{kP}: {self.bm_cur.get(kP)} → {per}")
                if mnt != self.bm_cur.get(kM):
                    ch.setdefault(job, {})["mounts"] = mnt
                    lines.append(f"{kM}: {self.bm_cur.get(kM)} → {mnt}")
            if not ch:
                self.notify(Adw.Toast(title="Nothing to change."))
                return
            warn = ""
            if ch.get("trim", {}).get("period") not in (None, "none") and subprocess.run(
                    ["systemctl", "is-enabled", "fstrim.timer"], capture_output=True).returncode == 0:
                warn = ("\n\nfstrim.timer is also enabled, so trim would run twice. "
                        "Usually keep one of them.")
            self.ask("Apply maintenance settings?",
                     "\n".join(lines) + f"\n\nAs root this edits {BM_CONF} (a .bak copy is kept "
                     f"the first time) and runs {BM_REFRESH}, which rewrites the timers." + warn,
                     "Apply", lambda: self.bm_do(ch))

        def bm_do(self, ch):
            out = []

            def done(rc, err):
                warn = "; ".join(out[0].get("warn", [])) if out else ""
                self.notify(Adw.Toast(title=esc(
                    ("Applied." + (" Check: " + warn if warn else "")) if not rc
                    else "Failed: " + err.strip()[-200:])))
                self.update_bm()
            run_root(["--bm-apply", json.dumps(ch)], lambda l: out.append(json.loads(l)), done)

        def sched_root(self, args, ok_msg, ok=None):
            def done(rc, err):
                self.notify(Adw.Toast(title=esc(
                    ok_msg if not rc else "Failed: " + err.strip()[-200:])))
                if not rc and ok:
                    ok()
                self.update_sched()
            run_root(args, lambda l: None, done)

        def sched_apply(self, *_):
            conf = {"subvols": [p for p, r in self.sc_subs.items() if r.get_active()],
                    "keep": int(self.sc_keep.get_value()),
                    "min_free_gib": int(self.sc_free.get_value()),
                    "hour": self.sc_hh.get_value_as_int(),
                    "minute": self.sc_mm.get_value_as_int()}
            other = (f"\n\nThe installed schedule is for another disk "
                     f"({self.sc_other[:8]}…); this removes that one." if self.sc_other else "")
            if not self.sc_on.get_active():
                self.ask("Turn off automatic snapshots?",
                         "Removes the timer and its settings. Existing snapshots stay." + other,
                         "Turn off", lambda: self.sched_root(
                             ["--sched-remove"], "Automatic snapshots are off.",
                             lambda: self.set_btns(self.sc_btns, False)))
                return
            if not conf["subvols"]:
                self.notify(Adw.Toast(title="Choose at least one subvolume."))
                return
            body = (f"Daily at {conf['hour']:02d}:{conf['minute']:02d} for "
                    f"{', '.join(conf['subvols'])}. Keeps the newest {conf['keep']}; deletes only "
                    f"auto-… snapshots in {SCHED_DIR}/. Skips a snapshot when free space is "
                    f"under {conf['min_free_gib']} GiB.\n\nAs root this copies btrfs-space.py to "
                    f"{INSTALLED}, writes {SCHED_CONF} and two systemd units in "
                    f"{UNIT_DIR}, then enables the timer."
                    + (f"\n\nThis replaces the schedule installed for another disk "
                       f"({self.sc_other[:8]}…). Only one schedule is kept." if self.sc_other else ""))
            self.ask("Install schedule?", body, "Install", lambda: self.sched_root(
                ["--sched-install", self.cur, json.dumps(conf)], "Schedule saved.",
                lambda: self.set_btns(self.sc_btns, True)))

        def sched_events(self, ev):
            out = []
            for e in ev:
                k = e["event"]
                if k == "skip":
                    out.append(f"Skipped {e['subvol']}: {size(e['free'])} free, "
                               f"needs {size(e['need'])}")
                elif k == "error":
                    out.append(f"Error on {e['subvol']}: {e['error']}")
                else:
                    out.append({"created": "Created", "would_create": "Would create",
                                "deleted": "Deleted", "would_delete": "Would delete"}[k]
                               + " " + e["path"])
            return "\n".join(out) or "Nothing to do."

        def sched_preview(self, *_):
            ev = []

            def done(rc, err):
                if rc and not ev:
                    self.notify(Adw.Toast(title=esc("Failed: " + err.strip()[-200:])))
                else:
                    self.ask("Preview (nothing was changed)", self.sched_events(ev))
            run_root(["--sched-preview"], lambda l: ev.append(json.loads(l)), done)

        def sched_runnow(self, *_):
            ev = []

            def done(rc, err):
                if rc and not ev:
                    self.notify(Adw.Toast(title=esc("Failed: " + err.strip()[-200:])))
                    return
                self.ask("Run finished", self.sched_events(ev))
                self.refresh()
            run_root(["--sched-run"], lambda l: ev.append(json.loads(l)), done)

        # -- btrbk backups ----------------------------------------------------
        def btrfs_disks(self):
            try:
                out = json.loads(subprocess.run(
                    ["lsblk", "-J", "-o", "NAME,UUID,FSTYPE,LABEL,SIZE"],
                    capture_output=True, text=True).stdout)
            except (OSError, ValueError):
                return []
            res = {}

            def walk(devs):
                for d in devs:
                    u = d.get("uuid")
                    if (d.get("fstype") == "btrfs" and u and u != self.cur and u not in res
                            and (u in self.fs or not os.environ.get("BTRFS_SPACE_ONLY"))):
                        res[u] = f"{d.get('label') or d['name']} · {d.get('size', '?')} · {d['name']}"
                    walk(d.get("children") or [])
            walk(out.get("blockdevices", []))
            return list(res.items())

        def build_backup(self, page):
            g = Adw.PreferencesGroup(title="Backups (btrbk)",
                description="Snapshots and send/receive backups to another btrfs disk, done by "
                            "btrbk. Don't use this and Scheduled snapshots for the same subvolume.")
            if not shutil.which("btrbk"):
                g.add(row("btrbk is not installed", f"Install it with: {pkg_hint('btrbk')}"))
                page.add(g)
                return
            cur = bk_saved()
            if cur and cur["uuid"].lower() != self.cur.lower():
                cur = None
            disks = self.btrfs_disks()
            if cur and cur["dest_uuid"] and cur["dest_uuid"] not in dict(disks):
                disks.append((cur["dest_uuid"], f"Saved destination ({cur['dest_uuid'][:8]}…, "
                                                 "not connected)"))
            self.bk_uuids = [""] + [u for u, _ in disks]
            self.bk_dest = Adw.ComboRow(title="Backup destination", model=Gtk.StringList.new(
                ["None (snapshots only)"] + [t for _, t in disks]),
                subtitle=("Must be a btrfs disk other than this one" if disks else
                         "No other btrfs disk found (check with: lsblk -f). "
                         "Only snapshots on this disk are possible."))
            if cur and cur["dest_uuid"] in self.bk_uuids:
                self.bk_dest.set_selected(self.bk_uuids.index(cur["dest_uuid"]))
            g.add(self.bk_dest)
            sel = set(cur["subvols"]) if cur else set()
            self.bk_subs = {}
            for p in sorted(x["path"] for x in self.subs.values()
                            if "/" not in x["path"] and not x["is_snap"]
                            and x["path"] not in (SCHED_DIR, BK_SNAPDIR)):
                r = Adw.SwitchRow(title=esc(p), subtitle="Include", active=p in sel)
                self.bk_subs[p] = r
                g.add(r)
            self.bk_snap = Adw.SpinRow.new_with_range(1, 365, 1)
            self.bk_snap.set_title("Keep snapshots on this disk (days)")
            self.bk_snap.set_value(cur["snap_days"] if cur else 3)
            self.bk_keep = Adw.SpinRow.new_with_range(1, 3650, 1)
            self.bk_keep.set_title("Keep backups on the destination (days)")
            self.bk_keep.set_subtitle("Older ones are deleted when a backup runs")
            self.bk_keep.set_value(cur["keep_days"] if cur else 14)
            act = Adw.ActionRow(title="Save or test", subtitle="Preview uses the saved settings "
                                "and changes nothing")
            self.bk_btns = []
            for text, fn, css in (("Preview", self.bk_preview, None),
                                  ("Run now", self.bk_run, None),
                                  ("Save", self.bk_save, "suggested-action")):
                b = Gtk.Button(label=text, valign=Gtk.Align.CENTER)
                if css:
                    b.add_css_class(css)
                else:
                    b.set_sensitive(bool(cur))
                    self.bk_btns.append(b)
                b.connect("clicked", fn)
                act.add_suffix(b)
            self.bk_auto = Adw.SwitchRow(title="Run automatically every day",
                                         active=bool(cur and cur.get("auto")))
            self.bk_time, self.bk_hh, self.bk_mm = time_row(
                *((cur["hour"], cur["minute"]) if cur and "hour" in cur else (3, 30)))
            self.bk_next = Adw.ActionRow(title="Next backup")
            self.bk_last = Adw.ActionRow(title="Last backup")
            self.bk_state = Adw.ActionRow(title="Backup: idle", subtitle="Not running.")
            self.bk_cancel = Gtk.Button(label="Cancel", valign=Gtk.Align.CENTER, visible=False)
            self.bk_cancel.connect("clicked", self.bk_stop)
            self.bk_state.add_suffix(self.bk_cancel)
            if getattr(self, "bk_hold", None) is not None:
                self.bk_state.set_title("Backup: running")
                self.bk_cancel.set_visible(True)
            for w in (self.bk_snap, self.bk_keep, self.bk_auto, self.bk_time, self.bk_next,
                      self.bk_last, act, self.bk_state):
                g.add(w)
            page.add(g)
            self.update_sched()

        def bk_save(self, *_):
            hh, mm = self.bk_hh.get_value_as_int(), self.bk_mm.get_value_as_int()
            conf = {"subvols": [p for p, r in self.bk_subs.items() if r.get_active()],
                    "dest_uuid": self.bk_uuids[self.bk_dest.get_selected()],
                    "dest_dir": "btrfs-space-backups",
                    "snap_days": int(self.bk_snap.get_value()),
                    "keep_days": int(self.bk_keep.get_value()),
                    "auto": self.bk_auto.get_active(), "hour": hh, "minute": mm}
            if not conf["subvols"]:
                self.notify(Adw.Toast(title="Choose at least one subvolume."))
                return
            where = "the destination disk" if conf["dest_uuid"] else "this disk only (no backups)"
            self.ask("Save backup settings?",
                     f"Subvolumes: {', '.join(conf['subvols'])}. Snapshots stay {conf['snap_days']} "
                     f"days; backups go to {where} and stay {conf['keep_days']} days.\n\nAs root "
                     f"this creates {BK_SNAPDIR}/ on this disk"
                     + (f" and {conf['dest_dir']}/ on the destination" if conf["dest_uuid"] else "")
                     + f", and writes {BK_CONF}."
                     + (f" It also installs a daily timer at {hh:02d}:{mm:02d} (copies this app to "
                        f"{INSTALLED}, writes two units in {UNIT_DIR}). Backups run only then."
                        if conf["auto"] else " Nothing is backed up until you run it."),
                     "Save", lambda: self.sched_root(
                         ["--bk-write", self.cur, json.dumps(conf)], "Backup settings saved.",
                         lambda: self.set_btns(self.bk_btns, True)))

        def bk_run(self, *_):
            if getattr(self, "bk_hold", None) is not None:
                return
            self.ask("Run backup now?",
                     "This creates snapshots, sends new data to the destination, and deletes btrbk "
                     "snapshots and backups older than your keep times. Use Preview first if you "
                     "haven't. Cancel, or closing the app, stops it; run Preview afterwards to "
                     "see what btrbk reports.", "Run", self.bk_start)

        def bk_start(self):
            self.bk_hold, lines = Hold(), []
            self.bk_state.set_title("Backup: running")
            self.bk_state.set_subtitle("Waiting for the password prompt…")
            self.bk_cancel.set_visible(True)

            def on_line(l):
                lines.append(json.loads(l)["line"])
                self.bk_state.set_subtitle(esc(lines[-1][:150]))

            def done(rc, err):
                self.bk_hold = None
                self.bk_cancel.set_visible(False)
                self.bk_state.set_title("Backup: finished" if not rc else "Backup: stopped or failed")
                self.bk_state.set_subtitle("Not running.")
                self.ask("Backup finished" if not rc else "Backup stopped or failed",
                         "\n".join(lines)[-3500:] or err.strip()[-500:] or "No output.")
                self.refresh()
            run_root(["--bk-run"], on_line, done, hold=self.bk_hold)

        def bk_stop(self, *_):
            if getattr(self, "bk_hold", None) is None:
                return
            stop_hold(self.bk_hold)  # EOF tells the helper to stop btrbk; also before it started
            self.bk_state.set_subtitle("Stopping…")

        def bk_preview(self, *_):
            lines = []

            def done(rc, err):
                text = "\n".join(lines)[-3500:] or err.strip()[-500:] or "No output."
                self.ask("Preview (nothing was changed)" if not rc else "Preview failed", text)
            run_root(["--bk-preview"], lambda l: lines.append(json.loads(l)["line"]), done)

        def ask_delete(self, x):
            new = hasattr(Adw, "AlertDialog")
            note = ("\n\nThis looks managed by snapper or Timeshift. Delete it with that "
                    "tool so its records stay correct."
                    if re.search(r"\.snapshots|timeshift", x["path"], re.I) else "")
            frees = (f"This frees about {size(x['exclusive'])} (data only it holds)."
                     if "exclusive" in x else "Its size could not be measured." if x.get("failed")
                     else "Its size is still being measured.")
            d = (Adw.AlertDialog if new else Adw.MessageDialog)(
                heading="Delete snapshot?",
                body=f"{x['path']}\n\n{frees}\nThis cannot be undone.{note}")
            if not new:
                d.set_transient_for(self)
            d.add_response("cancel", "Cancel")
            d.add_response("delete", "Delete snapshot")
            d.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
            d.set_default_response("cancel")
            d.set_close_response("cancel")
            d.connect("response", lambda _d, r: r == "delete" and self.do_delete(x))
            d.present(self) if new else d.present()

        def do_delete(self, x):
            def done(rc, err):
                self.notify(Adw.Toast(title=esc(
                    f"Deleted {x['path']}. Space is reclaimed in the background." if not rc
                    else "Delete failed: " + err.strip()[-200:])))
                if not rc:
                    self.refresh()
            run_root(["--snap-delete", self.cur, x["path"]], lambda l: None, done)

        def set_unalloc(self, n):
            if n is None or not hasattr(self, "un_lbl"):
                return
            self.un_lbl.set_label(size(n))
            for c in ("error", "success", "dim-label"):
                self.un_lbl.remove_css_class(c)
            self.un_lbl.add_css_class("error" if n < 2 * 1024 ** 3 else "success")

        def on_balance(self, d):
            if not hasattr(self, "bal_row"):
                return
            self.set_unalloc(d.get("usage", {}).get("unalloc"))
            b = d.get("balance", {"state": "idle"})
            run = b["state"] != "idle"
            self.bal_start.set_visible(not run)
            self.bal_cancel.set_visible(run)
            self.bal_bar.set_visible(run)
            self.bal_row.set_title(f"Balance: {b['state']}")
            if run and b.get("total"):
                self.bal_bar.set_fraction(min(1.0, b["done"] / b["total"]))
                self.bal_row.set_subtitle(f"{b['done']} of about {b['total']} chunks")
            elif not run:
                self.bal_row.set_subtitle("Not running.")
            end = d.get("balance_end")
            if end:
                msg = ("Balance finished." if not end["rc"]
                       else "Balance stopped: " + end["err"][-150:])
                if "No space" in end["err"]:
                    msg += " Try “empty” first."
                self.notify(Adw.Toast(title=esc(msg)))

        # -- health -----------------------------------------------------------
        def build_health(self):
            page = Adw.PreferencesPage()
            g = Adw.PreferencesGroup(title="Scrub", description="A scrub reads every block, "
                "checks it against its checksum and repairs it from a good copy if it can.")
            self.sc_row = Adw.ActionRow(title="Not monitoring", subtitle=
                "Press Start monitoring to read scrub status. It may ask for your password.")
            self.btn_connect = Gtk.Button(label="Start monitoring", valign=Gtk.Align.CENTER)
            self.btn_connect.add_css_class("suggested-action")
            self.btn_connect.connect("clicked", self.start_watch)
            self.btn_start = Gtk.Button(label="Start scrub", valign=Gtk.Align.CENTER,
                                        sensitive=False, visible=False)
            self.btn_cancel = Gtk.Button(label="Cancel", valign=Gtk.Align.CENTER, visible=False)
            self.btn_start.connect("clicked", lambda *_: self.send("start"))
            self.btn_cancel.connect("clicked", lambda *_: self.send("cancel"))
            self.sc_row.add_suffix(self.btn_cancel)
            self.sc_row.add_suffix(self.btn_start)
            self.sc_row.add_suffix(self.btn_connect)
            self.prog_row = Adw.ActionRow(title="Progress", visible=False)
            self.bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=180)
            self.prog_row.add_suffix(self.bar)
            self.err_row = Adw.ActionRow(title="Errors found")
            self.err_lbl = label("–")
            self.err_row.add_suffix(self.err_lbl)
            for r in (self.sc_row, self.prog_row, self.err_row):
                g.add(r)
            page.add(g)
            self.dev_group = Adw.PreferencesGroup(title="Device error counters",
                description="Counted since the filesystem was created or the counters were "
                            "last reset. Any non-zero value deserves attention.")
            self.dev_rows = {}
            page.add(self.dev_group)
            self.dev_group.set_visible(False)
            g = Adw.PreferencesGroup(title="Schedule")
            self.hs_row = Adw.ActionRow(title="Scheduled scrub", subtitle="Reading…")
            g.add(self.hs_row)
            page.add(g)
            return Gtk.ScrolledWindow(child=page)

        def tab_changed(self, *_):
            name = self.vs.get_visible_child_name()
            if name == "health" and hasattr(self, "bm_w"):
                self.update_bm()
            if (name in ("health", "maint") and not self.wp and getattr(self, "cur", None)
                    and session.p is not None and session.p.poll() is None):
                self.start_watch()  # password is already cached: no extra button press

        def start_watch(self, *_):
            if self.wp:
                return
            uuid = self.cur
            hold = Hold()
            self.wp, self.watch_uuid = hold, uuid
            self.set_connected(True)
            self.sc_row.set_title("Starting…")
            self.sc_row.set_subtitle("Reading scrub status…")

            def line(l):
                try:
                    d = json.loads(l)
                except ValueError:
                    return
                self.on_health(hold, d)
            run_root(["--watch", uuid, self.fs[uuid]], line,
                     lambda rc, err: self.watch_ended(hold, rc, err), hold=hold)

        def stop_watch(self):
            p, self.wp = self.wp, None
            stop_hold(p)

        def send(self, cmd):
            try:
                self.wp[0].stdin.write(cmd + "\n")
                self.wp[0].stdin.flush()
            except Exception:
                pass

        def watch_ended(self, p, rc, err):
            if p is not self.wp:
                return
            self.wp = None
            self.btn_start.set_sensitive(False)
            self.btn_cancel.set_visible(False)
            self.btn_start.set_visible(False)
            self.set_connected(False)
            self.sc_row.set_title("Not monitoring")
            self.sc_row.set_subtitle("Press Start monitoring to read scrub status. It may ask for your password.")
            if rc:
                why = {126: "Password prompt cancelled.", 127: "Not authorised (wrong password?)."}
                self.notify(Adw.Toast(title=esc(
                    why.get(rc) or "Health monitor stopped: " + (err.strip()[-150:] or "cancelled"))))

        def on_health(self, p, d):
            if p is not self.wp:
                return
            self.on_balance(d)
            sc = d["scrub"]
            if d.get("error") and not sc:
                self.sc_row.set_title("Could not read scrub status")
                self.sc_row.set_subtitle(esc(d["error"][-200:]))
                return
            status = sc.get("status", "never run")
            running = status == "running"
            self.btn_start.set_sensitive(not running)
            self.btn_start.set_visible(not running)
            self.btn_cancel.set_visible(running)
            self.sc_row.set_title(f"Scrub: {status}")
            self.sc_row.set_subtitle(esc(" · ".join(x for x in (
                sc.get("scrub_started", ""), "took " + sc["duration"] if "duration" in sc
                else "") if x) or "Never run on this filesystem."))
            done = sum(int(sc.get(k, 0)) for k in ("data_bytes_scrubbed", "tree_bytes_scrubbed")
                       if str(sc.get(k, "")).isdigit())
            self.prog_row.set_visible(running)
            if running:
                self.bar.set_fraction(min(1.0, done / self.used) if self.used else 0)
                self.prog_row.set_subtitle(f"≈ {size(done)} checked")
            num = lambda k: int(sc[k]) if str(sc.get(k, "")).isdigit() else 0
            fixed, unc = num("corrected_errors"), num("uncorrectable_errors")
            total = sum(num(k) for k in sc if k.endswith("_errors") and k != "corrected_errors")
            for c in ("error", "success", "dim-label"):
                self.err_lbl.remove_css_class(c)
            if not sc.get("status"):
                self.err_lbl.set_label("–")
                self.err_lbl.add_css_class("dim-label")
            elif total or fixed:
                self.err_lbl.set_label(f"{total} found · {fixed} corrected · {unc} uncorrectable")
                self.err_lbl.add_css_class("error" if unc or total > fixed else "dim-label")
            else:
                self.err_lbl.set_label("None")
                self.err_lbl.add_css_class("success")
            for dev, st in d["devices"].items():
                bad = {k.replace("_errs", ""): v for k, v in st.items() if v}
                text = ("No errors" if not bad else
                        " · ".join(f"{k} {v}" for k, v in bad.items()))
                if dev not in self.dev_rows:
                    r = Adw.ActionRow(title=esc(dev))
                    r.add_prefix(Gtk.Image(icon_name="drive-harddisk-symbolic"))
                    self.dev_group.add(r)
                    self.dev_group.set_visible(True)
                    self.dev_rows[dev] = r
                self.dev_rows[dev].set_subtitle(esc(text))
                (self.dev_rows[dev].add_css_class if bad else
                 self.dev_rows[dev].remove_css_class)("error")

        # -- snapshot compare / restore --------------------------------------
        def open_diff(self, snap, live):
            lb = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            lb.add_css_class("boxed-list")
            entry = Adw.EntryRow(title="Only compare this folder (optional, e.g. Documents)")
            go = Gtk.Button(label="Compare again", valign=Gtk.Align.CENTER)
            go.add_css_class("suggested-action")
            entry.add_suffix(go)
            g = Adw.PreferencesGroup()
            g.add(entry)
            hide_sw = Adw.SwitchRow(title="Hide hidden files and folders",
                                    subtitle="Skips names starting with a dot, and everything "
                                             "inside such folders (.cache, .config, …)")
            g.add(hide_sw)
            status = Gtk.Label(xalign=0, wrap=True, label="Starting comparison…")
            status.add_css_class("dim-label")
            status.set_hexpand(True)
            spin = Gtk.Spinner()
            srow = Gtk.Box(spacing=8)
            srow.append(spin)
            srow.append(status)
            info = Adw.PreferencesGroup()
            info_rows = []

            def fill_info():  # also called when a size arrives while this page is open
                for r in info_rows:
                    info.remove(r)
                me = next((x for x in self.subs.values() if x["path"] == snap), {})
                rows = []
                if "exclusive" in me:
                    note = " · from last scan, updating" if me.get("stale") else ""
                    rows.append(row(
                        "Frees if deleted",
                        f"Taken from {live or 'a deleted subvolume'} · {size(me['total'])} "
                        f"inside, {size(me['shared'])} shared with others{note}",
                        size(me["exclusive"]), "heading"))
                elif me.get("failed"):
                    rows.append(row("Frees if deleted", "Could not be measured. Scan again to retry."))
                else:
                    src = f"Taken from {live or 'a deleted subvolume'}"
                    rows.append(row("Frees if deleted", src + (
                        " · measuring…" if self.busy else " · not measured yet, press Scan")))
                info_rows[:] = rows
                for r in rows:
                    info.add(r)
            fill_info()
            search = Gtk.SearchEntry(placeholder_text="Filter results", visible=False)
            search.connect("search-changed", lambda *_: refresh_all())
            kinds = Gtk.Box(spacing=12, halign=Gtk.Align.START, visible=False)
            kinds_btns = Gtk.Box()
            kinds_btns.add_css_class("linked")
            kinds.append(kinds_btns)
            first = None
            for k, name in (("all", "All"), ("add", "Added"), ("mod", "Changed"), ("del", "Deleted")):
                b = Gtk.ToggleButton(label=name, active=(k == "all"))
                if first is None:
                    first = b
                else:
                    b.set_group(first)
                b.connect("toggled", lambda b, k=k: b.get_active() and (
                    st.update(kind=k), refresh_all()))
                kinds_btns.append(b)
            sort_dd = Gtk.DropDown.new_from_strings([n for _k, n in SORT_MODES])
            sort_dd.set_tooltip_text("Sort results")
            sort_dd.set_valign(Gtk.Align.CENTER)
            sort_dd.connect("notify::selected", lambda dd, _p: (
                st.update(sort=SORT_MODES[dd.get_selected()][0], cap=PAGE), refresh_all()))
            kinds.append(sort_dd)
            fold_title = Gtk.Label(label="Where the changes are", xalign=0)
            fold_title.add_css_class("heading")
            fold = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            fold.add_css_class("boxed-list")
            showall = Gtk.Button(label="Show every file", halign=Gtk.Align.START, visible=False)
            showall.add_css_class("flat")
            showall.connect("clicked", lambda *_: (
                st.update(dir=here(), files="tree", cap=PAGE), refresh_all()))

            def go_back(*_):
                if st["files"] is not None:       # file list -> back to the folder list
                    st["files"] = None
                    search.set_text("")
                elif st["hist"]:                  # folder list -> the folder above
                    st["dir"] = st["hist"].pop()
                refresh_all()
            back = Gtk.Button(label="‹ Back", halign=Gtk.Align.START, visible=False)
            back.add_css_class("flat")
            back.connect("clicked", go_back)
            more = Gtk.Button(label="Show more", halign=Gtk.Align.CENTER, visible=False)
            more.add_css_class("pill")
            more.connect("clicked", lambda *_: (st.update(cap=st["cap"] + PAGE), render()))
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=12,
                          margin_bottom=12, margin_start=12, margin_end=12)
            for w in (info, srow, g, kinds, search, back, fold_title, fold, showall, lb, more):
                box.append(w)
            sw = Gtk.ScrolledWindow(vexpand=True)
            sw.set_child(Adw.Clamp(child=box))
            tv = Adw.ToolbarView(content=sw)
            hb = Adw.HeaderBar(show_start_title_buttons=False, show_end_title_buttons=False)
            ob = Gtk.Button(icon_name="folder-open-symbolic",
                            tooltip_text="Open snapshot in Files (no need to wait for the comparison)")
            ob.connect("clicked", lambda *_: self.browse_snapshot(snap))
            hb.pack_end(ob)
            tv.add_top_bar(hb)
            def leave(*_):  # page closed: stop the rsync running as root
                self.info_updaters.pop(id(pg), None)
                st["tok"] += 1
                stop_hold(st.get("hold"))
            pg = Adw.NavigationPage(child=tv, title=snap)
            pg.connect("hidden", leave)
            self.info_updaters[id(pg)] = fill_info
            self.nav.push(pg)
            st = {"tok": 0, "n": 0, "c": {"add": 0, "mod": 0, "del": 0}, "all": [],
                  "shown": 0, "done": False, "more": False, "cap": 500,
                  # folder browsing: "dir" is where we are ("" = top), "hist" the folders we came
                  # through, "files" is None (folder list), "tree" (every file below dir) or
                  # "direct" (only files straight inside dir)
                  "t": new_tally(), "dir": "", "hist": [], "files": None, "kind": "all",
                  # the same tallies without hidden paths, used while "hide hidden" is on
                  "hide": False, "sort": "default", "nv": 0, "cv": {"add": 0, "mod": 0, "del": 0},
                  "tv": new_tally()}
            PAGE, CAP_MEM = 500, 200000

            def cur_n():
                return st["nv"] if st["hide"] else st["n"]

            def cur_c():
                return st["cv"] if st["hide"] else st["c"]

            def cur_tally():
                return st["tv"] if st["hide"] else st["t"]

            def here():  # the folder being shown, past any chain of single-folder levels
                return tally_descend(cur_tally(), st["dir"], st["kind"])

            def summary():
                if not st["done"]:
                    return
                c = cur_c()
                if not st["n"]:
                    status.set_label("No changes: the live subvolume matches this snapshot.")
                    return
                if not cur_n():
                    status.set_label(f"All {st['n']} changes are in hidden files or folders. "
                                     "Turn off the hide switch to see them.")
                    return
                cap = (f" · showing {st['shown']}, press Show more or use the filter"
                       if st["more"] else "")
                status.set_label(f"Since this snapshot: {c['add']} added, "
                                 f"{c['mod']} changed, {c['del']} deleted{cap}")

            def files_mode():
                return st["files"] is not None or bool(search.get_text())

            def match(c):
                return (search.get_text().lower() in c["p"].lower()
                        and st["kind"] in ("all", c["k"])
                        and not (st["hide"] and is_hidden(c["p"]))
                        and in_dir(c["p"]))

            def in_dir(p):
                d = st["dir"]
                if st["files"] == "direct":
                    return p.rpartition("/")[0] == d
                return not d or p.startswith(d + "/")

            def build_folders():
                while (ch := fold.get_first_child()):
                    fold.remove(ch)
                kind, t = st["kind"], cur_tally()
                cur = here()
                subs, nfiles = tally_view(t, cur, kind)
                fold_title.set_label(f"In {cur}" if cur else "Where the changes are")
                showall.set_label("Show every file in here" if cur else "Show every file")

                def parts(cnt):
                    return " · ".join(f"{cnt[k]} {w}" for k, w in (
                        ("add", "added"), ("mod", "changed"), ("del", "deleted"))
                        if cnt[k] and kind in ("all", k))

                def enter(d, files=None):
                    if d != cur:  # "files directly here" stays in the same folder
                        st["hist"].append(cur)
                    st.update(dir=d, files=files, cap=PAGE)
                    refresh_all()
                if nfiles:
                    r = Adw.ActionRow(title="Files directly in this folder",
                                      subtitle=parts(t["here"][cur]), activatable=True)
                    r.add_prefix(Gtk.Image(icon_name="text-x-generic-symbolic"))
                    r.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                    r.connect("activated", lambda _r: enter(cur, "direct"))
                    fold.append(r)
                rows = order_folders([(sum(v for k, v in cnt.items() if kind in ("all", k)),
                                       name, cnt) for name, cnt in subs], st["sort"])
                for n, path, cnt in rows[:200]:
                    # a chain of single folders is shown as one row: a/b/c
                    shown = tally_descend(t, path, kind)
                    label = shown[len(cur) + 1:] if cur else shown
                    r = Adw.ActionRow(title=esc(label), subtitle=parts(cnt), activatable=True)
                    r.add_prefix(Gtk.Image(icon_name="folder-symbolic"))
                    r.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
                    r.connect("activated", lambda _r, path=path: enter(path))
                    fold.append(r)

            def refresh_all():
                fm = files_mode()
                has = cur_n() > 0
                for w in (fold, fold_title):
                    w.set_visible(not fm and has)
                showall.set_visible(not fm and has)
                back.set_visible(has and (st["files"] is not None
                                          or (not fm and bool(st["hist"]))))
                lb.set_visible(fm)
                if fm:
                    st["cap"] = max(st["cap"], PAGE)
                    render()
                else:
                    more.set_visible(False)
                    build_folders()
                    summary()

            def render():
                while (ch := lb.get_first_child()):
                    lb.remove(ch)
                st["shown"], st["more"] = 0, False
                for c in order_changes([c for c in st["all"] if match(c)], st["sort"]):  # hidden ones last
                    if st["shown"] >= st["cap"]:
                        st["more"] = True
                        break
                    lb.append(self.change_row(c, snap, live))
                    st["shown"] += 1
                more.set_visible(st["more"])
                summary()

            def compare(*_):
                st["tok"] += 1
                tok = st["tok"]
                st.update(n=0, c={"add": 0, "mod": 0, "del": 0}, all=[], shown=0, done=False,
                          more=False, cap=PAGE, t=new_tally(), dir="", hist=[], files=None,
                          nv=0, cv={"add": 0, "mod": 0, "del": 0}, tv=new_tally())
                kinds.set_visible(True)
                more.set_visible(False)
                while (ch := lb.get_first_child()):
                    lb.remove(ch)
                status.set_label("Comparing… (asks for your password the first time)")
                search.set_visible(True)
                go.set_sensitive(False)
                spin.start()

                def line(l):
                    if tok != st["tok"]:
                        return
                    c = json.loads(l)
                    st["c"][c["k"]] += 1
                    st["n"] += 1
                    tally_add(st["t"], c["p"], c["k"])
                    if not is_hidden(c["p"]):
                        st["cv"][c["k"]] += 1
                        st["nv"] += 1
                        tally_add(st["tv"], c["p"], c["k"])
                    if cur_n() % 25 == 1:
                        status.set_label(f"Comparing… {cur_n()} changes so far")
                    if len(st["all"]) < CAP_MEM:
                        st["all"].append(c)
                        # hidden paths wait for the final, ordered render so they never come first
                        if files_mode() and not is_hidden(c["p"]) and match(c):
                            if st["shown"] < st["cap"]:
                                lb.append(self.change_row(c, snap, live))
                                st["shown"] += 1
                            else:
                                st["more"] = True
                                more.set_visible(True)
                    if not files_mode() and (cur_n() == 1 or cur_n() % 200 == 0):
                        refresh_all()

                def done(rc, err):
                    if tok != st["tok"]:
                        return
                    go.set_sensitive(True)
                    spin.stop()
                    if rc:
                        status.set_label(f"Failed: {err.strip()[-300:]}")
                        return
                    st["done"] = True
                    refresh_all()
                stop_hold(st.get("hold"))
                st["hold"] = Hold()
                run_root(["--diff", self.cur, snap, live, entry.get_text().strip() or "."],
                         line, done, hold=st["hold"])
            def toggle_hidden(*_):
                st["hide"] = hide_sw.get_active()
                st["cap"] = PAGE
                if st["hide"] and is_hidden(st["dir"]):
                    while is_hidden(st["dir"]):  # the folder we were inside is now hidden
                        st["dir"] = st["hist"].pop() if st["hist"] else ""
                    st["files"] = None
                refresh_all()
            hide_sw.connect("notify::active", toggle_hidden)
            go.connect("clicked", compare)
            entry.connect("entry-activated", compare)
            if live is None:
                entry.set_sensitive(False)
                go.set_sensitive(False)
                status.set_label("The subvolume this was taken from no longer exists, so "
                                 "there is nothing to compare with. You can still delete it "
                                 "with the bin button in the Snapshots list.")
            else:
                compare()  # opening a snapshot means wanting to see what changed

        def change_row(self, c, snap, live):
            icon, tip = {"add": ("list-add-symbolic", "Added since snapshot"),
                         "mod": ("document-edit-symbolic", "Changed since snapshot"),
                         "del": ("user-trash-symbolic", "Deleted since snapshot")}[c["k"]]
            r = Adw.ActionRow(title=esc(c["p"]),
                              subtitle=tip + (f" · {size(c['s'])}" if "s" in c else ""))
            if hasattr(r, "set_title_selectable"):
                r.set_title_selectable(True)
            r.add_prefix(Gtk.Image(icon_name=icon))
            if c["k"] != "add" or live:
                r.add_suffix(self.open_menu(c, snap, live))
            if c["k"] != "add":
                b = Gtk.Button(icon_name="document-revert-symbolic", valign=Gtk.Align.CENTER,
                               tooltip_text="Restore from snapshot")
                b.add_css_class("flat")
                b.connect("clicked", lambda *_: self.ask_restore(c, snap, live))
                r.add_suffix(b)
            return r

        def open_menu(self, c, snap, live):
            """Menu to open the old (snapshot) and new (live) file, or the folder holding it."""
            pop = Gtk.Popover()
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=4,
                          margin_bottom=4, margin_start=4, margin_end=4)
            items = []
            if c["k"] != "add":
                items += [("Open snapshot version", False, "old"),
                          ("Show snapshot copy in folder", True, "old")]
            if c["k"] != "del" and live:
                items += [("Open current file", False, "new"),
                          ("Show current file's folder", True, "new")]
            for label, folder, which in items:
                b = Gtk.Button(label=label, halign=Gtk.Align.FILL)
                b.add_css_class("flat")
                b.get_child().set_halign(Gtk.Align.START)
                b.connect("clicked", lambda _b, f=folder, w=which: (
                    pop.popdown(), self.open_version(c, snap, live, w, f)))
                col.append(b)
            pop.set_child(col)
            mb = Gtk.MenuButton(icon_name="document-open-symbolic", valign=Gtk.Align.CENTER,
                                tooltip_text="Open old or new version", popover=pop)
            mb.add_css_class("flat")
            return mb

        def launch(self, path, folder):
            target = os.path.dirname(path) if folder else path
            try:
                Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(target).get_uri(), None)
            except GLib.Error as e:
                self.notify(Adw.Toast(title=esc(f"Could not open it: {e.message}")))

        def browse_snapshot(self, snap):
            p = live_file_path(snap, "", self.cur, self.mounts())
            if p and os.path.isdir(p):
                self.launch(p, False)
                return
            held = self.browsed.get(snap)
            if held and held["path"] and os.path.isdir(held["path"]):
                self.launch(held["path"], False)
                return
            if held and held["path"] is None:  # mount still starting
                return
            held = self.browsed[snap] = {"hold": Hold(), "path": None}
            self.notify(Adw.Toast(title="Mounting the snapshot (asks for your password the first time)…"))

            def line(l):
                held["path"] = json.loads(l)["path"]
                self.launch(held["path"], False)
                self.notify(Adw.Toast(title="Snapshot opened read-only. It stays mounted until "
                                            "you close Btrfs Space."))

            def done(rc, err):
                if self.browsed.get(snap) is held:
                    self.browsed.pop(snap)
                if rc and held["path"] is None:
                    self.notify(Adw.Toast(title=esc("Could not open it: " + err.strip()[-200:])))
            run_root(["--snap-browse", self.cur, snap], line, done, hold=held["hold"])

        def open_version(self, c, snap, live, which, folder):
            if which == "new":
                p = live_file_path(live, c["p"], self.cur, self.mounts())
                if not p or not os.path.lexists(p):
                    self.notify(Adw.Toast(title="Could not open it: the live subvolume is not "
                                                "mounted where this file would be."))
                    return
                self.launch(p, folder)
                return
            out = []

            def done(rc, err):
                if rc or not out:
                    self.notify(Adw.Toast(title=esc("Could not open it: " + err.strip()[-200:])))
                    return
                self.view_dirs.append(out[0]["dir"])  # removed when the window closes
                self.launch(out[0]["path"], folder)
            run_root(["--export", self.cur, snap, c["p"], str(os.getuid())],
                     lambda l: out.append(json.loads(l)), done)

        def mounts(self):
            try:
                return json.loads(sh("findmnt", "-lJ", "-t", "btrfs", "-o",
                                     "TARGET,UUID,FSROOT")).get("filesystems", [])
            except (subprocess.CalledProcessError, ValueError, OSError):
                return []

        def ask_restore(self, c, snap, live):
            new = hasattr(Adw, "AlertDialog")
            d = (Adw.AlertDialog if new else Adw.MessageDialog)(
                heading="Restore file?", body=f"{c['p']}\n\nFrom snapshot {snap}.")
            if not new:
                d.set_transient_for(self)
            d.add_response("cancel", "Cancel")
            mod = c["k"] == "mod"
            d.add_response("copy", "Restore as copy" if mod else "Restore")
            if mod:
                d.add_response("overwrite", "Replace current file")
                d.set_response_appearance("overwrite", Adw.ResponseAppearance.DESTRUCTIVE)
            d.set_default_response("copy")
            d.set_close_response("cancel")
            d.connect("response", lambda _d, r: r != "cancel" and
                      self.do_restore(c, snap, live, r))
            d.present(self) if new else d.present()

        def do_restore(self, c, snap, live, mode):
            out = []

            def done(rc, err):
                msg = (f"Restored to {out[0]['dest']}" if not rc and out
                       else f"Restore failed: {err.strip()[-200:]}")
                self.notify(Adw.Toast(title=esc(msg)))
            run_root(["--restore", self.cur, snap, live, c["p"], mode],
                     lambda l: out.append(json.loads(l)), done)

    class App(Adw.Application):
        def __init__(self):
            super().__init__(application_id=APP_ID)
            self.connect("activate", lambda a: Win(a).present())

    App().run([sys.argv[0]])


if __name__ == "__main__":
    a = sys.argv[1:]
    cmds = {"--scan": (scan, 1), "--watch": (watch, 2), "--diff": (diff, 4),
            "--restore": (restore, 5), "--export": (export, 4), "--snap-browse": (snap_browse, 2), "--quota-enable": (quota_enable, 1), "--snap-create": (snap_create, 4),
            "--snap-delete": (snap_delete, 2),
            "--sched-install": (sched_install, 2), "--sched-remove": (sched_remove, 0),
            "--sched-run": (sched_run, 0), "--sched-preview": (lambda: sched_run(True), 0),
            "--bk-write": (bk_write, 2), "--bk-remove": (bk_remove, 0),
            "--bk-preview": (lambda: bk_exec("dryrun"), 0), "--bk-run": (lambda: bk_exec("run", True), 0),
            "--bk-auto": (lambda: bk_exec("run"), 0), "--bm-apply": (bm_apply, 1), "--serve": (lambda: serve(cmds), 0)}
    if a and a[0] != "--install-helper" and a[0] not in cmds:
        sys.exit(f"unknown option {a[0]}\nusage: {os.path.basename(sys.argv[0])} "
                 "[--install-helper] [" + " | ".join(sorted(cmds)) + "]\n(no option: open the app)")
    if a and a[0] == "--install-helper":
        install_helper()
        if a[1:] and a[1] in cmds:  # same root process, same password prompt
            os.execv(PY, [PY, INSTALLED, *a[1:]])
        sys.exit(0 if not a[1:] else "bad command")
    if a and a[0] in cmds and len(a) - 1 != cmds[a[0]][1]:
        sys.exit(f"usage: {a[0]} takes {cmds[a[0]][1]} argument(s)")
    if a and a[0] in cmds and a[0] not in ("--watch", "--serve", "--snap-browse") and os.environ.get("BTRFS_SPACE_NS") != "1":
        os.environ["BTRFS_SPACE_NS"] = "1"
        try:  # re-exec inside a private mount namespace
            os.execvp("unshare", ["unshare", "-m", "--propagation", "private",
                                  sys.executable, os.path.abspath(__file__), *a])
        except OSError:
            pass
    if a and a[0] in cmds and len(a) - 1 == cmds[a[0]][1]:
        try:
            cmds[a[0]][0](*a[1:])
        except subprocess.CalledProcessError as e:
            sys.exit((e.stderr or "").strip() or str(e))
        except OSError as e:
            sys.exit(f"{e.strerror or e}" + (f": {e.filename}" if e.filename else ""))
    else:
        main()
