# FRAGMENT of btrfs-space.py -- edit here, then run `python3 build.py`.
# Layer 60. Lower layers never use names defined in higher layers (checked by build.py).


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
