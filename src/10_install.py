# FRAGMENT of btrfs-space.py -- edit here, then run `python3 build.py`.
# Layer 10. Lower layers never use names defined in higher layers (checked by build.py).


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
def desktop_entry_path():
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(base, "applications", APP_ID + ".desktop")


def _exec_arg(a):
    """One Exec= argument: quoted, with the double escaping the desktop-entry spec asks for."""
    q = re.sub(r'(["`$\\])', r"\\\1", a).replace("%", "%%")
    return '"' + q.replace("\\", "\\\\") + '"'


def desktop_entry_text():
    return ("[Desktop Entry]\nType=Application\nName=Btrfs Space\n"
            "Comment=See where the space on a Btrfs filesystem went\n"
            f"Exec={_exec_arg(PY)} {_exec_arg(os.path.realpath(__file__))}\n"
            "Icon=drive-harddisk\nTerminal=false\nStartupNotify=true\n"
            "Categories=System;Filesystem;\n")


def desktop_entry_installed():
    return os.path.isfile(desktop_entry_path())


def _refresh_desktop_db(d):
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", d], capture_output=True)


def add_desktop_entry():
    """Show the app in the user's applications menu. It runs the file it was started from."""
    p = desktop_entry_path()
    d = os.path.dirname(p)
    os.makedirs(d, exist_ok=True)
    with open(p + ".new", "w", encoding="utf-8") as f:
        f.write(desktop_entry_text())
    os.chmod(p + ".new", 0o644)
    os.replace(p + ".new", p)
    _refresh_desktop_db(d)


def remove_desktop_entry():
    p = desktop_entry_path()
    try:
        os.unlink(p)
    except FileNotFoundError:
        return
    _refresh_desktop_db(os.path.dirname(p))
