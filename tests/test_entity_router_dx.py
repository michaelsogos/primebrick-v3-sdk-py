"""DX tests for entity_router pure edges — the bracket query DSL, version and
reason guards, uuid params. Conformance is oracle-measured; these pin the
pure boundaries for direct python consumption."""

import unittest

from primebrick_sdk.entity_router import (
    derive_actions,
    op_permissions,
    parse_bracket_query,
    parse_reasons,
    require_uuid_param,
    require_version,
    validate_action_chrome,
)
from primebrick_sdk.rpc_router import ValidationError


class TestBracketQuery(unittest.TestCase):
    def test_flat_scalar(self):
        self.assertEqual(parse_bracket_query([("page", "2")]), {"page": "2"})

    def test_repeated_scalar_becomes_array(self):
        self.assertEqual(parse_bracket_query([("a", "1"), ("a", "2")]), {"a": ["1", "2"]})

    def test_nested_brackets(self):
        out = parse_bracket_query([("filters[0][field]", "name")])
        self.assertEqual(out, {"filters": [{"field": "name"}]})

    def test_push_into_array(self):
        out = parse_bracket_query([("search_in[]", "a"), ("search_in[]", "b")])
        self.assertEqual(out, {"search_in": ["a", "b"]})


class TestGuards(unittest.TestCase):
    def test_version_ok(self):
        self.assertEqual(require_version({"version": "3"}), 3)

    def test_version_missing(self):
        with self.assertRaises(ValidationError) as cm:
            require_version({})
        self.assertEqual(cm.exception.internal_code, "VERSION_REQUIRED")

    def test_version_non_integer(self):
        with self.assertRaises(ValidationError):
            require_version({"version": "3.5"})

    def test_reasons_absent_returns_none(self):
        self.assertIsNone(parse_reasons([("version", "1")]))

    def test_reasons_empty_string_malformed(self):
        with self.assertRaises(ValidationError) as cm:
            parse_reasons([("reasons[deleted_at]", "")])
        self.assertEqual(cm.exception.internal_code, "REASON_MALFORMED")

    def test_uuid_ok(self):
        self.assertEqual(require_uuid_param("123e4567-e89b-42d3-a456-426614174000"), "123e4567-e89b-42d3-a456-426614174000")

    def test_uuid_invalid_generic_validation_error(self):
        with self.assertRaises(ValidationError) as cm:
            require_uuid_param("not-a-uuid")
        self.assertEqual(str(cm.exception), "Request validation failed")
        self.assertEqual(cm.exception.internal_code, "VALIDATION_ERROR")


class TestChrome(unittest.TestCase):
    def test_outline_requires_color(self):
        self.assertIsNotNone(validate_action_chrome(None, None, "outline"))

    def test_outline_with_color_ok(self):
        self.assertIsNone(validate_action_chrome(None, "primary", "outline"))

    def test_unknown_color_rejected(self):
        self.assertIsNotNone(validate_action_chrome(None, "magenta", None))


if __name__ == "__main__":
    unittest.main()
