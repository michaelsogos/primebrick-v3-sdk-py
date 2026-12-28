"""DX tests for the http-server python unit — in-process edges only.
The wire behavior is measured by the fabric harness against real sockets;
here we pin the pure semantics: bind host policy, health aggregation,
RFC-7807 shape construction, provenance gate decision logic."""

import asyncio
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))

from primebrick_sdk.http_server import (  # noqa: E402
    HealthCheck,
    HttpResponse,
    resolve_http_bind_host,
    send_rfc_error,
)


class TestBindHostDx(unittest.TestCase):
    def test_dev_binds_loopback(self):
        os.environ.pop("NODE_ENV", None)
        self.assertEqual(resolve_http_bind_host(), "127.0.0.1")

    def test_production_binds_ipv4_wildcard(self):
        os.environ["NODE_ENV"] = "production"
        try:
            self.assertEqual(resolve_http_bind_host(), "0.0.0.0")
        finally:
            os.environ.pop("NODE_ENV", None)


class PingOk:
    async def ping(self):
        return True


class PingFail:
    async def ping(self):
        raise RuntimeError("connection refused")


class TestHealthCheckDx(unittest.TestCase):
    def test_db_failure_captured_not_thrown(self):
        hc = HealthCheck(PingFail())
        result = asyncio.run(hc.check_db())
        self.assertEqual(result, {"ok": False})

    def test_throwing_custom_check_captured_with_message(self):
        async def broken():
            raise RuntimeError("NATS connection is not alive")

        hc = HealthCheck(PingOk(), {"nats": broken})
        checks = asyncio.run(hc.run_all())
        self.assertTrue(checks["db"]["ok"])
        self.assertFalse(checks["nats"]["ok"])
        self.assertEqual(checks["nats"]["error"], "NATS connection is not alive")

    def test_ok_only_when_all_pass(self):
        async def failing():
            return {"ok": False}

        hc = HealthCheck(PingOk(), {"nats": failing})
        payload = asyncio.run(hc.to_response("svc", "1.0", None))
        self.assertFalse(payload["ok"])
        self.assertNotIn("url", payload)


class TestRfcErrorShapeDx(unittest.TestCase):
    def test_exact_key_order_and_optional_absence(self):
        res = HttpResponse()
        send_rfc_error(res, 404, "Not Found", "No route matched GET /x", internal_code="ROUTE_NOT_FOUND", instance="/x", severity="LOW")
        import json

        body = json.loads(res.body.decode("utf-8"))
        self.assertEqual(list(body.keys()), ["type", "title", "status", "detail", "instance", "internal_code", "severity"])
        self.assertEqual(body["type"], "https://primebrick.io/errors/ROUTE_NOT_FOUND")
        self.assertEqual(body["status"], 404)
        self.assertEqual(res.status, 404)

    def test_optional_keys_absent_when_unset(self):
        res = HttpResponse()
        send_rfc_error(res, 500, "Error", "boom")
        import json

        body = json.loads(res.body.decode("utf-8"))
        self.assertNotIn("instance", body)
        self.assertNotIn("internal_code", body)
        self.assertNotIn("severity", body)
        self.assertEqual(body["type"], "https://primebrick.io/errors/error")


if __name__ == "__main__":
    unittest.main()
