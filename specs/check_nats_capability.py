"""End-user spec — the R6 closure verdict: nats.py capabilities measured
against the live dev-stack NATS, never assumed.

The fabric depends on JetStream durability, first-class headers, queue
groups and per-subject retention BY CONSTRUCTION (sdk-ts nats/ modules).
Before any WP2e/WP3 construction, the python client must PROVE it can
perform every one of those capabilities — a gap here is an architecture
fact, not a bug to patch later.

RED-first: the probe does not exist until this spec does.
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PROBE = REPO / "probes" / "nats_capability_probe.py"
VENV_PY = REPO / ".venv" / "Scripts" / "python.exe"

CAPABILITIES = [
    "connect",
    "core_pubsub_roundtrip",
    "headers_roundtrip",
    "queue_group_exclusive",
    "unqueued_broadcast",
    "jetstream_ensure_exact_config",
    "jetstream_publish_ack",
    "durable_consume_explicit_ack",
    "per_subject_retention_enforced",
    "msg_id_dedupe",
]


class TestNatsCapabilityVerdict(unittest.TestCase):
    """The end-user result of the probe: a measured capability matrix."""

    @classmethod
    def setUpClass(cls):
        cls.probe_exists = PROBE.exists()
        if cls.probe_exists:
            proc = subprocess.run(
                [str(VENV_PY if VENV_PY.exists() else sys.executable), str(PROBE)],
                capture_output=True, text=True, timeout=180,
            )
            cls.probe_stdout = proc.stdout
            cls.probe_stderr = proc.stderr
            cls.probe_rc = proc.returncode
            try:
                cls.verdict = json.loads(proc.stdout.strip().splitlines()[-1])
            except Exception:
                cls.verdict = None
        else:
            cls.verdict = None

    def test_probe_exists(self):
        self.assertTrue(self.probe_exists, "probes/nats_capability_probe.py missing — the probe is the deliverable")

    def test_probe_runs_clean(self):
        self.assertIsNotNone(self.verdict, f"probe produced no verdict json — stderr: {getattr(self, 'probe_stderr', '')[:400]}")
        self.assertEqual(self.probe_rc, 0, f"probe exited {self.probe_rc} — stderr: {self.probe_stderr[:400]}")

    def test_every_fabric_capability_measured(self):
        self.assertIsNotNone(self.verdict)
        for cap in CAPABILITIES:
            self.assertIn(cap, self.verdict["capabilities"], f"capability {cap} never measured — measurement incomplete is not a verdict")

    def test_every_capability_green(self):
        self.assertIsNotNone(self.verdict)
        for cap in CAPABILITIES:
            entry = self.verdict["capabilities"].get(cap, {})
            self.assertTrue(entry.get("ok"), f"capability {cap} RED — detail: {entry.get('detail', '?')}")

    def test_probe_isolation_honored(self):
        """the probe never touches fabric streams — cleanup verified in the verdict itself"""
        self.assertIsNotNone(self.verdict)
        self.assertTrue(self.verdict.get("cleanup_done"), "probe must leave zero residue on the shared dev NATS")


if __name__ == "__main__":
    unittest.main()
