# FRAGMENT of btrfs-space.py -- edit here, then run `python3 build.py`.
# Layer 50. Lower layers never use names defined in higher layers (checked by build.py).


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
