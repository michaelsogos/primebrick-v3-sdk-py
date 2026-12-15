# Process lifecycle — python services (agent-owned)

> Audience: AI agents and developers working in this repo and in python
> brick repos. This is the python variant of the dev-server contract —
> the doctrine is identical to the TS fleet, the mechanism is python.

## What a python brick dev process is

A python microservice in development runs through **`dev_watch.py`** — the
stdlib-only watch-and-restart runner (reference copy in
`primebrick-v3-sdk-py/tools/dev_watch.py`, clone-owned copy at the brick
root). It is the python mirror of what `bun --hot` is for the TS fleet:

- polls the watched source trees every 500ms, batches changes over a 300ms
  quiet period, then tree-kills and respawns the child — edit a file, the
  service restarts within ~1s with the full boot sequence visible;
- zero dependencies (stdlib-first doctrine) — never replace it with
  watchdog or any third-party watcher;
- the child is the service entry (`python -u src/main.py` or the brick
  equivalent) — `-u` unbuffered so boot logs stream live to the canonical
  log.

## dev-stack integration

Python bricks are managed by `primebrick-workspace/scripts/dev-stack.mjs`
like every other service, with two python-specific contract points:

- the SERVICES entry carries an explicit `cmd` (default `pnpm run dev`
  applies to the TS fleet only) — for a brick it is
  `python dev_watch.py src/main.py` (or the venv-interpreter absolute
  variant when the brick pins deps);
- bricks are `optional: true` entries — bare `start` skips them, they run
  when named explicitly (`node dev-stack.mjs start <brick>`). Promoting a
  brick to the always-on set is a user decision, never an agent one.

Everything else is invariant: state file in `temp/dev/<name>.json`,
canonical log in `temp/logs/<name>.log`, idempotent start, tree-kill stop,
never duplicate, never kill user-started processes.

## Golden rules (unchanged doctrine)

1. **The agent owns the process lifecycle** — start, stop, restart are
   autonomous operations, no ask-first.
2. **A process that is provably user-started is NEVER killed** without
   explicit user permission — proven empirically, never assumed.
3. **Never duplicate, never migrate**: no second process on the same port.

## Startup output observability (MANDATORY)

Same contract as the TS fleet: the canonical log is primary evidence.
The boot of a healthy python brick shows the colored sequence —
`Starting <service> microservice...` info, `done` banners for config /
auth / shared-config, `Listening on <url>` — byte-comparable to a TS
service boot. A boot log that is bare tracebacks, or missing the done
sequence while the port claims to be up, is an anomaly to triage, never
"booting".

- inspect with `node primebrick-workspace/scripts/dev-stack.mjs logs <name>`;
- fatal output (nonzero exit, traceback at import, missing config keys) is
  a STOP anomaly — never describe it as "slow" or "maybe not ready";
- python tracebacks in the boot log are the python equivalent of
  `ELIFECYCLE` — hard failures, full stop.

## Verification fixture

`fixtures/dev-demo/` in this repo is the living proof: a minimal stdlib
service wired into dev-stack as `py-dev-demo` (port 3019, optional). The
end-user lifecycle — start, edit, auto-restart, changed HTTP response,
clean stop — was measured green on it (W20c). Use it to verify tooling
changes before touching a real brick.
