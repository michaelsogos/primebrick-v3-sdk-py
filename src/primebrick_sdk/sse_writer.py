"""SSE writer — port of primebrick-v3-sdk src/sse/sse-writer.ts.

Exact wire contract: events are `id:`/`event:`/`data:` lines blank-line
framed, comments are `: <text>` lines, data is ext-json serialized
(bigint-safe, single-line). Sends after close are no-ops; close is
idempotent. The router wraps this writer lazily — writeHead(200,
SSE_HEADERS) fires on the FIRST send/close, never at construction."""

from typing import Any

from primebrick_core.ext_json import dumps as ext_json_dumps

from .http_server import HttpResponse

SSE_HEADERS: dict[str, str] = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-cache, no-transform",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "X-Content-Type-Options": "nosniff",
}


class SseWriter:
    def __init__(self, res: HttpResponse) -> None:
        res.write_head(200, SSE_HEADERS)
        self._res = res
        self._closed = False

    def send(self, event: dict[str, Any]) -> None:
        if self._closed:
            return
        chunk = ""
        if event.get("id"):
            chunk += f"id: {event['id']}\n"
        if event.get("event"):
            chunk += f"event: {event['event']}\n"
        chunk += f"data: {ext_json_dumps(event.get('data'))}\n\n"
        self._res.write(chunk)

    def comment(self, text: str) -> None:
        if self._closed:
            return
        self._res.write(f": {text}\n\n")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._res.end(b"")

    @property
    def closed(self) -> bool:
        return self._closed


def create_sse_writer(res: HttpResponse) -> SseWriter:
    """Eager writer — mirrors the reference: writeHead fires at construction.
    The router is the one who makes it lazy; handlers never construct this."""
    return SseWriter(res)
