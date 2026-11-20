#!/usr/bin/env python3
"""Concatenate src/NN_*.py back into the single installable file btrfs-space.py.

    python3 build.py           write btrfs-space.py
    python3 build.py --check   exit 1 if btrfs-space.py is not what the fragments build

Layer rule: fragments are numbered; a fragment may only use top-level names defined in
itself or in LOWER-numbered fragments. The build fails otherwise. (Name-based AST check:
a local variable that shadows a higher-layer top-level name is a false positive; rename
the local.) Names reached only through strings, e.g. globals().get("cmds"), are invisible
to this check.
"""
import ast, os, re, sys

ROOT = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(ROOT, "src")
OUT = os.path.join(ROOT, "btrfs-space.py")
HEADER = re.compile(r"# (FRAGMENT of btrfs-space\.py|Layer \d+\.).*\n")


def toplevel_names(tree):
    out = set()
    for n in tree.body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            tg = n.targets if isinstance(n, ast.Assign) else [n.target]
            for t in tg:
                out.update(x.id for x in ast.walk(t) if isinstance(x, ast.Name))
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out.update((a.asname or a.name).split(".")[0] for a in n.names)
    return out


def main():
    files = sorted(f for f in os.listdir(SRC) if re.fullmatch(r"\d\d_.*\.py", f))
    texts = [open(os.path.join(SRC, f), encoding="utf-8").read() for f in files]
    trees = [ast.parse(t, f) for t, f in zip(texts, files)]
    defs = [toplevel_names(t) for t in trees]

    errors = []
    for i, tree in enumerate(trees):
        higher = set().union(*defs[i + 1:]) - set().union(*defs[:i + 1])
        for x in ast.walk(tree):
            if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Load) and x.id in higher:
                where = next(files[j] for j in range(i + 1, len(files)) if x.id in defs[j])
                errors.append(f"{files[i]}:{x.lineno}: uses '{x.id}' defined in higher layer {where}")
    if errors:
        sys.exit("layer rule violated:\n  " + "\n  ".join(sorted(set(errors))))

    parts = [HEADER.sub("", t).strip("\n") for t in texts]
    built = "\n\n\n".join(parts) + "\n"
    ast.parse(built)
    if "--check" in sys.argv:
        cur = open(OUT, encoding="utf-8").read() if os.path.exists(OUT) else None
        if cur != built:
            sys.exit("btrfs-space.py is out of date: run python3 build.py")
        print("ok: btrfs-space.py matches src/")
        return
    mode = os.stat(OUT).st_mode & 0o7777 if os.path.exists(OUT) else 0o644
    with open(OUT, "w", encoding="utf-8", newline="\n") as f:
        f.write(built)
    os.chmod(OUT, mode)
    print(f"wrote {OUT} ({built.count(chr(10))} lines from {len(files)} fragments)")


if __name__ == "__main__":
    main()
