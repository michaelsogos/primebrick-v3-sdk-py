"""W-ERR.1 spec — dal-error wire mapping through the REAL http server.

End-user encoding: an HTTP client of a python brick must see the SAME
statuses and RFC 7807 bodies the TS reference produces — never the generic
500 the missing mapper renders today. Boots create_http_server in-process
on an ephemeral port with a route handler raising each error family, then
measures the wire bytes: status, type, title, internal_code, severity,
extra shape. The FLE_SECURED_QUERY case pins the documented parity: the
reference leaves it unmapped (upstream census gap) — it must stay 500.

Mirror receipts: sdk/src/errors/dal-error-mapper.ts (the pure function),
sdk/src/http/http-server.ts:215-260 (the boundary wiring order).
"""

import asyncio
import json
import sys
import unittest
import urllib.request
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))

from primebrick_sdk.http_server import create_http_server  # noqa: E402


class StructuralError(Exception):
    """Attribute-carrier error — the shape every dal-py error presents to
    the boundary (typed classes carry .code/.detail as plain attributes)."""

    def __init__(self, message, code=None, detail=None):
        super().__init__(message)
        if code is not None:
            self.code = code
        if detail is not None:
            self.detail = detail


class FakeDiag:
    def __init__(self, message_detail):
        self.message_detail = message_detail


class PsycopgShapeError(Exception):
    """The driver-native shape: psycopg exposes sqlstate + diag, never
    .code/.detail — the impedance seam the port must read."""

    def __init__(self, message, sqlstate, detail_json):
        super().__init__(message)
        self.sqlstate = sqlstate
        self.diag = FakeDiag(detail_json)


ERRORS = {
    # dal-py write-plane vocabulary — structural carriers of the real codes
    "validation": StructuralError('Invalid filter field "secret" — allowed: name', code="VALIDATION"),
    "not-found": StructuralError("The requested TestItemEntity could not be found", code="NOT_FOUND"),
    "err02": StructuralError("Entity TestItemEntity: update requires version", code="ERR02"),
    "err03": StructuralError("Entity TestItemEntity: record vanished", code="ERR03"),
    "err13": StructuralError('Invalid page_size "251" — maximum is 250', code="ERR13"),
    "page-out-of-range": StructuralError(
        "page 5 exceeds last_page 2",
        code="PAGE_OUT_OF_RANGE",
        detail={"page": 5, "last_page": 2, "total": 30},
    ),
    "multiple-rows": StructuralError("finder returned 2 rows", code="MULTIPLE_ROWS"),
    "unknown-column": StructuralError("add: unknown column/property bogus", code="UNKNOWN_COLUMN"),
    # err01 with bulk detail — object shape (TS DalError analog): count key present
    "err01-object-detail": StructuralError(
        "Optimistic Concurrency Violation",
        code="ERR01",
        detail={"stale": 2, "rows": [{"uuid": "u1"}], "entity": "test_item", "table": "test_items"},
    ),
    # err01 through the psycopg shape — jsonb STRING detail: count key absent
    # (the reference bigint quirk — ext-json parses integers as bigint, and
    # typeof bigint is never "number"; byte-parity frozen in the golden)
    "err01-pg-shape": PsycopgShapeError(
        "Optimistic Concurrency Violation",
        "ERR01",
        '{"stale": 2, "rows": [{"uuid": "u1"}], "entity": "test_item", "table": "test_items"}',
    ),
    # parity-pinned negatives — the reference leaves these unmapped
    "fle-secured-query": StructuralError("sort references secured column 'secret_note'", code="FLE_SECURED_QUERY"),
    "unknown-code": StructuralError("unmapped future code", code="SOME_FUTURE_CODE"),
    "plain-error": StructuralError("boom — no code at all"),
}

EXPECTATIONS = {
    "validation": (400, "/errors/validation-error", "Validation error", "VALIDATION", "MEDIUM"),
    "not-found": (404, "/errors/not-found", "Not found", "NOT_FOUND", "MEDIUM"),
    "err02": (400, "urn:primebrick:err02", "Missing version field", "ERR02", "MEDIUM"),
    "err03": (404, "urn:primebrick:err03", "Record vanished", "ERR03", "MEDIUM"),
    "err13": (422, "urn:primebrick:err13", "Page size exceeds maximum", "ERR13", "MEDIUM"),
    "page-out-of-range": (400, "/errors/validation-error", "Page out of range", "PAGE_OUT_OF_RANGE", "MEDIUM"),
    "multiple-rows": (400, "/errors/validation-error", "Validation error", "MULTIPLE_ROWS", "MEDIUM"),
    "unknown-column": (400, "/errors/validation-error", "Validation error", "UNKNOWN_COLUMN", "MEDIUM"),
    "err01-object-detail": (409, "urn:primebrick:err01", "Optimistic concurrency violation", "ERR01", "HIGH"),
    "err01-pg-shape": (409, "urn:primebrick:err01", "Optimistic concurrency violation", "ERR01", "HIGH"),
    # unmapped family — the crash-mapping fallback, parity with the reference
    "fle-secured-query": (500, None, "StructuralError", "INTERNAL_ERROR", "HIGH"),
    "unknown-code": (500, None, "StructuralError", "INTERNAL_ERROR", "HIGH"),
    "plain-error": (500, None, "StructuralError", "INTERNAL_ERROR", "HIGH"),
}


async def _handler(req, res):
    key = req.path.strip("/")
    err = ERRORS.get(key)
    if err is None:
        return False
    raise err


def _free_port():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestDalErrorWireMapping(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.loop = asyncio.new_event_loop()

        async def boot():
            return await create_http_server(port=cls.port, service_name="errspec", route_handler=_handler)

        cls.server = cls.loop.run_until_complete(boot())
        # spin the loop in a background thread so real sockets serve
        import threading

        cls._thread = threading.Thread(target=cls.loop.run_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.loop.call_soon_threadsafe(cls.loop.stop)
            cls._thread.join(timeout=3)
        except Exception:
            pass

    def hit(self, key):
        url = f"http://127.0.0.1:{self.port}/{key}"
        try:
            with urllib.request.urlopen(url, timeout=8) as res:
                return res.status, json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_wire_mapping_census(self):
        failures = []
        for key, (status, type_, title, internal_code, severity) in EXPECTATIONS.items():
            got_status, body = self.hit(key)
            facts = (
                got_status,
                body.get("type"),
                body.get("title"),
                body.get("internal_code"),
                body.get("severity"),
            )
            # type asserted only where the mapped family emits one contractually;
            # for the unmapped family any RFC 7807 fallback type passes
            if type_ is None:
                facts = (facts[0], None, facts[2], facts[3], facts[4])
            want = (status, type_, title, internal_code, severity)
            if facts != want:
                failures.append(f"{key}: want {want} got {facts}")
        self.assertEqual(failures, [], "\n".join(failures))

    def test_err01_object_detail_carries_count_key(self):
        _status, body = self.hit("err01-object-detail")
        extra = body.get("extra") or {}
        self.assertEqual(extra.get("stale"), 2)
        self.assertIn("issues", extra)

    def test_err01_pgshape_detail_drops_count_key_parity(self):
        # the reference bigint quirk byte-parity: detail arriving as a jsonb
        # string parses integers to bigint — typeof is never "number", so the
        # count key never enters extra. issues/entity/table still do.
        _status, body = self.hit("err01-pg-shape")
        extra = body.get("extra") or {}
        self.assertNotIn("stale", extra)
        self.assertIn("issues", extra)
        self.assertEqual(extra.get("entity"), "test_item")


if __name__ == "__main__":
    unittest.main()
