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
