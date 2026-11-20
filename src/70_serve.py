# FRAGMENT of btrfs-space.py -- edit here, then run `python3 build.py`.
# Layer 70. Lower layers never use names defined in higher layers (checked by build.py).


def serve(allowed):
    """Root session for the GUI: ONE password prompt, then many requests as JSON lines on
    stdin: {"id", "args"} starts a helper command, {"id", "stdin"} / {"id", "close"} talk to it.
    Output goes back as {"id", "o"} lines and a final {"id", "done", "err"}. Each command runs
    as its own process (so it keeps its own mount namespace and cancel-on-EOF behaviour).
    Exits after IDLE seconds with nothing running, or when the GUI goes away."""
    import time
    IDLE = 600
    allowed = set(allowed) - {"--serve", "--install-helper"}
    out_lock, kids, last = threading.Lock(), {}, [time.monotonic()]

    def emit(o):
        with out_lock:
            print(json.dumps(o), flush=True)

    def pump(rid, p):
        errs = []
        t = threading.Thread(target=lambda: errs.append(p.stderr.read()), daemon=True)
        t.start()
        for line in p.stdout:
            emit({"id": rid, "o": line})
        rc = p.wait()
        t.join()
        kids.pop(rid, None)
        last[0] = time.monotonic()
        emit({"id": rid, "done": rc, "err": errs[0] if errs else ""})

    def watchdog():
        while True:
            time.sleep(15)
            if not kids and time.monotonic() - last[0] > IDLE:
                os._exit(0)
    threading.Thread(target=watchdog, daemon=True).start()

    for line in sys.stdin:
        try:
            m = json.loads(line)
            rid = m["id"]
        except (ValueError, KeyError, TypeError):
            continue
        last[0] = time.monotonic()
        if "args" in m:
            a = m["args"]
            if not (isinstance(a, list) and a and all(isinstance(x, str) for x in a)
                    and a[0] in allowed):
                emit({"id": rid, "done": 2, "err": "refused"})
                continue
            p = subprocess.Popen([PY, INSTALLED, *a], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 errors="replace")
            kids[rid] = p
            threading.Thread(target=pump, args=(rid, p), daemon=True).start()
        else:
            p = kids.get(rid)
            try:
                if p and isinstance(m.get("stdin"), str):
                    p.stdin.write(m["stdin"])
                    p.stdin.flush()
                elif p and m.get("close"):
                    p.stdin.close()
            except (OSError, ValueError):
                pass
    for p in list(kids.values()):  # GUI gone: EOF makes each helper stop its children
        try:
            p.stdin.close()
        except (OSError, ValueError):
            pass
    time.sleep(2)
    for p in list(kids.values()):
        p.kill()
