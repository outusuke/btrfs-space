#!/usr/bin/env python3
"""Integration test for the root helpers, on a throwaway loopback Btrfs. Needs root.

    sudo python3 tests/integration.py -v
    sudo BTRFS_SPACE_FILE=/path/to/other.py python3 tests/integration.py   # test another copy

Safety: it creates ONE image file in its own temp dir, formats it, loop-mounts it and runs the
helpers against that filesystem's UUID only. It never lists, scans or touches any other
filesystem, writes nothing under /etc or /usr, and removes everything on exit.
Needs: btrfs-progs, rsync, util-linux (mount, losetup). Not run by `unittest discover`
(the file name does not start with test_).
"""
import contextlib, glob, importlib.util, io, json, os, shutil, subprocess, sys, tempfile
import time, unittest, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET = os.environ.get("BTRFS_SPACE_FILE") or os.path.join(HERE, "..", "btrfs-space.py")
UUID = str(uuid.uuid4())
WORK = MNT = None
TMP_PAT = os.path.join(tempfile.gettempdir(), "btrfs-space-*")
BASELINE = set()
M = None


def load(path):
    spec = importlib.util.spec_from_file_location("btrfs_space_integration", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def sh(*cmd, check=True):
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def rd(path):
    with open(path) as f:
        return f.read()


def wr(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def helper(*args):
    """Run a root helper command as a script (skipping the unshare re-exec: we clean up ourselves)."""
    env = dict(os.environ, BTRFS_SPACE_NS="1")
    return subprocess.run([sys.executable, TARGET, *args], capture_output=True, text=True,
                          env=env, stdin=subprocess.DEVNULL, timeout=120)


def helper_stream(*args):
    """Helpers that stop when stdin closes (scan, diff): keep stdin open until stdout ends."""
    env = dict(os.environ, BTRFS_SPACE_NS="1")
    p = subprocess.Popen([sys.executable, TARGET, *args], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    out = p.stdout.read()
    p.stdin.close()
    err = p.stderr.read()
    rc = p.wait(timeout=120)
    p.stdout.close()
    p.stderr.close()
    return rc, [json.loads(l) for l in out.splitlines() if l.strip()], err


def setUpModule():
    global WORK, MNT, M
    if os.geteuid() != 0:
        sys.exit("run as root: sudo python3 tests/integration.py")
    for tool in ("mkfs.btrfs", "btrfs", "rsync", "mount", "umount"):
        if not shutil.which(tool):
            sys.exit(f"missing tool: {tool}")
    BASELINE.update(glob.glob(TMP_PAT))
    WORK = tempfile.mkdtemp(prefix="bsit-")
    img, MNT = os.path.join(WORK, "a.img"), os.path.join(WORK, "mnt")
    os.mkdir(MNT)
    with open(img, "wb") as f:
        f.truncate(400 * 1024 ** 2)
    sh("mkfs.btrfs", "-q", "-f", "-U", UUID, img)
    sh("mount", "-o", "loop", img, MNT)
    # does `mount UUID=...` resolve on this machine? (the helpers rely on it)
    probe = tempfile.mkdtemp(prefix="bsit-probe-")
    try:
        r = sh("mount", "-o", "ro", f"UUID={UUID}", probe, check=False)
        if r.returncode:
            tearDownModule()
            sys.exit("this system cannot resolve mount UUID=... for loop devices; cannot test: "
                     + r.stderr.strip())
        sh("umount", probe)
    finally:
        os.rmdir(probe)
    # seed
    for sv in ("@home", "@data"):
        sh("btrfs", "subvolume", "create", os.path.join(MNT, sv))
    home = os.path.join(MNT, "@home")
    wr(home + "/file.txt", "one\n")
    wr(home + "/gone.txt", "will be deleted\n")
    wr(home + "/d/x", "in snapshot\n")
    wr(os.path.join(MNT, "@data") + "/blob", "x" * 1_000_000)
    sh("btrfs", "subvolume", "create", os.path.join(MNT, "@data", "nested"))
    wr(os.path.join(MNT, "@data", "nested") + "/big", "y" * 3_000_000)   # not @data's own data
    sh("btrfs", "subvolume", "snapshot", "-r", home, os.path.join(MNT, "snap-home-1"))
    time.sleep(1.1)                          # rsync's quick check compares whole seconds
    wr(home + "/file.txt", "two\n")          # changed since the snapshot
    os.unlink(home + "/gone.txt")            # deleted since the snapshot
    wr(home + "/new.txt", "added\n")         # added since the snapshot
    wr(home + "/d/extra", "live only\n")     # makes d non-empty and different
    sh("sync")
    M = load(TARGET)


def tearDownModule():
    if MNT and os.path.ismount(MNT):
        if sh("umount", MNT, check=False).returncode:
            sh("umount", "-l", MNT, check=False)
    if WORK:
        shutil.rmtree(WORK, ignore_errors=True)


class Helpers(unittest.TestCase):
    def test_01_scan(self):
        rc, ev, err = helper_stream("--scan", UUID)
        self.assertEqual(rc, 0, err)
        ov = next(e for e in ev if e["type"] == "overview")
        paths = {s["path"]: s for s in ov["subvols"]}
        self.assertTrue({"@home", "@data", "snap-home-1"} <= set(paths), paths)
        self.assertTrue(paths["snap-home-1"]["is_snap"])
        self.assertEqual(paths["snap-home-1"]["snapshot_of"], "@home")
        self.assertFalse(paths["@home"]["is_snap"])
        sizes = {e["id"]: e for e in ev if e["type"] == "size"}
        self.assertEqual(set(sizes), {s["id"] for s in ov["subvols"]})   # every one measured
        self.assertGreater(sizes[paths["@data"]["id"]]["total"], 900_000)
        # a subvolume nested inside another is counted once, under its own name
        d, n = sizes[paths["@data"]["id"]], sizes[paths["@data/nested"]["id"]]
        self.assertLess(d["total"], 2_000_000, d)
        self.assertLess(d["exclusive"], 2_000_000, d)
        self.assertGreater(n["total"], 2_900_000, n)
        self.assertGreater(n["exclusive"], 2_900_000, n)
        for e in sizes.values():
            self.assertEqual(e["shared"], e["total"] - e["exclusive"], e)
            self.assertNotIn("failed", e)
        self.assertTrue(ov["chunks"])

    def test_02_failed_mount_leaves_no_temp_dir(self):
        before = set(glob.glob(TMP_PAT))
        r = helper("--snap-create", "00000000-0000-0000-0000-000000000000", "a", "b", "ro")
        self.assertNotEqual(r.returncode, 0)
        rc, _, _ = helper_stream("--scan", "00000000-0000-0000-0000-000000000000")
        self.assertNotEqual(rc, 0)
        self.assertEqual(set(glob.glob(TMP_PAT)) - before, set())

    def test_03_snap_create(self):
        r = helper("--snap-create", UUID, "@data", "snaps/data-1", "ro")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"dest": "snaps/data-1"})
        self.assertIn("ro=true", sh("btrfs", "property", "get", "-ts",
                                    os.path.join(MNT, "snaps/data-1"), "ro").stdout)
        again = helper("--snap-create", UUID, "@data", "snaps/data-1", "ro")
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already exists", again.stderr)
        for bad in ("../escape", "a/../b", "a,b", ""):
            r = helper("--snap-create", UUID, "@data", bad, "ro")
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertFalse(os.path.exists(os.path.join(WORK, "escape")))

    def test_04_snap_delete_only_snapshots(self):
        r = helper("--snap-delete", UUID, "@data")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not a snapshot", r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(MNT, "@data")))
        helper("--snap-create", UUID, "@data", "snaps/tmp-del", "ro")
        r = helper("--snap-delete", UUID, "snaps/tmp-del")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(os.path.join(MNT, "snaps/tmp-del")))

    def test_05_diff(self):
        rc, ev, err = helper_stream("--diff", UUID, "snap-home-1", "@home", ".")
        self.assertEqual(rc, 0, err)
        got = {(e["k"], e["p"]) for e in ev}
        self.assertIn(("mod", "file.txt"), got)
        self.assertIn(("del", "gone.txt"), got)       # in the snapshot, gone from live
        self.assertIn(("add", "new.txt"), got)        # in live, not in the snapshot
        self.assertIn(("add", "d/extra"), got)
        rc, ev, _ = helper_stream("--diff", UUID, "snap-home-1", "@home", "d")
        self.assertEqual({(e["k"], e["p"]) for e in ev}, {("add", "d/extra")})  # limited to a folder
        rc, ev, err = helper_stream("--diff", UUID, "snap-home-1", "@home", "../x")
        self.assertNotEqual(rc, 0)

    def test_06_restore(self):
        home = os.path.join(MNT, "@home")
        r = helper("--restore", UUID, "snap-home-1", "@home", "file.txt", "copy")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), {"dest": "file.txt.restored"})
        self.assertEqual(rd(home + "/file.txt.restored"), "one\n")
        self.assertEqual(rd(home + "/file.txt"), "two\n")                 # never clobbered
        r = helper("--restore", UUID, "snap-home-1", "@home", "gone.txt", "copy")
        self.assertEqual(json.loads(r.stdout), {"dest": "gone.txt"})
        self.assertEqual(rd(home + "/gone.txt"), "will be deleted\n")
        r = helper("--restore", UUID, "snap-home-1", "@home", "file.txt", "overwrite")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rd(home + "/file.txt"), "one\n")
        self.assertFalse([n for n in os.listdir(home) if n.endswith(".restoring")])
        for bad in ("../x", "/etc/passwd", "a/../../b"):
            self.assertNotEqual(helper("--restore", UUID, "snap-home-1", "@home", bad, "copy")
                                .returncode, 0, bad)

    def test_07_restore_over_nonempty_directory_fails_cleanly(self):
        home = os.path.join(MNT, "@home")
        r = helper("--restore", UUID, "snap-home-1", "@home", "d", "overwrite")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("Traceback", r.stderr)                            # one-line message
        self.assertIn("not empty", r.stderr.lower())
        self.assertEqual(rd(home + "/d/extra"), "live only\n")             # live data untouched
        self.assertFalse([n for n in os.listdir(home) if n.endswith(".restoring")])

    def test_08_scheduled_snapshots_create_and_prune(self):
        old_conf = M.SCHED_CONF
        with tempfile.TemporaryDirectory(prefix="bsit-conf-") as d:
            M.SCHED_CONF = os.path.join(d, "schedule.json")
            try:
                wr(M.SCHED_CONF, json.dumps({"uuid": UUID, "subvols": ["@home", "@data"],
                                             "keep": 2, "min_free_gib": 0, "hour": 3, "minute": 0}))

                def run(dry=False):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        with self.assertRaises(SystemExit) as cm:
                            M.sched_run(dry)
                    return cm.exception.code, [json.loads(l) for l in out.getvalue().splitlines()]

                base = os.path.join(MNT, M.SCHED_DIR)
                rc, ev = run(dry=True)                                       # preview changes nothing
                self.assertEqual(rc, 0)
                self.assertEqual({e["event"] for e in ev}, {"would_create"})
                self.assertFalse(os.path.exists(base))
                for _ in range(3):                                           # keep=2: the 3rd prunes
                    rc, ev = run()
                    self.assertEqual(rc, 0, ev)
                    time.sleep(1.1)                                          # names are per-second
                for sv in ("@home", "@data"):
                    kept = sorted(os.listdir(os.path.join(base, sv)))
                    self.assertEqual(len(kept), 2, kept)
                    self.assertTrue(all(n.startswith("auto-") for n in kept))
                # a hand-made snapshot in there is never pruned (name does not match)
                sh("btrfs", "subvolume", "snapshot", "-r", os.path.join(MNT, "@home"),
                   os.path.join(base, "@home", "keep-me"))
                rc, ev = run()
                self.assertEqual(rc, 0)
                self.assertTrue(os.path.isdir(os.path.join(base, "@home", "keep-me")))
                # not enough free space: skipped, exit 1, nothing created
                wr(M.SCHED_CONF, json.dumps({"uuid": UUID, "subvols": ["@home"],
                                             "keep": 2, "min_free_gib": 100000, "hour": 3, "minute": 0}))
                n = len(os.listdir(os.path.join(base, "@home")))
                rc, ev = run()
                self.assertEqual(rc, 1)
                self.assertIn("skip", {e["event"] for e in ev})
                self.assertEqual(len(os.listdir(os.path.join(base, "@home"))), n)
            finally:
                M.SCHED_CONF = old_conf

    def test_99_nothing_left_behind(self):
        self.assertEqual(set(glob.glob(TMP_PAT)) - BASELINE, set(), "leaked temp dirs")
        mounts = sh("findmnt", "-rn", "-o", "TARGET").stdout
        self.assertNotIn("btrfs-space-", mounts, "stale helper mount")


if __name__ == "__main__":
    unittest.main()
