#!/usr/bin/env python3
"""Prove the split was a pure move: python3 tools/verify_split.py OLD_FILE [NEW_FILE]

OLD_FILE e.g. from: git show <commit-before-split>:btrfs-space.py > /tmp/old.py
Checks: identical multiset of top-level AST nodes, no original line missing or added
(blank lines excluded), and that the new file equals what build.py produces.
"""
import ast, collections, os, subprocess, sys

here = os.path.dirname(os.path.abspath(__file__))
old_p = sys.argv[1]
new_p = sys.argv[2] if len(sys.argv) > 2 else os.path.join(here, "..", "btrfs-space.py")
old, new = open(old_p).read(), open(new_p).read()
dump = lambda s: collections.Counter(ast.dump(n) for n in ast.parse(s).body)
ok = dump(old) == dump(new)
print("top-level AST multiset identical:", ok)
lo, ln = collections.Counter(old.split("\n")), collections.Counter(new.split("\n"))
miss = {k: v - ln[k] for k, v in lo.items() if k.strip() and ln[k] < v}
extra = {k: v - lo[k] for k, v in ln.items() if k.strip() and lo[k] < v}
print("original lines missing:", miss or "none")
print("lines added:", extra or "none")
r = subprocess.run([sys.executable, os.path.join(here, "..", "build.py"), "--check"])
sys.exit(0 if ok and not miss and not extra and r.returncode == 0 else 1)
