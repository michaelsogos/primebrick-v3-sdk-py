"""DX tests for the rpc_router python unit — in-process edges only.
The wire behavior is measured by the fabric harness against real sockets;
here we pin the pure semantics: path compilation, validation normalization,
construction fail-fast."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".." / "primebrick-v3-core-py" / "src"))

from primebrick_sdk.rpc_router import (  # noqa: E402
    Error,
    RpcRoute,
    ValidationError,
    compile_path,
    make_rpc_router,
    to_validation_error,
)


class TestCompilePathDx(unittest.TestCase):
    def test_param_segments_extract_positionally(self):
        regex, names = compile_path("/api/v1/things/:uuid/probe")
        self.assertEqual(names, ["uuid"])
        m = regex.match("/api/v1/things/abc-123/probe")
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "abc-123")
        self.assertIsNone(regex.match("/api/v1/things/abc-123"))

    def test_literal_segments_escaped(self):
        regex, _ = compile_path("/a.b/c")
        self.assertIsNotNone(regex.match("/a.b/c"))
        self.assertIsNone(regex.match("/axb/c"))


class TestValidationNormalizationDx(unittest.TestCase):
    def test_structural_issues_become_normalized_rows(self):
        err = Exception("validation failed")
        err.issues = [{"path": ["address", "zip"], "code": "invalid_string", "message": "zip malformed"}]
        ve = to_validation_error(err)
        self.assertEqual(ve.internal_code, "VALIDATION_ERROR")
        self.assertEqual(ve.extra["issues"], [{"path": "address.zip", "code": "invalid_string", "message": "zip malformed"}])
        self.assertEqual(str(ve), "address.zip: zip malformed")

    def test_plain_error_message_only(self):
        ve = to_validation_error(Exception("bad shape"))
        self.assertEqual(str(ve), "bad shape")
        self.assertIsNone(ve.extra)

    def test_validation_error_passthrough(self):
        original = ValidationError("already", "VERSION_REQUIRED")
        self.assertIs(to_validation_error(original), original)


class TestConstructionFailFastDx(unittest.TestCase):
    def test_non_public_without_permissions_never_exists(self):
        with self.assertRaises(Error) as cm:
            make_rpc_router([RpcRoute("GET", "/x", lambda ctx: None)])
        self.assertIn("has no permissions", str(cm.exception))

    def test_mfa_only_legal_on_user_routes(self):
        with self.assertRaises(Error) as cm:
            make_rpc_router([RpcRoute("GET", "/x", lambda ctx: None, auth="public", mfa={"action": "a", "target_resource": "b"})])
        self.assertIn("declares mfa", str(cm.exception))

    def test_auth_public_body_capable_requires_traffic_declaration(self):
        with self.assertRaises(Error) as cm:
            make_rpc_router([RpcRoute("POST", "/x", lambda ctx: None, auth="public")])
        self.assertIn("auth-public and body-capable", str(cm.exception))

    def test_public_get_needs_no_declaration(self):
        router = make_rpc_router([RpcRoute("GET", "/x", lambda ctx: None, auth="public")])
        self.assertTrue(callable(router))


if __name__ == "__main__":
    unittest.main()
