"""Tests for the split itself: build.py and the layer rule. Skipped when src/ is absent."""
import os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


@unittest.skipUnless(os.path.isdir(os.path.join(ROOT, "src")), "no src/ (pre-split tree)")
class Build(unittest.TestCase):
    def copy_tree(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        shutil.copy(os.path.join(ROOT, "build.py"), d)
        shutil.copytree(os.path.join(ROOT, "src"), os.path.join(d, "src"))
        shutil.copy(os.path.join(ROOT, "btrfs-space.py"), d)
        return d

    def run_build(self, d, *a):
        return subprocess.run([sys.executable, os.path.join(d, "build.py"), *a],
                              capture_output=True, text=True)

    def test_committed_file_is_up_to_date(self):
        r = self.run_build(ROOT, "--check")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_check_detects_stale_file(self):
        d = self.copy_tree()
        with open(os.path.join(d, "btrfs-space.py"), "a") as f:
            f.write("# tampered\n")
        self.assertNotEqual(self.run_build(d, "--check").returncode, 0)
        self.assertEqual(self.run_build(d).returncode, 0)
        self.assertEqual(self.run_build(d, "--check").returncode, 0)

    def test_layer_rule_rejects_upward_use(self):
        d = self.copy_tree()
        with open(os.path.join(d, "src", "00_base.py"), "a") as f:
            f.write("\n\nx = serve\n")
        r = self.run_build(d)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("layer rule violated", r.stderr)
        self.assertIn("serve", r.stderr)

    def test_downward_use_is_allowed(self):
        d = self.copy_tree()
        with open(os.path.join(d, "src", "70_serve.py"), "a") as f:
            f.write("\n\ny = sh\n")
        self.assertEqual(self.run_build(d).returncode, 0)

    def test_build_preserves_file_mode(self):
        d = self.copy_tree()
        os.chmod(os.path.join(d, "btrfs-space.py"), 0o755)
        self.assertEqual(self.run_build(d).returncode, 0)
        self.assertEqual(os.stat(os.path.join(d, "btrfs-space.py")).st_mode & 0o777, 0o755)


if __name__ == "__main__":
    unittest.main()
