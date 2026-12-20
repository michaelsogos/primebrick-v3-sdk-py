"""DX tests — service_registrar pure edges. The fabric-spec harness measures
wire conformance on the fixture broker; these tests pin the developer-facing
semantics in isolation: retry-until-ack, payload construction/order, licensing
conditional presence, and the sealed request/reply helper. stdlib unittest."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO.parent / "primebrick-v3-core-py" / "src"))

import primebrick_sdk.service_registrar as service_registrar  # noqa: E402
from primebrick_sdk.nats_events import MessageKeyProvider  # noqa: E402
from primebrick_sdk.service_registrar import (  # noqa: E402
    SERVICE_SUBJECTS,
    ServiceRegistrar,
    call_nats,
    decode_inbound_message,
    encode_outbound_message,
)

FIXTURE_PART_B = "FIXTURE-FAKE-parteB-service-registrar-dx"


async def make_key_provider():
    async def fixture_reader():
        return {"generation": 1, "generations": {"1": FIXTURE_PART_B}}

    provider = MessageKeyProvider(fixture_reader)
    await provider.refresh()
    return provider


class ConnectedFakeNats:
    is_connected = True

    def __init__(self):
        self.subscriptions = []
        self.callbacks = {}

    async def subscribe(self, subject, queue="", cb=None, future=None, max_msgs=0, **kwargs):
        self.subscriptions.append({"subject": subject, "queue": queue, "max_msgs": max_msgs})
        if cb is not None:
            self.callbacks[subject] = cb
        return SimpleNamespace(unsubscribe=self._unsubscribe)

    async def _unsubscribe(self):
        return None

    async def flush(self):
        return None


BASE_CONFIG = {
    "service_code": "lifecycle_spec",
    "base_url": "http://127.0.0.1:9999",
    "endpoints": {},
    "part_of": "spec",
    "service_version": "1.2.3",
    "name": "dx-service",
}


def make_registrar(config=None, health_check=None, nc=None, key_provider=None):
    return ServiceRegistrar(
        nc or ConnectedFakeNats(),
        key_provider,
        {**BASE_CONFIG, **(config or {})},
        health_check,
        pkg_name="@primebrick/dx-service",
        capabilities=None,
    )


class TestPayloadShape(unittest.TestCase):
    def test_register_payload_key_order_and_core_shape(self):
        registrar = make_registrar(
            {
                "description": "dx description",
                "author": "Primebrick",
                "github_repo_url": "https://github.com/primebrick/dx",
                "is_behind_scaler": True,
                "icon": "activity",
                "icon_type": "icon",
                "schemas": ["dx_schema", "public"],
                "licensing": {
                    "self_license": "MIT",
                    "state": "compliant",
                    "deps_total": 3,
                    "deps_violations": 0,
                    "deps_asserted": 3,
                    "obligations_count": 0,
                },
            }
        )
        payload = registrar._register_payload({"http_healthy": True, "checks": {"probe": {"ok": True}}})
        self.assertEqual(
            list(payload.keys()),
            [
                "code", "base_url", "instance_id", "endpoints", "part_of", "service_version", "name",
                "description", "author", "github_repo_url", "is_behind_scaler", "icon", "icon_type",
                "http_healthy", "nats_connected", "checks", "pkg_name", "schemas", "licensing",
            ],
        )
        self.assertEqual(payload["code"], "lifecycle_spec")
        self.assertEqual(payload["part_of"], "spec")
        self.assertEqual(payload["schemas"], ["dx_schema", "public"])
        self.assertEqual(payload["checks"], {"probe": {"ok": True}})

    def test_heartbeat_payload_excludes_registration_only_fields(self):
        registrar = make_registrar(
            {
                "schemas": ["dx_schema"],
                "licensing": {"state": "compliant"},
                "description": "heartbeat metadata survives",
            }
        )
        payload = registrar._base_payload({"http_healthy": True, "checks": {}})
        self.assertEqual(
            list(payload.keys()),
            [
                "code", "base_url", "instance_id", "service_version", "name", "description", "is_behind_scaler",
                "http_healthy", "nats_connected", "checks", "pkg_name",
            ],
        )
        for absent in ("endpoints", "part_of", "schemas", "licensing", "capabilities"):
            self.assertNotIn(absent, payload)

    def test_licensing_absent_means_key_absent_never_null(self):
        payload = make_registrar()._register_payload({"http_healthy": True, "checks": {}})
        self.assertNotIn("licensing", payload)
        self.assertNotEqual(payload.get("licensing", "missing-sentinel"), None)

        licensing = {
            "self_license": "MIT",
            "state": "compliant",
            "deps_total": 3,
            "deps_violations": 0,
            "deps_asserted": 3,
            "obligations_count": 0,
        }
        payload = make_registrar({"licensing": licensing})._register_payload({"http_healthy": True, "checks": {}})
        self.assertEqual(payload["licensing"], licensing)

    def test_unregister_payload_is_minimal_and_ordered(self):
        payload = {
            "code": "lifecycle_spec",
            "base_url": "http://127.0.0.1:9999",
            "is_behind_scaler": False,
            "pkg_name": "@primebrick/dx-service",
            "service_version": "1.2.3",
        }
        registrar = make_registrar()
        # unregister construction is the contract edge; publishing is patched away
        captured = []

        async def fake_publish(nc, key_provider, subject, data, headers=None):
            captured.append((subject, data))

        async def run():
            with patch.object(service_registrar, "publish_ephemeral_lossy", new=fake_publish):
                await registrar.unregister()

        import asyncio
        asyncio.run(run())
        self.assertEqual(captured[0][0], SERVICE_SUBJECTS["UNREGISTER"])
        self.assertEqual(list(captured[0][1].keys()), list(payload.keys()))
        self.assertEqual(captured[0][1], payload)


class TestHealthAndRetry(unittest.IsolatedAsyncioTestCase):
    async def test_health_hook_owns_the_entire_verdict(self):
        registrar = make_registrar(
            health_check=lambda: {
                "http_healthy": False,
                "checks": {"db": {"ok": False, "error": "connection refused"}},
            }
        )
        verdict = await registrar._run_health_checks()
        payload = registrar._base_payload(verdict)
        self.assertFalse(payload["http_healthy"])
        self.assertEqual(payload["checks"]["db"], {"ok": False, "error": "connection refused"})

    async def test_register_retries_through_failure_and_negative_ack_until_registered(self):
        nc = ConnectedFakeNats()
        registrar = make_registrar(nc=nc)
        calls = []

        async def fake_call(nc, key_provider, subject, payload, *, timeout_ms, headers=None):
            calls.append((subject, payload, timeout_ms))
            if len(calls) == 1:
                raise TimeoutError("callNats timeout")
            if len(calls) == 2:
                return {"registered": False, "error": "publisher identity rejected"}
            return {"registered": True}

        old_backoff = service_registrar.REGISTER_RETRY_BACKOFF_SECONDS
        service_registrar.REGISTER_RETRY_BACKOFF_SECONDS = 0
        try:
            with patch.object(service_registrar, "call_nats", new=fake_call):
                await registrar.register()
        finally:
            service_registrar.REGISTER_RETRY_BACKOFF_SECONDS = old_backoff

        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c[0] == SERVICE_SUBJECTS["REGISTER"] for c in calls))
        self.assertTrue(all(c[2] == service_registrar.REGISTER_REQUEST_TIMEOUT_MS for c in calls))
        self.assertEqual(calls[0][1]["code"], "lifecycle_spec")
        gateway_subs = [s for s in nc.subscriptions if s["subject"] == SERVICE_SUBJECTS["GATEWAY_ONLINE"]]
        self.assertEqual(len(gateway_subs), 1)
        self.assertEqual(gateway_subs[0]["queue"], "")


class TestGatewayOnlineWatcher(unittest.IsolatedAsyncioTestCase):
    async def test_valid_beacon_triggers_one_reregister_after_initial_ack(self):
        provider = await make_key_provider()
        nc = ConnectedFakeNats()
        registrar = make_registrar(nc=nc, key_provider=provider)
        calls = []

        async def fake_call(nc_arg, key_provider, subject, payload, *, timeout_ms, headers=None):
            calls.append(payload)
            return {"registered": True}

        with patch.object(service_registrar, "call_nats", new=fake_call):
            await registrar.register()
            self.assertEqual(len(calls), 1)
            cb = nc.callbacks[SERVICE_SUBJECTS["GATEWAY_ONLINE"]]
            msg = SimpleNamespace(data=encode_outbound_message(provider, {"at": "2026-01-02T03:04:05.000Z"}))
            await cb(msg)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])

    async def test_subscription_is_started_once_across_repeated_registers(self):
        nc = ConnectedFakeNats()
        registrar = make_registrar(nc=nc)

        async def fake_call(*args, **kwargs):
            return {"registered": True}

        with patch.object(service_registrar, "call_nats", new=fake_call):
            await registrar.register()
            await registrar.register()

        gateway_subs = [s for s in nc.subscriptions if s["subject"] == SERVICE_SUBJECTS["GATEWAY_ONLINE"]]
        self.assertEqual(len(gateway_subs), 1)

    async def test_malformed_beacon_is_rejected_without_reregister(self):
        provider = await make_key_provider()
        nc = ConnectedFakeNats()
        registrar = make_registrar(nc=nc, key_provider=provider)
        calls = []

        async def fake_call(*args, **kwargs):
            calls.append(True)
            return {"registered": True}

        with patch.object(service_registrar, "call_nats", new=fake_call):
            await registrar.register()
            cb = nc.callbacks[SERVICE_SUBJECTS["GATEWAY_ONLINE"]]
            await cb(SimpleNamespace(data=b"not-a-sealed-extjson-frame"))

        self.assertEqual(len(calls), 1)

    async def test_beacon_during_inflight_reregister_does_not_parallelize(self):
        provider = await make_key_provider()
        nc = ConnectedFakeNats()
        registrar = make_registrar(nc=nc, key_provider=provider)
        calls = []
        release = None

        async def fake_call(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                nonlocal release
                release = asyncio.Event()
                await release.wait()
            return {"registered": True}

        import asyncio
        with patch.object(service_registrar, "call_nats", new=fake_call):
            await registrar.register()
            cb = nc.callbacks[SERVICE_SUBJECTS["GATEWAY_ONLINE"]]
            msg = SimpleNamespace(data=encode_outbound_message(provider, {"at": "2026-01-02T03:04:05.000Z"}))
            first = asyncio.create_task(cb(msg))
            while release is None:
                await asyncio.sleep(0)
            await cb(msg)
            self.assertEqual(len(calls), 2)
            release.set()
            await first

        self.assertEqual(len(calls), 2)


class RequestReplyFakeNats:
    is_connected = True

    def __init__(self, provider, reply_factory):
        self.provider = provider
        self.reply_factory = reply_factory
        self.published = []
        self.inbox = None
        self._cb = None

    def new_inbox(self):
        return "_INBOX.dx-test"

    async def subscribe(self, subject, queue="", cb=None, future=None, max_msgs=0, **kwargs):
        self.inbox = subject
        self._cb = cb
        return SimpleNamespace(unsubscribe=self._unsubscribe)

    async def _unsubscribe(self):
        return None

    async def flush(self):
        return None

    async def publish(self, subject, payload=b"", reply="", headers=None):
        self.published.append({"subject": subject, "payload": payload, "reply": reply, "headers": headers})
        msg = self.reply_factory(self.provider, payload)
        await self._cb(msg)


class TestCallNats(unittest.IsolatedAsyncioTestCase):
    async def test_request_reply_uses_private_inbox_and_sealed_decode(self):
        provider = await make_key_provider()

        def ack_reply(key_provider, request_bytes):
            return SimpleNamespace(data=encode_outbound_message(key_provider, {"registered": True}), header={})

        nc = RequestReplyFakeNats(provider, ack_reply)
        result = await call_nats(nc, provider, SERVICE_SUBJECTS["REGISTER"], {"code": "dx"}, timeout_ms=100)
        self.assertEqual(result, {"registered": True})
        self.assertEqual(nc.published[0]["subject"], SERVICE_SUBJECTS["REGISTER"])
        self.assertEqual(nc.published[0]["reply"], "_INBOX.dx-test")
        self.assertEqual(decode_inbound_message(provider, nc.published[0]["payload"]), {"code": "dx"})

    async def test_no_responders_503_is_fast_failure(self):
        provider = await make_key_provider()

        def no_responder_reply(key_provider, request_bytes):
            return SimpleNamespace(data=b"", header={"Status": "503", "Description": "No Responders"})

        nc = RequestReplyFakeNats(provider, no_responder_reply)
        with self.assertRaisesRegex(RuntimeError, "no responders for service.register"):
            await call_nats(nc, provider, SERVICE_SUBJECTS["REGISTER"], {"code": "dx"}, timeout_ms=100)

    async def test_reply_error_envelope_rejects_with_code_and_message(self):
        provider = await make_key_provider()

        def error_reply(key_provider, request_bytes):
            payload = {"error": {"code": "RBAC_PERMISSION_DENIED", "message": "forbidden"}}
            return SimpleNamespace(data=encode_outbound_message(key_provider, payload), header={})

        nc = RequestReplyFakeNats(provider, error_reply)
        with self.assertRaisesRegex(RuntimeError, "RBAC_PERMISSION_DENIED: forbidden"):
            await call_nats(nc, provider, SERVICE_SUBJECTS["REGISTER"], {"code": "dx"}, timeout_ms=100)


if __name__ == "__main__":
    unittest.main()
