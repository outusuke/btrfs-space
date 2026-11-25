# FRAGMENT of btrfs-space.py -- edit here, then run `python3 build.py`.
# Layer 20. Lower layers never use names defined in higher layers (checked by build.py).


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
