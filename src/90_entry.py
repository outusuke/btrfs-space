# FRAGMENT of btrfs-space.py -- edit here, then run `python3 build.py`.
# Layer 90. Lower layers never use names defined in higher layers (checked by build.py).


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
