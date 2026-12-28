"""DX tests for the SSE writer port — pure-boundary semantics."""
import sys
import unittest

sys.path.insert(0, "src")
sys.path.insert(0, "../primebrick-v3-core-py/src")

from primebrick_sdk.http_server import HttpResponse
from primebrick_sdk.sse_writer import SSE_HEADERS, create_sse_writer


class TestSseWriterDx(unittest.TestCase):
    def test_headers_exact_set(self):
        self.assertEqual(
            SSE_HEADERS,
            {
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def test_send_frames_id_event_data(self):
        res = HttpResponse()
        w = create_sse_writer(res)
        w.send({"id": "x:1", "event": "snapshot", "data": {"a": 1}})
        self.assertEqual(res.body.decode(), 'id: x:1\nevent: snapshot\ndata: {"a":1}\n\n')
        self.assertEqual(res.status, 200)

    def test_send_omits_missing_optional_lines(self):
        res = HttpResponse()
        w = create_sse_writer(res)
        w.send({"data": None})
        self.assertEqual(res.body.decode(), "data: null\n\n")

    def test_comment_format(self):
        res = HttpResponse()
        w = create_sse_writer(res)
        w.comment("keep-alive")
        self.assertEqual(res.body.decode(), ": keep-alive\n\n")

    def test_send_after_close_is_noop_and_close_idempotent(self):
        res = HttpResponse()
        w = create_sse_writer(res)
        w.send({"event": "a", "data": {}})
        w.close()
        self.assertTrue(w.closed)
        before = res.body
        w.send({"event": "b", "data": {}})
        w.comment("x")
        w.close()
        self.assertEqual(res.body, before)
        self.assertTrue(res.ended)

    def test_bigint_serializes_as_bare_number(self):
        res = HttpResponse()
        w = create_sse_writer(res)
        w.send({"event": "e", "data": {"big": 9007199254740993}})
        self.assertIn('"big":9007199254740993', res.body.decode())


if __name__ == "__main__":
    unittest.main()
