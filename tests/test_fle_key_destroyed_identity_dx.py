"""DX tests — FleKeyDestroyedError single-class identity (W-FLE.7).

RED spec for the architectural reunification: the end user here is the
developer consuming the sdk. The contract pinned here, in plain terms:

  There is exactly ONE FleKeyDestroyedError in the python ecosystem. It is
  defined in the dal (the custody-error home, mirror of the reference
  crypto/field-key-custody.ts) and the sdk re-exports it from the custody
  module (mirror of dek-custody.ts) — so an error REALLY RAISED by the
  custody is catchable with isinstance through the class imported from the
  sdk. Before the reunification this was never true: kms_mesh defined its
  own twin class and isinstance across the two modules never matched — the
  erasure absorption survived only on the structural recognition belt.

The byte contract must not move: same code, same verbatim raise message.

stdlib unittest, in-memory tx-channel port — never a mock of the custody
unit under test.
"""

import sys
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_REPO / "src"))
sys.path.insert(0, str(_REPO.parent / "primebrick-v3-core-py" / "src"))
sys.path.insert(0, str(_REPO.parent / "primebrick-v3-dal-py" / "src"))

from primebrick_sdk.kms_mesh import (  # noqa: E402
    FleKeyDestroyedError,
    MeshDekCustody,
    MeshRootStore,
)
from primebrick_dal.field_write_path import (  # noqa: E402
    FleKeyDestroyedError as DalFleKeyDestroyedError,
    is_fle_key_destroyed,
)

SUBJECT = "018f-example-subject-uuid"
EXPECTED_MESSAGE = (
    f"crypto key for subject {SUBJECT} was destroyed — the data is erased "
    "by construction and custody never resurrects it"
)


def destroyed_row_execute(sql, params):
    """Tx-channel port carrying one crypto-shredded custody row — tuple rows,
    the shape the production psycopg channel returns."""
    return [("subject-key-row", "wrapped:v1:1:AAAA", "2026-12-23T00:00:00+00:00")]


def real_raise():
    """Drive the REAL custody resolve against a destroyed key — the exact
    production raise path, no construction shortcut."""
    custody = MeshDekCustody(MeshRootStore())
    return custody.resolve_dek("public", SUBJECT, destroyed_row_execute)


class TestSingleClassIdentity(unittest.TestCase):
    def test_sdk_module_reexports_the_dal_class(self):
        """One class in the ecosystem: the name importable from the sdk
        custody module IS the dal class — never a twin."""
        self.assertIs(FleKeyDestroyedError, DalFleKeyDestroyedError)

    def test_no_second_class_defined_in_sdk(self):
        """The class the sdk exposes is DEFINED in the dal module — the sdk
        module carries the re-export only, mirror of dek-custody.ts."""
        self.assertEqual(
            FleKeyDestroyedError.__module__,
            "primebrick_dal.field_write_path",
        )

    def test_real_custody_raise_is_catchable_via_sdk_import(self):
        """The historical bug, pinned as contract: the error REALLY RAISED by
        the custody on a destroyed key is an isinstance of the class imported
        from the sdk — catchable by the consumer, never escaping the net."""
        with self.assertRaises(FleKeyDestroyedError):
            real_raise()

    def test_real_custody_raise_is_catchable_via_dal_import(self):
        """Same identity, other import path — the two are interchangeable by
        construction, so read paths catching either are equivalent."""
        with self.assertRaises(DalFleKeyDestroyedError):
            real_raise()


class TestByteContractUnmoved(unittest.TestCase):
    def test_code_and_message_verbatim(self):
        """The wire-visible shape is frozen: code FLE_KEY_DESTROYED and the
        reference-verbatim raise message — the tribunal freezes this text."""
        try:
            real_raise()
            self.fail("the custody must refuse a destroyed key")
        except Exception as err:  # noqa: BLE001 — the shape under measure
            self.assertEqual(getattr(err, "code", None), "FLE_KEY_DESTROYED")
            self.assertEqual(str(err), EXPECTED_MESSAGE)

    def test_structural_recognition_intact(self):
        """The ratified belt keeps working on the real raised error — the
        reference carries BOTH the single class and the structural oracle,
        so the reunification never retires it."""
        try:
            real_raise()
            self.fail("the custody must refuse a destroyed key")
        except Exception as err:  # noqa: BLE001
            self.assertTrue(is_fle_key_destroyed(err))


if __name__ == "__main__":
    unittest.main()
