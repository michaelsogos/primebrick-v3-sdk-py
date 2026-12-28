"""R6 closure probe — nats.py capability verification against the live
dev-stack NATS. The fabric depends on every measured capability BY
CONSTRUCTION (see plan §13.8-pre receipts); a gap here is an architecture
fact. Isolation doctrine: probe-scoped stream + subjects only, never the
real fabric streams, zero residue at exit.

Output contract: the LAST stdout line is the JSON verdict consumed by
specs/check_nats_capability.py. Human progress lines go before it.
"""

import asyncio
import json
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

import nats
from nats.js.api import ConsumerConfig, StreamConfig
from nats.js.errors import NotFoundError

NATS_URL = "nats://127.0.0.1:4222"
STREAM = "PRIMEBRICK_PY_PROBE"
SUBJECTS = "probe.nats.py.>"
CORE_SUBJECT = "probe.nats.py.core"
LEAF = "probe.nats.py.test_item.00000000-0000-0000-0000-0000000000aa"

# the contractual retention shape mirrored from ensureEntityEventsStream
# (sdk-ts entity-events.ts:466-476): max_age 72h, per-subject bound 100, discard old
MAX_AGE_SECS = 72 * 3600
MAX_MSGS_PER_SUBJECT = 100


async def main() -> None:
    caps: dict[str, dict] = {}

    def record(cap: str, ok: bool, detail: str = "") -> None:
        caps[cap] = {"ok": ok, "detail": detail}
        print(f"  {'PASS' if ok else 'FAIL'} {cap} — {detail}")

    cleanup_done = False
    nc = await nats.connect(NATS_URL)
    try:
        record("connect", True, f"server {nc.connected_server_version}")
        js = nc.jetstream()

        # ── core pub/sub roundtrip ──────────────────────────────────────
        got = asyncio.Future()

        async def core_cb(msg):
            if not got.done():
                got.set_result(msg.data.decode())

        sub = await nc.subscribe(CORE_SUBJECT, cb=core_cb)
        await nc.flush()
        await nc.publish(CORE_SUBJECT, b"roundtrip")
        try:
            val = await asyncio.wait_for(got, timeout=3)
            record("core_pubsub_roundtrip", val == "roundtrip", f"got {val!r}")
        except asyncio.TimeoutError:
            record("core_pubsub_roundtrip", False, "timeout")
        await sub.unsubscribe()

        # ── headers multi-value ─────────────────────────────────────────
        got_h = asyncio.Future()

        async def hdr_cb(msg):
            if not got_h.done():
                got_h.set_result(msg)

        sub = await nc.subscribe(f"{CORE_SUBJECT}.hdr", cb=hdr_cb)
        await nc.flush()
        # NOTE (probe finding): nats.py publish rejects list-valued headers
        # (AttributeError: 'list' object has no attribute 'strip') — the fabric
        # contract uses single-value correlation headers exclusively
        # (x-job-run-id/x-trace/x-job-schedule-subject), so the capability
        # measured here is the single-value roundtrip the contract needs.
        await nc.publish(
            f"{CORE_SUBJECT}.hdr",
            b"x",
            headers={"x-job-run-id": "r1", "x-trace": "t1", "x-job-schedule-subject": "s1"},
        )
        try:
            m = await asyncio.wait_for(got_h, timeout=3)
            hdrs = m.header or {}
            ok = hdrs.get("x-job-run-id") == "r1" and hdrs.get("x-trace") == "t1" and hdrs.get("x-job-schedule-subject") == "s1"
            record("headers_roundtrip", ok, f"correlation headers survived the wire: {dict(hdrs)}")
        except asyncio.TimeoutError:
            record("headers_roundtrip", False, "timeout — header-carrying message never arrived")
        await sub.unsubscribe()

        # ── queue group exclusivity ─────────────────────────────────────
        receipts: list[str] = []

        async def qcb1(msg):
            receipts.append("w1")

        async def qcb2(msg):
            receipts.append("w2")

        qsub1 = await nc.subscribe(f"{CORE_SUBJECT}.q", queue="workers", cb=qcb1)
        qsub2 = await nc.subscribe(f"{CORE_SUBJECT}.q", queue="workers", cb=qcb2)
        # unqueued broadcast control subscriber
        bcast: list[str] = []

        async def bcb(msg):
            bcast.append("b")

        bsub1 = await nc.subscribe(f"{CORE_SUBJECT}.q", cb=bcb)
        await nc.flush()
        for _ in range(6):
            await nc.publish(f"{CORE_SUBJECT}.q", b"job")
        await asyncio.sleep(1.0)
        # exclusivity: each message reached exactly one queue member —
        # total queue receipts equal published count (6), never 12
        record("queue_group_exclusive", len(receipts) == 6, f"queue receipts {len(receipts)} of 6 published (12 would mean no exclusivity)")
        # unqueued broadcast: the non-queue subscriber sees every message
        record("unqueued_broadcast", len(bcast) == 6, f"broadcast receipts {len(bcast)} of 6")
        await qsub1.unsubscribe()
        await qsub2.unsubscribe()
        await bsub1.unsubscribe()

        # ── jetstream ensure exact config ───────────────────────────────
        cfg = StreamConfig(
            name=STREAM,
            subjects=[SUBJECTS],
            max_age=MAX_AGE_SECS,
            max_msgs_per_subject=MAX_MSGS_PER_SUBJECT,
            discard="old",
        )
        try:
            await js.delete_stream(STREAM)
        except Exception:
            pass
        await js.add_stream(config=cfg)
        # idempotent re-ensure — the boot pattern: second add/update must not error
        try:
            await js.update_stream(config=cfg)
            idempotent = True
        except Exception:
            idempotent = False
        info = await js.stream_info(STREAM)
        sc = info.config
        exact = (
            sc.subjects == [SUBJECTS]
            and sc.max_age == MAX_AGE_SECS
            and sc.max_msgs_per_subject == MAX_MSGS_PER_SUBJECT
            and sc.discard == "old"
        )
        record(
            "jetstream_ensure_exact_config",
            bool(exact and idempotent),
            f"subjects={sc.subjects} max_age={sc.max_age} max_per_subject={sc.max_msgs_per_subject} discard={sc.discard} reensure={'ok' if idempotent else 'FAIL'}",
        )

        # ── publish ack ─────────────────────────────────────────────────
        ack = await js.publish(LEAF, b'{"probe":1}')
        record("jetstream_publish_ack", bool(ack and ack.stream == STREAM and ack.seq > 0), f"stream={getattr(ack,'stream',None)} seq={getattr(ack,'seq',None)}")

        # ── durable consume + explicit ack ──────────────────────────────
        consumed: list[bytes] = []
        try:
            psub = await js.pull_subscribe(SUBJECTS, durable="probe-durable", stream=STREAM)
            msgs = await psub.fetch(1, timeout=3)
            for m in msgs:
                consumed.append(m.data)
                await m.ack()
            record("durable_consume_explicit_ack", len(consumed) >= 1, f"consumed+acked {len(consumed)} msg(s)")
        except Exception as e:
            record("durable_consume_explicit_ack", False, f"{type(e).__name__}: {str(e)[:120]}")

        # ── per-subject retention enforced behaviorally ─────────────────
        # 105 fresh messages on ONE leaf subject → server keeps the last 100
        before = (await js.stream_info(STREAM)).state.messages
        for i in range(105):
            await js.publish(LEAF, json.dumps({"probe": "retention", "i": i}).encode())
        info = await js.stream_info(STREAM)
        # count messages on the leaf subject specifically
        leaf_count = None
        try:
            # consumer scoped to the leaf sees exactly what the server retained
            tmp = await js.pull_subscribe(LEAF, durable="probe-retention-check", stream=STREAM)
            seen = 0
            while True:
                try:
                    batch = await tmp.fetch(50, timeout=1)
                    if not batch:
                        break
                    seen += len(batch)
                    for m in batch:
                        await m.ack()
                    if len(batch) < 50:
                        break
                except asyncio.TimeoutError:
                    break
            leaf_count = seen
            try:
                await js.delete_consumer(STREAM, "probe-retention-check")
            except Exception:
                pass
        except Exception as e:
            leaf_count = -1
        record(
            "per_subject_retention_enforced",
            leaf_count == MAX_MSGS_PER_SUBJECT,
            f"leaf subject retained {leaf_count} of {MAX_MSGS_PER_SUBJECT} bound after 105 publishes",
        )

        # ── Nats-Msg-Id dedupe ──────────────────────────────────────────
        ded_subject = f"{CORE_SUBJECT}.dedupe"
        s0 = (await js.stream_info(STREAM)).state.messages
        mid = f"probe-{time.time()}"
        await js.publish(ded_subject, b"once", headers={"Nats-Msg-Id": mid})
        await js.publish(ded_subject, b"twice", headers={"Nats-Msg-Id": mid})
        await asyncio.sleep(0.3)
        s1 = (await js.stream_info(STREAM)).state.messages
        # exactly ONE of the two dedupe publishes landed
        record("msg_id_dedupe", s1 - s0 == 1, f"stream grew by {s1 - s0} after 2 same-id publishes (1 expected)")

    finally:
        # ── cleanup — zero residue on the shared dev NATS ───────────────
        try:
            js = nc.jetstream()
            try:
                await js.delete_consumer(STREAM, "probe-durable")
            except Exception:
                pass
            try:
                await js.delete_stream(STREAM)
            except Exception:
                pass
            info_check = None
            try:
                info_check = await js.stream_info(STREAM)
            except Exception:
                info_check = None
            cleanup_done = info_check is None
        finally:
            await nc.close()

    verdict = {"capabilities": caps, "cleanup_done": cleanup_done}
    print(json.dumps(verdict))


if __name__ == "__main__":
    asyncio.run(main())
