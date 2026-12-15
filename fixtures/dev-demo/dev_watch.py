"""dev_watch — stdlib-only watch-and-restart runner for python microservices.

The python mirror of what `bun --hot` gives the TS fleet: edit a source file,
the service restarts within ~1s with the full boot sequence visible in the
log. Zero dependencies by doctrine (sdk-py stdlib-first): polling mtime scan
of the watched trees every 500ms, 300ms quiet-period batching, tree-kill of
the child on Windows so no orphan grandchild processes survive a restart.

Usage: python dev_watch.py <entry> [--watch src] [-- <child args>...]
The child env inherits everything; PYTHONPATH is the caller's concern.
"""
import os
import signal
import subprocess
import sys
import time

POLL_INTERVAL_S = 0.5
QUIET_PERIOD_S = 0.3


def scan_mtimes(roots: list[str]) -> dict[str, float]:
    """Newest mtime per file under the roots — the change fingerprint.

    Every file type counts, not just .py: `bun --hot` (the TS reference
    watcher) reloads on any project-file change, and the brick contract
    mirrors it — a .sql patch or the db-meta manifest are boot-relevant
    exactly like sources. Noise dirs are excluded below.
    """
    out: dict[str, float] = {}
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("__pycache__", ".venv", "node_modules", ".git")]
            for fn in filenames:
                if not fn.startswith("."):
                    p = os.path.join(dirpath, fn)
                    try:
                        out[p] = os.path.getmtime(p)
                    except OSError:
                        pass
    return out


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


def main() -> int:
    args = sys.argv[1:]
    watch_roots = ["src"]
    if "--watch" in args:
        i = args.index("--watch")
        watch_roots = args[i + 1].split(os.pathsep) if i + 1 < len(args) else ["src"]
        args = args[:i] + args[i + 2:]
    if not args:
        print("usage: python dev_watch.py <entry> [args...] [--watch dir1]", file=sys.stderr)
        return 2
    child_cmd = [sys.executable, "-u", *args]

    print(f"dev-watch: starting {' '.join(child_cmd)} — watching {watch_roots}", file=sys.stderr, flush=True)
    proc = subprocess.Popen(child_cmd)
    fingerprint = scan_mtimes(watch_roots)
    dirty_at: float | None = None
    stop_requested = False

    def _on_sigterm(signum, frame):  # noqa: ARG001 — signature fixed by signal
        nonlocal stop_requested
        stop_requested = True

    # posix containers deliver SIGTERM on stop; on Windows the watcher never
    # receives it (taskkill is the kill path there) — the registration is a
    # no-op-safe best effort.
    try:
        signal.signal(signal.SIGTERM, _on_sigterm)
    except (OSError, ValueError):
        pass
    try:
        while True:
            if stop_requested:
                print("dev-watch: SIGTERM — forwarding to child for graceful shutdown", file=sys.stderr, flush=True)
                break
            time.sleep(POLL_INTERVAL_S)
            if proc.poll() is not None:
                print(f"dev-watch: child exited ({proc.returncode}) — waiting for changes to restart", file=sys.stderr, flush=True)
            current = scan_mtimes(watch_roots)
            if current != fingerprint:
                fingerprint = current
                dirty_at = time.monotonic()
            if dirty_at is not None and time.monotonic() - dirty_at >= QUIET_PERIOD_S:
                dirty_at = None
                print("dev-watch: change detected — restarting", file=sys.stderr, flush=True)
                kill_tree(proc)
                proc = subprocess.Popen(child_cmd)
    except KeyboardInterrupt:
        pass
    finally:
        kill_tree(proc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
