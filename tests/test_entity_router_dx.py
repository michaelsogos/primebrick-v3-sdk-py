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



class TestExtendedOps(unittest.TestCase):
    def test_bulk_items_ok(self):
        from primebrick_sdk.entity_router import parse_bulk_items

        items = parse_bulk_items({"items": [{"uuid": "123e4567-e89b-42d3-a456-426614174000", "version": 3}]})
        self.assertEqual(items[0]["version"], 3)

    def test_bulk_items_empty_rejected(self):
        from primebrick_sdk.entity_router import parse_bulk_items

        with self.assertRaises(ValidationError) as cm:
            parse_bulk_items({"items": []})
        self.assertIn("1..100 items", str(cm.exception))

    def test_bulk_items_bool_version_rejected(self):
        from primebrick_sdk.entity_router import parse_bulk_items

        with self.assertRaises(ValidationError):
            parse_bulk_items({"items": [{"uuid": "123e4567-e89b-42d3-a456-426614174000", "version": True}]})

    def test_bulk_update_allowlist(self):
        from primebrick_sdk.entity_router import parse_bulk_update

        with self.assertRaises(ValidationError) as cm:
            parse_bulk_update({"items": [{"uuid": "123e4567-e89b-42d3-a456-426614174000", "version": 1}], "set": {"version": 2}}, {"name"}, None)
        self.assertIn("not a bulk-editable column", str(cm.exception))

    def test_duplicate_body_invalid(self):
        from primebrick_sdk.entity_router import default_duplicate_body

        with self.assertRaises(ValidationError):
            default_duplicate_body({"uuids": []})

    def test_check_exists_group_match(self):
        from primebrick_sdk.entity_router import validate_check_exists_filters

        meta = {"uid": "uuid", "columns": [{"key": "email", "uniques": ["primary"]}, {"key": "tenant_id", "uniques": ["primary"]}]}
        out = validate_check_exists_filters(meta, [{"field": "email", "op": "=", "value": "x"}, {"field": "tenant_id", "op": "=", "value": "y"}])
        self.assertEqual(len(out), 2)

    def test_check_exists_member_op_not_equality(self):
        from primebrick_sdk.entity_router import validate_check_exists_filters

        meta = {"uid": "uuid", "columns": [{"key": "email", "uniques": ["primary"]}]}
        with self.assertRaises(ValidationError) as cm:
            validate_check_exists_filters(meta, [{"field": "email", "op": "!=", "value": "x"}])
        self.assertIn("exact-match only", str(cm.exception))

class TestExportTombstone(unittest.TestCase):
    """P8 death contract — the synchronous GET export is dead by design.
    The measured wire behavior (405 uniform on every probe, 404 when the
    permission is absent, validation never running) is tribunal surface —
    fabric-spec entity-export-engine harness, 34+1 cases. What the unit
    seam pins is the tombstone artifact itself: exact keys, exact order,
    exact values — one module-level constant, never a closure-copied
    literal that can drift silently."""

    def test_tombstone_body_exact_key_order_and_shape(self):
        from primebrick_sdk.entity_router import EXPORT_CHANNEL_MIGRATED_BODY
        self.assertEqual(
            list(EXPORT_CHANNEL_MIGRATED_BODY.keys()),
            ["type", "title", "status", "detail", "internal_code"],
        )

    def test_tombstone_body_exact_values(self):
        from primebrick_sdk.entity_router import EXPORT_CHANNEL_MIGRATED_BODY
        self.assertEqual(EXPORT_CHANNEL_MIGRATED_BODY["type"], "https://primebrick.io/errors/export-channel-migrated")
        self.assertEqual(EXPORT_CHANNEL_MIGRATED_BODY["title"], "Export channel migrated")
        self.assertEqual(EXPORT_CHANNEL_MIGRATED_BODY["status"], 405)
        self.assertEqual(EXPORT_CHANNEL_MIGRATED_BODY["internal_code"], "EXPORT_CHANNEL_MIGRATED")
        # the migration pointer is part of the contract — the user must be
        # told where the channel went, never left with a bare refusal
        self.assertIn("POST this same path", EXPORT_CHANNEL_MIGRATED_BODY["detail"])
        self.assertIn("P8", EXPORT_CHANNEL_MIGRATED_BODY["detail"])

    def test_sync_streaming_never_imported_on_the_dead_path(self):
        """The dead route must not drag the sync streaming engine back in —
        entity_router imports nothing from entity_export at module level."""
        import primebrick_sdk.entity_router as er
        import inspect
        src = inspect.getsource(er)
        self.assertNotIn("stream_entity_export", src)

