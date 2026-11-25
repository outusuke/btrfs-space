"""Tests for btrfs-space.py. Stdlib unittest, no root, no btrfs, no GTK needed.

    python3 -m unittest discover -s tests -v
    BTRFS_SPACE_FILE=/tmp/old.py python3 -m unittest discover -s tests -v   # test another copy

The file is loaded by path (not imported by name), so the same tests run on the
pre-split file and on the built one.
"""
import contextlib, importlib.util, io, json, os, shutil, subprocess, sys, tempfile, unittest
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET = os.environ.get("BTRFS_SPACE_FILE") or os.path.join(HERE, "..", "btrfs-space.py")
UUID = "0123abcd-4567-89ef-0123-456789abcdef"


def load(path):
    spec = importlib.util.spec_from_file_location("btrfs_space_under_test", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)   # __name__ != "__main__", so the dispatcher does not run
    return m


M = load(TARGET)


def rd(path):
    with open(path) as f:
        return f.read()


def wr(path, text):
    with open(path, "w") as f:
        f.write(text)


def exits(fn, *a, **k):
    """Run fn, return the SystemExit code/message, or None if it did not exit."""
    try:
        fn(*a, **k)
    except SystemExit as e:
        return e.code if e.code is not None else 0
    return None


class Validators(unittest.TestCase):
    def test_check_uuid(self):
        self.assertIsNone(exits(M.check_uuid, UUID))
        for bad in ("", "xyz", "x", "g", "0123x", UUID + "\n", "a b", UUID + ";rm", "../x"):
            self.assertEqual(exits(M.check_uuid, bad), "bad uuid", bad)

    def test_check_rel(self):
        for ok in ("a", "a/b", "@home/x.y", ""):
            self.assertIsNone(exits(M.check_rel, ok), ok)
        for bad in ("/abs", "a/../b", "..", "a,b", "x/.."):
            self.assertEqual(exits(M.check_rel, bad), "bad path", bad)

    def test_inside(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "sub"))
            os.symlink("/", os.path.join(d, "escape"))
            self.assertTrue(M.inside(d, os.path.join(d, "sub")))
            self.assertTrue(M.inside(d, d))
            self.assertFalse(M.inside(d, os.path.join(d, "escape")))
            self.assertFalse(M.inside(d, d + "-sibling"))   # prefix must not match
            self.assertFalse(M.inside(d, os.path.dirname(d)))


class Parsers(unittest.TestCase):
    def test_parse_change(self):
        p = M.parse_change
        self.assertEqual(p("*deleting   dir/new.txt\n", ""), {"k": "add", "p": "dir/new.txt"})
        self.assertEqual(p(">f.st...... a.txt\n", "sub"), {"k": "mod", "p": "sub/a.txt"})
        self.assertEqual(p(">f+++++++++ gone.txt\n", ""), {"k": "del", "p": "gone.txt"})
        self.assertEqual(p("cL+++++++++ ln -> target\n", ""), {"k": "del", "p": "ln"})
        self.assertIsNone(p("cd+++++++++ somedir/\n", ""))      # directories ignored
        self.assertIsNone(p(".f...p..... a.txt\n", ""))         # not a content change
        self.assertIsNone(p("*deleting   somedir/\n", ""))
        self.assertIsNone(p("garbage\n", ""))

    def test_is_hidden(self):
        h = M.is_hidden
        for p in (".bashrc", "a/.cache/x", ".config/a/b", "a/b/.hidden"):
            self.assertTrue(h(p), p)
        for p in ("a.txt", "dir/file.tar.gz", "a/b./c", "", "dir/sub.d/x"):
            self.assertFalse(h(p), p)

    def test_hidden_sorts_last(self):
        rows = [(900, ".cache", {}), (5, "docs", {}), (50, "a/.config", {}), (7, "src", {})]
        self.assertEqual([r[1] for r in M.order_folders(rows)],
                         ["src", "docs", ".cache", "a/.config"])
        ch = [{"k": "mod", "p": p} for p in (".bashrc", "a.txt", "x/.cache/y", "b/c.txt")]
        self.assertEqual([c["p"] for c in M.order_changes(ch)],
                         ["a.txt", "b/c.txt", ".bashrc", "x/.cache/y"])

    def test_sort_modes(self):
        ch = [{"k": "del", "p": "b.txt", "s": 5}, {"k": "add", "p": "c.txt", "s": 900},
              {"k": "mod", "p": "a.txt"}, {"k": "mod", "p": ".z", "s": 99999}]
        o = lambda m: [c["p"] for c in M.order_changes(ch, m)]
        self.assertEqual(o("default"), ["b.txt", "c.txt", "a.txt", ".z"])
        self.assertEqual(o("name"), ["a.txt", "b.txt", "c.txt", ".z"])
        self.assertEqual(o("size"), ["c.txt", "b.txt", "a.txt", ".z"])  # unknown size last
        self.assertEqual(o("kind"), ["c.txt", "a.txt", "b.txt", ".z"])  # hidden always last
        rows = [(9, "zeta", {}), (1, "alpha", {})]
        self.assertEqual([r[1] for r in M.order_folders(rows, "name")], ["alpha", "zeta"])

    def test_diff_tally(self):
        t = M.new_tally()
        for p, k in (("tecno/a/x", "mod"), ("tecno/a/y", "add"), ("tecno/b/c/d/z", "mod"),
                     ("tecno/top.txt", "del"), ("rootfile", "mod")):
            M.tally_add(t, p, k)
        subs, files = M.tally_view(t, "")
        self.assertEqual((sorted(s for s, _ in subs), files), (["tecno"], 1))
        subs, files = M.tally_view(t, "tecno")
        self.assertEqual((sorted(s for s, _ in subs), files), (["tecno/a", "tecno/b"], 1))
        self.assertEqual(dict(subs)["tecno/a"], {"add": 1, "mod": 1, "del": 0})
        self.assertEqual(M.tally_view(t, "tecno", "del")[1], 1)
        self.assertEqual(M.tally_view(t, "tecno", "add")[0][0][0], "tecno/a")
        self.assertEqual(len(M.tally_view(t, "tecno", "add")[0]), 1)

    def test_diff_tally_descend(self):
        t = M.new_tally()
        for p in ("tecno/a/x", "tecno/b/c/d/z"):
            M.tally_add(t, p, "mod")
        self.assertEqual(M.tally_descend(t, ""), "tecno")            # single chain skipped
        self.assertEqual(M.tally_descend(t, "tecno/b"), "tecno/b/c/d")
        self.assertEqual(M.tally_descend(t, "tecno", "del"), "tecno")  # nothing of that kind
        t2 = M.new_tally()
        M.tally_add(t2, "only/file", "add")
        self.assertEqual(M.tally_descend(t2, ""), "only")            # stops at a folder holding files
        M.tally_add(t2, "toplevel", "add")
        self.assertEqual(M.tally_descend(t2, ""), "")                # files at the top: stay

    def test_parse_devstats(self):
        out = "[/dev/sda].write_io_errs    0\n[/dev/sda].corruption_errs  3\nnoise\n"
        self.assertEqual(M.parse_devstats(out),
                         {"/dev/sda": {"write_io_errs": 0, "corruption_errs": 3}})

    def test_parse_scrub(self):
        out = "UUID:             x\nStatus:           running\nData_extents_scrubbed: 12\n"
        kv = M.parse_scrub(out)
        self.assertEqual(kv["status"], "running")
        self.assertEqual(kv["data_extents_scrubbed"], "12")

    def test_parse_balance(self):
        self.assertEqual(M.parse_balance("No balance found on '/'"), {"state": "idle"})
        self.assertEqual(M.parse_balance("Balance on '/' is running\n3 out of about 10 chunks balanced"),
                         {"state": "running", "done": 3, "total": 10})
        self.assertEqual(M.parse_balance("Balance on '/' is paused")["state"], "paused")
        self.assertEqual(M.parse_balance("is running, cancel requested")["state"], "cancelling")


class ConfigValidation(unittest.TestCase):
    def sched(self, **o):
        c = {"subvols": ["@", "@home"], "keep": 7, "min_free_gib": 10, "hour": 3, "minute": 30}
        c.update(o)
        return c

    def test_sched_conf_ok(self):
        r = M.sched_conf(UUID, self.sched())
        self.assertEqual(r["subvols"], ["@", "@home"])
        self.assertEqual(r["uuid"], UUID)

    def test_sched_conf_rejects(self):
        bad = [self.sched(subvols=[]), self.sched(subvols=["a/b"]), self.sched(subvols=[".."]),
               self.sched(subvols=[M.SCHED_DIR]), self.sched(subvols=["a", "a"]),
               self.sched(subvols=["x\n"]), self.sched(subvols=["s"] * 9),
               self.sched(keep=0), self.sched(keep=366), self.sched(keep=True),
               self.sched(hour=24), self.sched(minute=60), self.sched(min_free_gib=-1),
               self.sched(keep="7")]
        for c in bad:
            self.assertEqual(exits(M.sched_conf, UUID, c), "bad schedule", c)
        self.assertEqual(exits(M.sched_conf, "nope", self.sched()), "bad uuid")

    def bk(self, **o):
        c = {"subvols": ["@"], "dest_uuid": "11111111-2222-3333-4444-555555555555",
             "dest_dir": "backups", "snap_days": 7, "keep_days": 30}
        c.update(o)
        return c

    def test_bk_conf_ok_and_defaults(self):
        r = M.bk_conf(UUID, self.bk())
        self.assertEqual((r["auto"], r["hour"], r["minute"]), (False, 3, 30))

    def test_bk_conf_rejects(self):
        bad = [self.bk(dest_uuid=UUID), self.bk(dest_uuid=UUID.upper()),
               self.bk(dest_dir="a/b"), self.bk(dest_dir=".."), self.bk(dest_dir="x\n"),
               self.bk(subvols=[M.BK_SNAPDIR]), self.bk(subvols=["a b"]),
               self.bk(snap_days=0), self.bk(keep_days=3651), self.bk(auto="yes"),
               self.bk(hour=99)]
        for c in bad:
            self.assertIsNotNone(exits(M.bk_conf, UUID, c), c)

    def test_bk_text(self):
        t = M.bk_text(M.bk_conf(UUID, self.bk()))
        self.assertIn(f"volume {M.BK_SRC}", t)
        self.assertIn("  subvolume @", t)
        self.assertIn(f"target send-receive {M.BK_DST}/backups", t)
        self.assertTrue(t.endswith("\n"))


class MaintenanceConfig(unittest.TestCase):
    def test_bm_edit_replaces_last_and_appends(self):
        text = 'A=1\nBTRFS_SCRUB_PERIOD="none"\nBTRFS_SCRUB_PERIOD="weekly"\n'
        out = M.bm_edit(text, {"BTRFS_SCRUB_PERIOD": "monthly",
                               "BTRFS_TRIM_PERIOD": "daily"})
        self.assertEqual(out.split("\n"),
                         ['A=1', 'BTRFS_SCRUB_PERIOD="none"', 'BTRFS_SCRUB_PERIOD="monthly"',
                          'BTRFS_TRIM_PERIOD="daily"', ''])

    def test_bm_edit_leaves_unusual_lines(self):
        text = 'BTRFS_SCRUB_PERIOD=$(evil)\n'      # not matched by BM_LINE: kept, key appended
        out = M.bm_edit(text, {"BTRFS_SCRUB_PERIOD": "weekly"})
        self.assertIn("$(evil)", out)
        self.assertIn('BTRFS_SCRUB_PERIOD="weekly"', out)

    def test_bm_check_rejects(self):
        for bad in ({}, [], {"scrub": {}}, {"scrub": {"period": "hourly"}},
                    {"scrub": {"period": "weekly", "x": 1}}, {"nope": {"period": "none"}},
                    {"scrub": {"mounts": ""}}, {"scrub": {"mounts": "/a b"}},
                    {"scrub": {"mounts": "/a/../b"}}, {"scrub": {"mounts": '/a"; rm'}},
                    {"scrub": {"mounts": "rel"}}, {"balance": {"period": "weekly\n"}}):
            self.assertIsNotNone(exits(M.bm_check, bad), bad)

    def test_bm_check_ok(self):
        self.assertEqual(M.bm_check({"scrub": {"period": "weekly", "mounts": "auto"}}),
                         {"BTRFS_SCRUB_PERIOD": "weekly", "BTRFS_SCRUB_MOUNTPOINTS": "auto"})

    def test_bm_eval_sources_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".conf", delete=False) as f:
            f.write('BTRFS_SCRUB_PERIOD="weekly"\nBTRFS_TRIM_PERIOD=none\n')
        try:
            got = M.bm_eval(f.name)
            self.assertEqual(got["BTRFS_SCRUB_PERIOD"], "weekly")
            self.assertEqual(got["BTRFS_TRIM_PERIOD"], "none")
            self.assertEqual(got["BTRFS_BALANCE_PERIOD"], "")
        finally:
            os.unlink(f.name)


class Filesystem(unittest.TestCase):
    def test_write_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "f")
            M.write_atomic(p, "one\n", 0o600)
            M.write_atomic(p, "two\n")
            self.assertEqual(rd(p), "two\n")
            self.assertEqual(os.stat(p).st_mode & 0o777, 0o644)
            self.assertEqual(os.listdir(d), ["f"])          # no temp files left

    def test_write_atomic_failure_cleans_up(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(Exception):
                M.write_atomic(os.path.join(d, "f"), 12345)   # not str: write() fails
            self.assertEqual(os.listdir(d), [])

    def test_open_dir_beneath_refuses_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "real"))
            os.symlink(os.path.join(d, "real"), os.path.join(d, "link"))
            with self.assertRaises(OSError):
                M.open_dir_beneath(d, ["link"])
            fd = M.open_dir_beneath(d, ["new", "deeper"])     # creates missing dirs
            os.close(fd)
            self.assertTrue(os.path.isdir(os.path.join(d, "new", "deeper")))

    def test_restore_into_copy_never_clobbers(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            os.mkdir(os.path.join(a, "d"))
            wr(os.path.join(a, "d", "f"), "snap")
            os.mkdir(os.path.join(b, "d"))
            wr(os.path.join(b, "d", "f"), "live")
            got = M.restore_into(a, b, "d/f", "copy")
            self.assertEqual(got, "d/f.restored")
            self.assertEqual(rd(os.path.join(b, "d", "f")), "live")
            self.assertEqual(rd(os.path.join(b, "d", "f.restored")), "snap")
            got = M.restore_into(a, b, "d/f", "overwrite")
            self.assertEqual(got, "d/f")
            self.assertEqual(rd(os.path.join(b, "d", "f")), "snap")

    def test_restore_into_creates_parents_and_rejects_bad_names(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            os.makedirs(os.path.join(a, "x", "y"))
            wr(os.path.join(a, "x", "y", "f"), "s")
            self.assertEqual(M.restore_into(a, b, "x/y/f", "copy"), "x/y/f")
            self.assertEqual(exits(M.restore_into, a, b, "x/..", "copy"), "bad path")
            self.assertEqual(exits(M.restore_into, a, b, "x/", "copy"), "bad path")

    def test_restore_into_blocks_symlinked_snapshot_dir(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b, \
                tempfile.TemporaryDirectory() as outside:
            wr(os.path.join(outside, "f"), "secret")
            os.symlink(outside, os.path.join(a, "esc"))
            self.assertEqual(exits(M.restore_into, a, b, "esc/f", "copy"),
                             "path escapes subvolume")

    def test_export_file(self):
        with tempfile.TemporaryDirectory() as a:
            os.makedirs(os.path.join(a, "d"))
            wr(os.path.join(a, "d", "f.txt"), "old")
            os.symlink("/etc/passwd", os.path.join(a, "d", "ln"))
            d, p = M.export_file(a, "d/f.txt", os.getuid())
            try:
                self.assertEqual(rd(p), "old")
                self.assertEqual(os.path.basename(p), "f.txt")
                self.assertTrue(d.startswith("/var/tmp/btrfs-space-view-"))
            finally:
                shutil.rmtree(d)
            self.assertIn("regular", exits(M.export_file, a, "d/ln", 0))
            self.assertIn("regular", exits(M.export_file, a, "d", 0))
            self.assertEqual(exits(M.export_file, a, "d/none", 0), "not in this snapshot")

    def test_export_escape_and_args(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as out:
            os.symlink(out, os.path.join(a, "esc"))
            wr(os.path.join(out, "f"), "secret")
            self.assertEqual(exits(M.export_file, a, "esc/f", 0), "path escapes subvolume")
        self.assertEqual(exits(M.export, UUID, "s", "f", "abc"), "bad arguments")
        self.assertEqual(exits(M.export, UUID, "s", "", "1000"), "bad arguments")
        self.assertEqual(exits(M.export, UUID, "s", "../f", "1000"), "bad path")

    def test_live_file_path(self):
        u = "abcd-1234"
        mounts = [{"target": "/", "uuid": u, "fsroot": "/@"},
                  {"target": "/home", "uuid": u, "fsroot": "/@home"},
                  {"target": "/mnt/x", "uuid": "other", "fsroot": "/@home"}]
        f = M.live_file_path
        self.assertEqual(f("@home", "a/b.txt", u, mounts), "/home/a/b.txt")
        self.assertEqual(f("@", "etc/fstab", u, mounts), "/etc/fstab")
        self.assertEqual(f("@/var/lib", "x", u, mounts), "/var/lib/x")   # inside a mounted parent
        self.assertIsNone(f("@data", "x", u, mounts))                     # not mounted
        self.assertIsNone(f("@home", "x", u, []))

    def test_restore_argument_checks(self):
        self.assertEqual(exits(M.restore, UUID, "s", "l", "f", "bogus"), "bad arguments")
        self.assertEqual(exits(M.restore, UUID, "s", "l", "", "copy"), "bad arguments")
        self.assertEqual(exits(M.restore, UUID, "s", "l", "../f", "copy"), "bad path")


class DesktopEntry(unittest.TestCase):
    def test_add_remove(self):
        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.dict(os.environ, {"XDG_DATA_HOME": d}):
            p = os.path.join(d, "applications", M.APP_ID + ".desktop")
            self.assertEqual(M.desktop_entry_path(), p)
            self.assertFalse(M.desktop_entry_installed())
            M.add_desktop_entry()
            self.assertTrue(M.desktop_entry_installed())
            t = rd(p)
            self.assertTrue(t.startswith("[Desktop Entry]\n"))
            self.assertIn("Type=Application", t)
            cp = os.path.join(d, "btrfs-space", "btrfs-space.py")
            self.assertEqual(M.user_copy_path(), cp)
            self.assertIn(f'Exec="{M.PY}" "{cp}"', t)   # runs the copy, not the original
            self.assertEqual(rd(cp), rd(TARGET))
            self.assertTrue(os.access(cp, os.X_OK))
            M.add_desktop_entry()      # again: still fine
            M.remove_desktop_entry()
            self.assertFalse(M.desktop_entry_installed())
            self.assertFalse(os.path.exists(cp))
            self.assertTrue(os.path.exists(TARGET))
            M.remove_desktop_entry()   # nothing there: no error

    def test_exec_quoting(self):
        self.assertEqual(M._exec_arg("/a b/x.py"), '"/a b/x.py"')
        self.assertEqual(M._exec_arg('/a"b'), '"/a\\\\"b"')
        self.assertEqual(M._exec_arg("/100%"), '"/100%%"')
        self.assertEqual(M._exec_arg("/a$b"), '"/a\\\\$b"')


class SnapshotArgs(unittest.TestCase):
    def test_snap_create_rejects_before_mounting(self):
        self.assertEqual(exits(M.snap_create, UUID, "@", "@snap", "xx"), "bad arguments")
        self.assertEqual(exits(M.snap_create, UUID, "", "@snap", "ro"), "bad arguments")
        self.assertEqual(exits(M.snap_create, UUID, "../x", "d", "ro"), "bad path")

    def test_snap_delete_rejects_before_mounting(self):
        self.assertEqual(exits(M.snap_delete, UUID, "/"), "bad path")
        self.assertEqual(exits(M.snap_delete, UUID, "a/../b"), "bad path")


@unittest.skipUnless(shutil.which("rsync"), "needs rsync")
class DiffPasses(unittest.TestCase):
    def test_normal_paths_then_dot_paths_without_overlap(self):
        with tempfile.TemporaryDirectory() as t:
            a, b = os.path.join(t, "a"), os.path.join(t, "b")
            for r in (a, b):
                for d in ("doc", "x/.hid/deep", ".cache"):
                    os.makedirs(os.path.join(r, d))
                for f in ("doc/f", "x/n", "x/.hid/deep/h", ".cache/z", "x/.dot"):
                    wr(os.path.join(r, f), "1")
            wr(os.path.join(b, "doc/f2"), "new")
            wr(os.path.join(b, "x/n"), "changed")
            wr(os.path.join(b, "x/.hid/deep/h"), "changed")
            wr(os.path.join(b, ".cache/z"), "changed")
            os.remove(os.path.join(b, "x/.dot"))
            got = []
            for filt in M.DIFF_PASSES:
                out = subprocess.run(["rsync", "-8rlnix", "--delete", *filt, a + "/", b + "/"],
                                     capture_output=True, text=True).stdout
                got.append(sorted(c["p"] for c in map(lambda l: M.parse_change(l, ""),
                                                      out.splitlines()) if c))
            self.assertEqual(got, [["doc/f2", "x/n"], [".cache/z", "x/.dot", "x/.hid/deep/h"]])


class SnapBrowse(unittest.TestCase):
    def test_rejects_before_mounting(self):
        self.assertEqual(exits(M.snap_browse, UUID, "/"), "bad path")
        self.assertEqual(exits(M.snap_browse, UUID, "a/../b"), "bad path")
        self.assertEqual(exits(M.snap_browse, "nope", "a"), "bad uuid")

    def test_mounts_visible_ro_then_unmounts_on_eof(self):
        calls, runs = [], []
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as base:
            old = M.BROWSE_DIR
            M.BROWSE_DIR = base
            try:
                with unittest.mock.patch.object(M, "sh", lambda *a: calls.append(a) or ""), \
                        unittest.mock.patch.object(
                            M.subprocess, "run",
                            lambda *a, **k: runs.append(a[0]) or subprocess.CompletedProcess(a, 0)), \
                        unittest.mock.patch.object(sys, "stdin", io.StringIO("")), \
                        contextlib.redirect_stdout(out):
                    M.snap_browse(UUID, "@snaps/home 1")
                path = json.loads(out.getvalue())["path"]
                self.assertTrue(path.startswith(base + os.sep))
                self.assertFalse(os.path.exists(path))
            finally:
                M.BROWSE_DIR = old
        (m,) = calls
        self.assertEqual(m[:2], ("mount", "-o"))
        self.assertIn("ro,subvol=/@snaps/home 1,", m[2])
        self.assertEqual(runs, [["umount", path]])


class Subprocess(unittest.TestCase):
    def test_sh_and_shc(self):
        self.assertEqual(M.sh("echo", "hi"), "hi\n")
        self.assertEqual(M.shc("echo", "hi"), "hi\n")
        with self.assertRaises(subprocess.CalledProcessError):
            M.sh("false")
        with self.assertRaises(subprocess.CalledProcessError):
            M.shc("false")

    def test_shc_refuses_when_stopped(self):
        M._stop.set()
        try:
            with self.assertRaises(InterruptedError):
                M.shc("echo", "x")
        finally:
            M._stop.clear()

    def test_root_cmd(self):
        old = M.helper_ok
        try:
            M.helper_ok = lambda: True
            self.assertEqual(M.root_cmd(["--scan", UUID]),
                             ["pkexec", M.PY, M.INSTALLED, "--scan", UUID])
            M.helper_ok = lambda: False
            c = M.root_cmd(["--scan", UUID])
            self.assertEqual(c[:2], ["pkexec", M.PY])
            self.assertIn("--install-helper", c)
        finally:
            M.helper_ok = old

    def test_pkg_hint(self):
        self.assertIn("foo", M.pkg_hint("foo"))


class CommandLine(unittest.TestCase):
    """Run the file as a script (as pkexec/systemd would)."""

    def run_cli(self, *args):
        env = dict(os.environ, BTRFS_SPACE_NS="1")   # skip the unshare re-exec
        return subprocess.run([sys.executable, TARGET, *args], capture_output=True,
                              text=True, env=env, stdin=subprocess.DEVNULL, timeout=60)

    def test_argument_count_enforced(self):
        for args, n in ((["--scan"], 1), (["--diff", "a"], 4), (["--restore"], 5), (["--export"], 4), (["--quota-enable"], 1),
                        (["--sched-remove", "x"], 0), (["--serve", "x"], 0),
                        (["--bm-apply"], 1), (["--snap-create", "a"], 4)):
            r = self.run_cli(*args)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn(f"takes {n} argument(s)", r.stderr, args)

    def test_bad_uuid_via_cli(self):
        r = self.run_cli("--watch", "not-a-uuid!", "/")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bad uuid", r.stderr)

    def test_install_helper_unknown_command(self):
        # must not reach the install step for an unknown follow-up command
        src = rd(TARGET)
        self.assertIn('sys.exit(0 if not a[1:] else "bad command")', src)

    def test_serve_refuses_unlisted_command(self):
        env = dict(os.environ, BTRFS_SPACE_NS="1")
        p = subprocess.run([sys.executable, TARGET, "--serve"], capture_output=True, text=True,
                           env=env, timeout=60,
                           input='{"id": 1, "args": ["--install-helper"]}\n'
                                 '{"id": 2, "args": ["rm", "-rf", "/"]}\n'
                                 '{"id": 3, "args": []}\n')
        # (serve exits after stdin EOF plus a 2 s grace period)
        lines = [l for l in p.stdout.splitlines() if l.strip()]
        self.assertEqual(len(lines), 3, p.stderr)
        for l in lines:
            self.assertIn('"err": "refused"', l)


    def test_unknown_option_is_an_error_not_a_gui_launch(self):
        for args in (["--scna", "x"], ["--help"], ["--nope"]):
            r = self.run_cli(*args)
            self.assertNotEqual(r.returncode, 0, args)
            self.assertIn("unknown option " + args[0], r.stderr)
            self.assertIn("--scan", r.stderr)        # the usage line lists the real options

    def test_serve_allow_list_comes_from_the_dispatcher(self):
        env = dict(os.environ, BTRFS_SPACE_NS="1")
        p = subprocess.run([sys.executable, TARGET, "--serve"], capture_output=True, text=True,
                           env=env, timeout=60,
                           input='{"id": 1, "args": ["--scan", "x"]}\n'      # a real command
                                 '{"id": 2, "args": ["--serve"]}\n')         # never allowed
        done = {}
        for l in p.stdout.splitlines():
            m = json.loads(l)
            if "done" in m:
                done[m["id"]] = m
        self.assertNotEqual(done[1]["err"], "refused", p.stderr)   # it was started (and failed for other reasons)
        self.assertEqual(done[2]["err"], "refused")


class SnapshotFamily(unittest.TestCase):
    @staticmethod
    def sub(path, of, total, excl):
        return {"path": path, "snapshot_of": of, "total": total, "exclusive": excl,
                "shared": total - excl}

    def test_family_groups_source_and_snapshots_only(self):
        home = self.sub("home", None, 257, 1)
        snap = self.sub("snap/home", "home", 257, 0)
        root = self.sub("root", None, 49, 1)
        subs = [home, snap, root]
        self.assertEqual(M.snapshot_family(subs, snap), [home, snap])
        self.assertEqual(M.snapshot_family(subs, root), [root])

    def test_family_follows_chains_and_deleted_sources(self):
        a = self.sub("a", None, 10, 1)
        b = self.sub("b", "a", 10, 1)
        c = self.sub("c", "b", 10, 1)
        orphan = self.sub("o", None, 5, 1)
        orphan["is_snap"] = True
        self.assertEqual(M.snapshot_family([a, b, c, orphan], c), [a, b, c])
        self.assertEqual(M.snapshot_family([a, b, c, orphan], orphan), [orphan])

    def test_family_frees_adds_what_members_only_share(self):
        home = self.sub("home", None, 257000, 335)
        snap = self.sub("snap/home", "home", 256800, 144)
        got = M.family_frees([home, snap])
        self.assertEqual(got, 335 + 144 + 256665)  # exclusives + biggest shared
        self.assertLessEqual(got, home["total"] + snap["total"])

    def test_family_frees_unknown_cases(self):
        a = self.sub("a", None, 10, 1)
        self.assertIsNone(M.family_frees([a]))
        b = self.sub("b", "a", 10, 1)
        del b["exclusive"]
        self.assertIsNone(M.family_frees([a, b]))
        b["failed"] = True
        b["exclusive"] = 0
        self.assertIsNone(M.family_frees([a, b]))


class ChangeSize(unittest.TestCase):
    def test_change_size_reads_live_or_snapshot(self):
        with tempfile.TemporaryDirectory() as snap, tempfile.TemporaryDirectory() as live:
            wr(os.path.join(snap, "old.txt"), "12345")
            wr(os.path.join(snap, "both.txt"), "1")
            wr(os.path.join(live, "both.txt"), "123")
            wr(os.path.join(live, "new.txt"), "1234567")
            size = lambda k, p: M.change_size(snap, live, {"k": k, "p": p})
            self.assertEqual(size("del", "old.txt"), 5)   # only in the snapshot
            self.assertEqual(size("mod", "both.txt"), 3)  # the live size
            self.assertEqual(size("add", "new.txt"), 7)
            self.assertIsNone(size("add", "gone.txt"))

    def test_change_size_does_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as snap, tempfile.TemporaryDirectory() as live:
            wr(os.path.join(live, "big"), "x" * 1000)
            os.symlink("big", os.path.join(live, "link"))
            self.assertEqual(M.change_size(snap, live, {"k": "mod", "p": "link"}), len("big"))


class Source(unittest.TestCase):
    def test_py_is_not_user_interpreter_when_system_python_exists(self):
        if os.access("/usr/bin/python3", os.X_OK):
            self.assertEqual(M.PY, "/usr/bin/python3")

    def test_single_file_has_shebang_and_docstring(self):
        src = rd(TARGET)
        self.assertTrue(src.startswith("#!/usr/bin/env python3\n"))
        self.assertIn("Btrfs space explainer", src.split("\n", 3)[1])


class Regressions(unittest.TestCase):
    def test_non_utf8_output_does_not_crash_sh_or_shc(self):
        # a subvolume or file name that is not UTF-8 must not kill a reader with UnicodeDecodeError
        self.assertEqual(M.sh("printf", "a\\377b"), "a\ufffdb")
        self.assertEqual(M.shc("printf", "a\\377b"), "a\ufffdb")

    """Bugs found in review; each fails on the previous version."""

    @contextlib.contextmanager
    def patched(self, **attrs):
        old = {k: getattr(M, k) for k in attrs}
        for k, v in attrs.items():
            setattr(M, k, v)
        try:
            yield
        finally:
            for k, v in old.items():
                setattr(M, k, v)

    def test_failed_mount_leaves_no_temp_dir(self):
        import glob
        pat = os.path.join(tempfile.gettempdir(), "btrfs-space-*")
        before = set(glob.glob(pat))

        def bad_mount(*a):
            raise subprocess.CalledProcessError(32, a, "", "mount failed")
        with self.patched(sh=bad_mount):
            for cm in (lambda: M.mounted(UUID, "x"), lambda: M.top(UUID)):
                with self.assertRaises(subprocess.CalledProcessError):
                    with cm():
                        pass
        self.assertEqual(set(glob.glob(pat)) - before, set())

    def test_busy_unmount_does_not_mask_the_real_error(self):
        calls = []
        with self.patched(sh=lambda *a: calls.append(a) or "",
                          subprocess=type("S", (), {"run": staticmethod(lambda *a, **k: None)})):
            with self.assertRaises(ValueError):
                with M.top(UUID):          # dir stays (umount did nothing) -> rmdir would work
                    raise ValueError("the real error")

    def test_bk_conf_rejects_non_string_dest_cleanly(self):
        for bad in (5, ["x"], True):
            c = {"subvols": ["@"], "dest_uuid": bad, "dest_dir": "d", "snap_days": 1, "keep_days": 1}
            self.assertIn("bad backup settings", exits(M.bk_conf, UUID, c))

    def test_sched_install_failure_restores_previous_schedule(self):
        import types
        conf = {"subvols": ["@"], "keep": 3, "min_free_gib": 1, "hour": 2, "minute": 5}
        with tempfile.TemporaryDirectory() as d:
            sc, ud = os.path.join(d, "schedule.json"), os.path.join(d, "units")
            os.makedirs(ud)
            fails = []

            def fake_sh(*a):
                if a[:2] == ("systemctl", "enable") and fails:
                    raise subprocess.CalledProcessError(1, a, "", "boom")
                return ""
            stub = types.SimpleNamespace(run=lambda *a, **k: None,
                                         CalledProcessError=subprocess.CalledProcessError)
            with self.patched(SCHED_CONF=sc, UNIT_DIR=ud, sh=fake_sh, subprocess=stub,
                              install_helper=lambda: None):
                with contextlib.redirect_stdout(io.StringIO()):
                    M.sched_install(UUID, json.dumps(conf))    # first install works
                files = {n: rd(os.path.join(ud, n)) for n in os.listdir(ud)}
                good = rd(sc)
                fails.append(1)
                self.assertIn("install failed",
                              exits(M.sched_install, UUID, json.dumps(dict(conf, hour=9))))
                self.assertEqual(rd(sc), good)                  # old schedule is back
                self.assertEqual({n: rd(os.path.join(ud, n)) for n in os.listdir(ud)}, files)

    def test_sched_install_first_failure_leaves_nothing(self):
        import types
        conf = {"subvols": ["@"], "keep": 3, "min_free_gib": 1, "hour": 2, "minute": 5}
        with tempfile.TemporaryDirectory() as d:
            sc, ud = os.path.join(d, "schedule.json"), os.path.join(d, "units")
            os.makedirs(ud)

            def fake_sh(*a):
                if a[:2] == ("systemctl", "enable"):
                    raise subprocess.CalledProcessError(1, a, "", "boom")
                return ""
            stub = types.SimpleNamespace(run=lambda *a, **k: None,
                                         CalledProcessError=subprocess.CalledProcessError)
            with self.patched(SCHED_CONF=sc, UNIT_DIR=ud, sh=fake_sh, subprocess=stub,
                              install_helper=lambda: None):
                self.assertIn("install failed", exits(M.sched_install, UUID, json.dumps(conf)))
            self.assertFalse(os.path.exists(sc))
            self.assertEqual(os.listdir(ud), [])

    def test_saved_schedule_and_backup_loaders_never_raise(self):
        good_s = {"uuid": UUID, "subvols": ["@home"], "keep": 3, "min_free_gib": 1, "hour": 2, "minute": 5}
        good_b = {"uuid": UUID, "subvols": ["@home"], "dest_uuid": "", "dest_dir": "d",
                  "snap_days": 1, "keep_days": 1}
        with tempfile.TemporaryDirectory() as d:
            sp, bp = os.path.join(d, "s.json"), os.path.join(d, "b.json")
            with self.patched(SCHED_CONF=sp, BK_JSON=bp):
                self.assertIsNone(M.sched_saved())                  # missing file
                self.assertIsNone(M.bk_saved())
                for text in ("not json", "[]", "{}", json.dumps({"uuid": UUID}),
                             json.dumps(dict(good_s, keep="3"))):    # corrupt / incomplete
                    wr(sp, text)
                    wr(bp, text)
                    self.assertIsNone(M.sched_saved(), text)
                    self.assertIsNone(M.bk_saved(), text)
                wr(sp, json.dumps(good_s))
                wr(bp, json.dumps(good_b))
                self.assertEqual(M.sched_saved()["uuid"], UUID)
                self.assertEqual(M.sched_saved()["subvols"], ["@home"])
                self.assertEqual(M.bk_saved()["dest_dir"], "d")

    def test_restrict_filesystems_guard_rail(self):
        fs = {"u1": ["/mnt/a"], "u2": ["/mnt/b", "/mnt/b2"], "u3": ["/", "/home"]}
        self.assertEqual(M.restrict_filesystems(fs, ""), fs)                     # no guard: all
        self.assertEqual(set(M.restrict_filesystems(fs, "/mnt/a")), {"u1"})
        self.assertEqual(set(M.restrict_filesystems(fs, "/mnt/a, /mnt/b2")), {"u1", "u2"})
        self.assertEqual(M.restrict_filesystems(fs, "/mnt/nothing"), {})          # fail closed
        self.assertEqual(M.restrict_filesystems(fs, "/mnt"), {})                  # exact mount points only
        self.assertEqual(set(M.restrict_filesystems(fs, "/mnt/a/")), {"u1"})      # trailing slash ok


class ScanCache(unittest.TestCase):
    """scan(): reuse the last complete scan only when nothing changed; otherwise show it as cached."""

    LIST = ("ID 256 gen {g1} top level 5 parent_uuid - uuid aaaa path @\n"
            "ID 257 gen 10 top level 5 parent_uuid aaaa uuid bbbb path @snap\n")

    def run_scan(self, g1, du_calls):
        out = []
        def fake_sh(*c):
            if c[1] == "filesystem":
                return "Device size: 100\nDevice unallocated: 10\n  Used: 50\nFree (estimated): 50\n"
            if c[1] == "subvolume":
                return self.LIST.format(g1=g1)
            raise subprocess.CalledProcessError(1, c)  # no qgroups
        def fake_shc(*c):
            du_calls.append(c[-1])
            return "Total Exclusive Set shared Filename\n" + ("300 100 200 x" if c[-1].endswith("@")
                                                               else "300 50 250 y") + "\n"
        saved = {n: getattr(M, n) for n in ("sh", "shc", "mount_tmp", "unmount_tmp", "stop_on_eof")}
        M.sh, M.shc = fake_sh, fake_shc
        M.mount_tmp = lambda *a: "/mnt/fake"
        M.unmount_tmp = lambda *a: None
        M.stop_on_eof = lambda: None
        try:
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                M.scan(UUID)
        finally:
            for n, f in saved.items():
                setattr(M, n, f)
        return [json.loads(l) for l in buf.getvalue().splitlines() if l]

    def test_cache(self):
        with tempfile.TemporaryDirectory() as d:
            M.CACHE_DIR = d
            calls = []
            first = self.run_scan(5, calls)
            self.assertEqual(len(calls), 2)
            self.assertFalse(any(e.get("cached") for e in first))
            calls.clear()  # nothing changed anywhere: no du at all, same numbers, not "cached"
            again = self.run_scan(5, calls)
            self.assertEqual(calls, [])
            sz = lambda ev: {e["id"]: e["exclusive"] for e in ev if e["type"] == "size"}
            self.assertEqual(sz(again), sz(first))
            self.assertFalse(any(e.get("cached") for e in again))
            changed = self.run_scan(6, calls)  # live subvolume changed: cached first, then measured
            self.assertEqual(len(calls), 2)
            sizes = [e for e in changed if e["type"] == "size"]
            self.assertEqual([bool(e.get("cached")) for e in sizes], [True, True, False, False])
            self.assertEqual(sz(changed), sz(first))


if __name__ == "__main__":
    unittest.main()
