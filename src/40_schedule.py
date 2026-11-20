# FRAGMENT of btrfs-space.py -- edit here, then run `python3 build.py`.
# Layer 40. Lower layers never use names defined in higher layers (checked by build.py).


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
