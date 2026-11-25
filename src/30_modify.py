# FRAGMENT of btrfs-space.py -- edit here, then run `python3 build.py`.
# Layer 30. Lower layers never use names defined in higher layers (checked by build.py).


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
