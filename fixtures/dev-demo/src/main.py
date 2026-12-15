"""dev-demo fixture service — minimal HTTP service proving the dev-stack
python lifecycle: watch-and-restart, colored boot logs, canonical log file.
NOT a microservice boot (no PG/NATS) — the watcher lifecycle is the surface
under test; boot orchestration conformance lives in fabric-spec."""
import os
import sys
from pathlib import Path

for src in (Path(__file__).resolve().parents[3] / "src",):
    sys.path.insert(0, str(src))

from primebrick_sdk.logger import logger  # noqa: E402

RESPONSE_VERSION = "v1"


def main() -> None:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 — stdlib handler contract
            if self.path == "/ping":
                body = f'{{"pong":"{RESPONSE_VERSION}"}}'.encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args) -> None:
            pass

    # BIND_HOST is docker-level configuration (dev-container doctrine): the
    # host default stays loopback-only; inside a container publishing can
    # never reach a loopback-bound server, so the container sets 0.0.0.0 —
    # env at runtime, never a project-file fork.
    bind = os.environ.get("BIND_HOST", "127.0.0.1")
    logger.info("Starting py-dev-demo microservice...", {"tags": ["core"]})
    server = ThreadingHTTPServer((bind, 3019), Handler)
    logger.done(f"Listening on http://{bind}:3019", {"tags": ["core"]})
    server.serve_forever()


if __name__ == "__main__":
    main()
