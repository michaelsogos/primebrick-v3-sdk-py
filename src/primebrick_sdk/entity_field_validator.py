"""entity_field_validator — the server-side twin of the FE form schema
(python port of primebrick-v3-sdk/src/http/entity-field-validator.ts).

`entity_field_validator(meta)` validates the `{entity, translations?}` write
envelope strictly and runs `check_entity_fields` (core) on the entity — the
SAME predicates the form binds into zod. Enforcement by default: the entity
router wires this as the create/update body validator whenever the caller
declares `meta` and passes no explicit schema — meta-declared field rules
are enforced server-side without per-service wiring. A hand schema still
wins shape — but `assert_derived_entity_fields` is the entity CONTRACT:
it can never be bypassed by declaring an explicit schema, and runs on the
RAW wire entity (the predicate reads wire values, never coerced ones).
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from primebrick_core.field_validation import check_entity_fields

from .rpc_router import ValidationError

__all__ = ["entity_field_validator", "assert_derived_entity_fields"]


def _summarize(issues: list[dict[str, str]]) -> str:
    shown = "; ".join(f"{i['path']}: {i['message']}" for i in issues[:3])
    return f"{shown} (+{len(issues) - 3} more)" if len(issues) > 3 else shown


def entity_field_validator(
    meta: Mapping[str, Any],
    *,
    partial: bool = False,
) -> Callable[[Any], dict]:
    """Mirror of entityFieldValidator(meta, opts) — strict envelope shape,
    derived field rules, ValidationError carrying the typed issues array
    in extra (the wire contract the FE error surface consumes)."""

    def validate(body: Any) -> dict:
        if not isinstance(body, dict):
            raise ValidationError("Body must be the { entity } envelope")
        allowed = {"entity", "translations"}
        for key in body.keys():
            if key not in allowed:
                raise ValidationError(f'Body has unrecognized key "{key}"')
        entity = body.get("entity")
        if not isinstance(entity, dict) or isinstance(entity, list):
            raise ValidationError("Body.entity must be an object")
        issues = check_entity_fields(meta, entity, partial=partial)
        if issues:
            raise ValidationError(
                f"Entity validation failed: {_summarize(issues)}",
                "VALIDATION_ERROR",
                {"issues": [{"path": i["path"], "code": i["code"], "message": i["message"]} for i in issues]},
            )
        return {"entity": entity}

    return validate


def assert_derived_entity_fields(
    meta: Mapping[str, Any],
    entity: Mapping[str, Any],
    *,
    partial: bool = False,
) -> None:
    """Derived field rules ONLY — the composable companion for routers whose
    caller declares BOTH meta and a hand schema. Runs on the RAW wire entity:
    the predicate reads wire values, never coerced ones. Throws
    ValidationError on any issue (entity-field-validator.ts:76-86 verbatim)."""
    issues = check_entity_fields(meta, entity, partial=partial)
    if issues:
        raise ValidationError(
            f"Entity validation failed: {_summarize(issues)}",
            "VALIDATION_ERROR",
            {"issues": [{"path": i["path"], "code": i["code"], "message": i["message"]} for i in issues]},
        )
