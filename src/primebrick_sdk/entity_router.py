"""entity_router — port of primebrick-v3-sdk src/http/entity-router.ts (CRUD core).

The entity lifecycle contract: bracket-notation query parsing, the { entity }
envelope, version-guarded writes with first-class reasons, permission-derived
route registration, meta assembly with derived actions. Construction-time
fail-fast on invalid declarations — a misconfigured entity router never
exists at runtime."""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable, Protocol, runtime_checkable

from .rpc_router import Error, RpcMethod, RpcRoute, ValidationError, make_rpc_router

ENTITY_ACTIONS = (
    "meta", "list", "export", "create", "duplicate", "bulkDelete", "bulkRestore",
    "bulkUpdate", "get", "update", "delete", "purge", "restore", "audit",
)

ACTION_TO_OP = {
    "meta": "meta",
    "list": "list",
    "export": "export",
    "get": "get",
    "create": "create.single",
    "update": "update.single",
    "delete": "delete.single",
    "purge": "purge.single",
    "restore": "restore.single",
    "audit": "read.audit",
    "duplicate": "duplicate.bulk",
    "bulkDelete": "delete.bulk",
    "bulkRestore": "restore.bulk",
    "bulkUpdate": "update.bulk",
}

STANDARD_OPS = [
    "list", "meta", "get", "create.single", "update.single", "delete.single",
    "purge.single", "restore.single", "read.audit", "export", "delete.bulk",
    "restore.bulk", "duplicate.bulk", "update.bulk",
]

# Tombstone (P8): the synchronous GET export is contract-dead — the death of
# a contract must be stated, never leaked through routing internals. This is
# the measured wire shape (fabric-spec entity-export-engine): exact 5-key
# body in this exact key order, served as 405 problem+json.
EXPORT_CHANNEL_MIGRATED_BODY = {
    "type": "https://primebrick.io/errors/export-channel-migrated",
    "title": "Export channel migrated",
    "status": 405,
    "detail": "The synchronous export stream is dead by design (P8 document-generation architecture): POST this same path — the export is generated asynchronously and delivered into your Downloads drive with a mail notification.",
    "internal_code": "EXPORT_CHANNEL_MIGRATED",
}

@runtime_checkable
class EntityServiceLike(Protocol):
    """python mirror of the TS `EntityServiceLike` contract (entity-router.ts:71)
    — the structural shape every entity service implements. Required members
    mirror the standard entity core (list/get/create/update/delete/restore) —
    the surface the canonical boilerplate service implements today. Capability
    planes (purge/duplicate/bulk/stream/audit-actors) stay outside the required
    protocol in W-TYPES.1: they arrive with the library planes, and the router
    registers their routes only when the methods exist (derived, never declared).
    Capability attributes (`auditable`/`clonable`/`table_name`/`dict_facet`/
    `relation_facet`) are plain optional attributes on the service object —
    the TS `Derived, never declared` facets."""

    def list(self, query: dict) -> Awaitable[Any]: ...
    def get(self, uuid: str) -> Awaitable[Any]: ...
    def create(self, body: dict) -> Awaitable[Any]: ...
    def update(self, uuid: str, body: dict) -> Awaitable[Any]: ...
    def delete(self, uuid: str, version: int, reasons: dict | None = None) -> Awaitable[Any]: ...
    def restore(self, uuid: str, version: int, reasons: dict | None = None) -> Awaitable[Any]: ...


SENTINEL_RE = re.compile(r"^_(public|authenticated_user|authenticated_admin)$")
BRACKET_RE = re.compile(r"^([^\[\]]+)((?:\[[^\[\]]*\])*)$")
INDEX_RE = re.compile(r"^\d+$")
UUID_PARAM_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
REASON_KEY_RE = re.compile(r"^reasons\[([^\]]+)\]$")
SEGMENT_RE = re.compile(r"\[([^\[\]]*)\]")

BULK_PARENT = {"bulkDelete": "delete", "bulkRestore": "restore", "bulkUpdate": "update"}

ACTION_COLORS = ["neutral", "primary", "info", "success", "warning", "destructive", "violet"]
ACTION_VARIANTS = ["default", "outline"]
SEMANTIC_ICON_COLORS = {"exec-start": "success", "exec-stop": "destructive"}


def validate_action_chrome(icon: str | None, color: str | None, variant: str | None = None) -> str | None:
    if color is not None and color not in ACTION_COLORS:
        return f'color "{color}" is not an ActionColor — allowed: {"|".join(ACTION_COLORS)}'
    if variant is not None and variant not in ACTION_VARIANTS:
        return f'variant "{variant}" is not an ActionVariant — allowed: {"|".join(ACTION_VARIANTS)}'
    if variant == "outline" and (color is None or color == "neutral"):
        return 'variant "outline" requires an explicit non-neutral "color" — outline has no defined look without one'
    bound = SEMANTIC_ICON_COLORS.get(icon) if icon is not None else None
    if bound is not None and color is not None and color != bound:
        return f'semantic icon "{icon}" binds to color "{bound}", got "{color}" — icon and label can never diverge'
    return None


def resolve_display_template(meta: dict) -> str | None:
    if meta.get("display_name") is not None:
        return meta["display_name"]
    if meta.get("display_field"):
        return "${" + meta["display_field"] + "}"
    return None


# ─── Bracket-notation query parser ──────────────────────────────────────────
# filters[0][field]=x → { filters: [{field:"x"}] }; search_in[]=a&search_in[]=b
# → arrays; repeated flat keys → arrays. Same surface Express `qs` produces.


def _assign_bracket_path(root: dict, base: str, segments: list[str], value: str) -> None:
    def is_index(s: str) -> bool:
        return INDEX_RE.match(s) is not None

    def is_push(s: str) -> bool:
        return s == ""

    def want_array(s: str | None) -> bool:
        return s is not None and (is_index(s) or is_push(s))

    if base not in root:
        root[base] = [] if want_array(segments[0]) else {}

    cur = root[base]
    for i, seg in enumerate(segments):
        last = i == len(segments) - 1
        if isinstance(cur, list):
            idx = len(cur) if is_push(seg) else int(seg)
            while len(cur) <= idx:
                cur.append(None)
            if last:
                cur[idx] = value
            else:
                if cur[idx] is None or not isinstance(cur[idx], (dict, list)):
                    cur[idx] = [] if want_array(segments[i + 1]) else {}
                cur = cur[idx]
            continue
        # object node
        if last:
            if is_push(seg) or is_index(seg):
                if seg not in cur or not isinstance(cur.get(seg), list):
                    cur[seg] = []
                arr = cur[seg]
                if is_push(seg):
                    arr.append(value)
                else:
                    arr.append(value) if int(seg) >= len(arr) else arr.__setitem__(int(seg), value)
            else:
                cur[seg] = value
            return
        if seg not in cur or not isinstance(cur.get(seg), (dict, list)):
            cur[seg] = [] if want_array(segments[i + 1]) else {}
        cur = cur[seg]


def parse_bracket_query(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    """Port of parseBracketQuery — the input is the ordered (key, value) pair
    list (repetition is contractual: repeated keys collapse into arrays)."""
    root: dict[str, Any] = {}
    for key, value in pairs:
        m = BRACKET_RE.match(key)
        if not m:
            continue
        base = m.group(1)
        segments = [s.group(1) for s in SEGMENT_RE.finditer(m.group(2) or "")]
        if len(segments) == 0:
            if base in root:
                prev = root[base]
                if isinstance(prev, list):
                    prev.append(value)
                else:
                    root[base] = [prev, value]
            else:
                root[base] = value
            continue
        _assign_bracket_path(root, base, segments, value)
    return root


# ─── Query coercion ──────────────────────────────────────────────────────────


def require_version(query: dict[str, str]) -> int:
    raw = query.get("version")
    n: float | None = None
    if raw is not None:
        try:
            n = float(raw.strip()) if raw.strip() != "" else None
        except (TypeError, ValueError):
            n = None
    if n is None or n != int(n) or n < 0:
        raise ValidationError("Query param 'version' (int) is required for this write", "VERSION_REQUIRED")
    return int(n)


def parse_reasons(query_pairs: list[tuple[str, str]]) -> dict[str, str] | None:
    out: dict[str, str] = {}
    seen = False
    for key, value in query_pairs:
        m = REASON_KEY_RE.match(key)
        if not m:
            continue
        seen = True
        if not isinstance(value, str) or len(value) == 0:
            raise ValidationError(
                f"Query param '{key}' must be a non-empty string — the reason label_key verbatim",
                "REASON_MALFORMED",
            )
        out[m.group(1)] = value
    return out if seen else None


def _as_version(v):
    """ext-json integers arrive as python int — the reference accepts bigint
    or plain integer >= 0 and normalizes to the service's number contract."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v >= 0 else None
    if isinstance(v, float) and v == int(v) and v >= 0:
        return int(v)
    return None


def parse_bulk_items(body):
    items = body.get("items") if isinstance(body, dict) else None
    if isinstance(items, list):
        parsed = [
            {
                "uuid": i.get("uuid") if isinstance(i, dict) else None,
                "version": _as_version(i.get("version") if isinstance(i, dict) else None),
            }
            for i in items
        ]
    else:
        parsed = []
    if (
        len(parsed) < 1
        or len(parsed) > 100
        or not all(isinstance(i["uuid"], str) and UUID_PARAM_RE.match(i["uuid"]) and i["version"] is not None for i in parsed)
    ):
        raise ValidationError("Body must be { items: [{ uuid, version }] } — 1..100 items")
    return parsed


def parse_bulk_update(body, allowlist, meta):
    items = parse_bulk_items(body)
    setobj = body.get("set") if isinstance(body, dict) else None
    if not isinstance(setobj, dict) or len(setobj) == 0:
        raise ValidationError("Body must carry a non-empty { set: { col: value } } object")
    if allowlist is not None:
        for k in setobj:
            if k not in allowlist:
                raise ValidationError(
                    f"set.{k} is not a bulk-editable column (audited/managed/immutable/calculated, uid or version are excluded)"
                )
    return {"items": items, "set": setobj}


def default_duplicate_body(body):
    uuids = body.get("uuids") if isinstance(body, dict) else None
    if (
        not isinstance(uuids, list)
        or len(uuids) < 1
        or len(uuids) > 100
        or not all(isinstance(u, str) and UUID_PARAM_RE.match(u) for u in uuids)
    ):
        raise ValidationError("Body must be { uuids: string[] } — 1..100 uuids")
    return {"uuids": uuids}


def derive_check_exists_groups(meta):
    groups = {}
    for col in meta.get("columns") or []:
        for key in col.get("uniques") or []:
            groups.setdefault(key, set()).add(col["key"])
    return groups


def validate_check_exists_filters(meta, filters):
    if not isinstance(filters, list) or len(filters) == 0:
        raise ValidationError(
            "check-exists requires filters[i][field]/[op]/[value] — the equality set must match a unique group"
        )
    uid = meta.get("uid") or "uuid"
    members = []
    out = []
    uid_exclusions = 0
    for raw in filters:
        if not isinstance(raw, dict) or not isinstance(raw.get("field"), str):
            raise ValidationError("check-exists filters must be { field, op, value } objects")
        op = raw.get("op") if isinstance(raw.get("op"), str) and len(raw.get("op")) > 0 else "="
        if raw["field"] == uid:
            if op != "!=":
                raise ValidationError(
                    f'check-exists: the uid filter "{uid}" is the self-exclusion of an update surface — operator must be "!=", never "{op}"'
                )
            uid_exclusions += 1
            if uid_exclusions > 1:
                raise ValidationError("check-exists: at most one uid self-exclusion filter is allowed")
            out.append({"field": raw["field"], "op": op, "value": raw.get("value")})
            continue
        if op != "=":
            raise ValidationError(
                f'check-exists: member filter "{raw["field"]}" uses "{op}" — an availability probe is exact-match only ("=")'
            )
        members.append({"field": raw["field"], "op": op, "value": raw.get("value")})
        out.append({"field": raw["field"], "op": op, "value": raw.get("value")})
    field_set = {m["field"] for m in members}
    if len(field_set) != len(members):
        raise ValidationError("check-exists: duplicate member filters — each group column appears exactly once")
    groups = derive_check_exists_groups(meta)
    for participants in groups.values():
        if field_set == participants:
            return out
    known = ["{" + ", ".join(sorted(p)) + "}" for p in groups.values()]
    raise ValidationError(
        f"check-exists: the equality field set {{{', '.join(sorted(field_set))}}} matches no unique group"
        + (f" — one of {', '.join(known)} is required" if len(known) > 0 else " — this entity serves no uniques groups")
    )


def _num_or_none(raw):
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def require_uuid_param(value: str | None) -> str:
    if not value or not UUID_PARAM_RE.match(value):
        raise ValidationError("Request validation failed")
    return value


# ─── Permission derivation ───────────────────────────────────────────────────


def op_permissions(cfg: dict, action: str) -> list[str] | None:
    declared = cfg.get("permissions", {}).get(action)
    if declared is False:
        return None
    if action == "duplicate":
        if cfg.get("duplicate") is False or getattr(cfg["service"], "clonable", None) is not True:
            return None
        return list(declared) if declared is not None else [f"{cfg['entity_name']}.duplicate.bulk"]
    if declared is not None:
        return list(declared)
    parent = BULK_PARENT.get(action)
    parent_perms = cfg.get("permissions", {}).get(parent) if parent else None
    if parent_perms is False:
        return None
    return list(parent_perms) if parent_perms is not None else None


def derive_actions(cfg: dict, registered: set) -> list[dict]:
    overrides = (cfg.get("meta") or {}).get("actions_overrides") or {}
    out = []
    for op in STANDARD_OPS:
        action = next((a for a, o in ACTION_TO_OP.items() if o == op), None)
        has_route = action is not None and action in registered
        perms = op_permissions(cfg, action) if action else []
        perms = perms or []
        sentinel = next((p for p in perms if SENTINEL_RE.match(p)), None)
        # insertion order is byte contract — the reference spread lands
        # sentinel between permissions and enabled (entity-router.ts:630-635).
        entry: dict[str, Any] = {
            "op": op,
            "permissions": [p for p in perms if not SENTINEL_RE.match(p)],
        }
        if sentinel:
            entry["sentinel"] = sentinel
        entry["enabled"] = bool(has_route and (overrides.get(op) or {}).get("enabled") is not False)
        replacer = next((c for c in (cfg.get("custom_ops") or []) if c.get("crud_action") == op), None)
        if replacer:
            entry["endpoint"] = {"method": replacer["method"], "path": replacer["path"]}
            for key in ("label_key", "icon", "color", "confirm_key", "busy_key"):
                if replacer.get(key):
                    entry[key] = replacer[key]
        override = overrides.get(op)
        if override:
            for key in ("label_key", "icon", "color", "variant", "confirm_key", "busy_key"):
                if override.get(key) is not None:
                    entry[key] = override[key]
        # Semantic served defaults — override always wins; the resolved
        # triple is validated once so a divergent pair can never exist.
        if op == "update.single" and "color" not in entry:
            entry["color"] = "primary"
        if op == "duplicate.bulk":
            entry.setdefault("color", "violet")
            entry.setdefault("icon", "copy")
        if op == "update.bulk":
            entry.setdefault("color", "primary")
            entry.setdefault("icon", "pencil")
            entry.setdefault("confirm_key", "app.common.update_entities_confirm")
        if op == "export":
            entry.setdefault("color", "primary")
            entry.setdefault("variant", "outline")
        chrome_err = validate_action_chrome(entry.get("icon"), entry.get("color"), entry.get("variant"))
        if chrome_err:
            raise Error(f'entity "{cfg["entity_name"]}" action "{op}": {chrome_err}')
        out.append(entry)
    for custom in cfg.get("custom_ops") or []:
        if custom.get("crud_action"):
            continue
        entry = {
            "op": custom["op"],
            "permissions": list(custom.get("permissions") or []),
            "enabled": True,
            "endpoint": {"method": custom["method"], "path": custom["path"]},
        }
        for key in ("label_key", "icon", "color", "variant", "confirm_key", "busy_key"):
            if custom.get(key):
                entry[key] = custom[key]
        out.append(entry)
    return out


def assemble_meta(cfg: dict, registered: set) -> dict:
    meta = dict(cfg["meta"])
    service = cfg["service"]
    return {
        **meta,
        "display_name": resolve_display_template(meta),
        "collaboration": {"enabled": getattr(service, "auditable", None) is True, "expose_editing_value": True},
        "actions": derive_actions(cfg, registered),
        **({"dict": service.dict_facet} if getattr(service, "dict_facet", None) is not None else {}),
        **({"relation": service.relation_facet} if getattr(service, "relation_facet", None) is not None else {}),
    }


# ─── Factory ─────────────────────────────────────────────────────────────────


def _query_pairs(query_string: str) -> list[tuple[str, str]]:
    from urllib.parse import parse_qsl

    return parse_qsl(query_string, keep_blank_values=True)


def make_entity_router(config: dict) -> Callable:
    """Mirror of makeEntityRouter — builds the CRUD routes whose registration
    is permission-derived, composed onto the real rpc router. config keys:
    entity_name, service, permissions, meta?, duplicate?, schemas?, custom_ops?."""
    entity_name = config["entity_name"]
    base = f"/api/v1/entities/{entity_name}"
    service = config["service"]

    if config.get("permissions", {}).get("export") and not config.get("meta"):
        raise Error(f'entity-router[{entity_name}]: permissions.export requires "meta" — export columns derive from it')

    for op, ov in ((config.get("meta") or {}).get("actions_overrides") or {}).items():
        err = validate_action_chrome(ov.get("icon"), ov.get("color"), ov.get("variant"))
        if err:
            raise Error(f'entity-router[{entity_name}] actions_overrides["{op}"]: {err}')
    for c in config.get("custom_ops") or []:
        err = validate_action_chrome(c.get("icon"), c.get("color"), c.get("variant"))
        if err:
            raise Error(f'entity-router[{entity_name}] custom_op "{c.get("op")}": {err}')

    if getattr(service, "clonable", None) is not True:
        if config.get("permissions", {}).get("duplicate") or (config.get("schemas") or {}).get("duplicate_body"):
            raise Error(
                f"entity-router[{entity_name}]: duplicate configured but the service is not clonable — "
                "add the Clonable mixin to the entity class (or remove the duplicate config)"
            )

    registered: set = set()
    routes: list[RpcRoute] = []

    def push(action: str, method: RpcMethod, path: str, handler: Callable) -> None:
        perms = op_permissions(config, action)
        if perms is None:
            return
        registered.add(action)
        routes.append(RpcRoute(method, path, handler, auth="user", permissions=perms))

    def push_with_body(action: str, method: RpcMethod, path: str, handler: Callable, body_validator: Callable) -> None:
        perms = op_permissions(config, action)
        if perms is None:
            return
        registered.add(action)
        routes.append(RpcRoute(method, path, handler, auth="user", permissions=perms, body=body_validator))

    async def meta_handler(ctx):
        return assemble_meta(config, registered)

    if config.get("meta"):
        push("meta", "GET", f"{base}/meta", meta_handler)

    async def list_handler(ctx):
        parsed = parse_bracket_query(_query_pairs(ctx["req"].query))
        validator = (config.get("schemas") or {}).get("list_query")
        q = validator(parsed) if validator else parsed
        return await service.list(q)

    push("list", "GET", f"{base}/list", list_handler)

    async def export_handler(ctx):
        # Without an explicit registration the path would fall into the
        # `:uuid` route and die as a misleading malformed-uuid 400 — 405 with
        # the pointer to the async channel is the honest lifecycle answer.
        # Validation never runs on a dead route.
        return {"_control": "response", "status": 405, "body": dict(EXPORT_CHANNEL_MIGRATED_BODY)}

    push("export", "GET", f"{base}/export", export_handler)

    async def audit_handler(ctx):
        uuid = require_uuid_param(ctx["params"]["uuid"])
        parsed = parse_bracket_query(_query_pairs(ctx["req"].query))
        page_raw = _num_or_none(parsed.get("page"))
        limit_raw = _num_or_none(parsed.get("limit"))
        page = max(1, int(page_raw) if page_raw else 1)
        limit = min(50, max(1, int(limit_raw) if limit_raw else 50))
        return await service.audit(uuid, page, limit)

    push("audit", "GET", f"{base}/:uuid/audit", audit_handler)

    # audit-actors — capability-derived registration (service exposes it only
    # when audit columns exist), gated on the list permission. MUST precede
    # /:uuid — literal segments before param captures.
    if config.get("permissions", {}).get("list") and callable(getattr(service, "audit_actors", None)):
        registered.add("audit_actors")

        async def audit_actors_handler(ctx):
            parsed = parse_bracket_query(_query_pairs(ctx["req"].query))
            page_raw = _num_or_none(parsed.get("page"))
            size_raw = _num_or_none(parsed.get("page_size"))
            q = {"page": max(1, int(page_raw) if page_raw else 1)}
            if size_raw:
                q["page_size"] = int(size_raw)
            if isinstance(parsed.get("search"), str):
                q["search"] = parsed["search"]
            result = await service.audit_actors(q)
            return result if result is not None else {"items": [], "page": 1, "page_size": 100, "total": 0}

        routes.append(RpcRoute("GET", f"{base}/audit-actors", audit_actors_handler, auth="user", permissions=list(config["permissions"]["list"])))

    # check-exists — derived unique-probe: registers iff the service implements
    # it AND served meta carries at least one uniques group. Gated on list.
    meta_obj = config.get("meta")
    if (
        config.get("permissions", {}).get("list")
        and meta_obj
        and callable(getattr(service, "check_exists", None))
        and len(derive_check_exists_groups(meta_obj)) > 0
    ):
        registered.add("check_exists")

        async def check_exists_handler(ctx):
            parsed = parse_bracket_query(_query_pairs(ctx["req"].query))
            filters = validate_check_exists_filters(meta_obj, parsed.get("filters"))
            exists = await service.check_exists(filters)
            return {"available": not exists}

        routes.append(RpcRoute("GET", f"{base}/check-exists", check_exists_handler, auth="user", permissions=list(config["permissions"]["list"])))

    async def get_handler(ctx):
        return await service.get(require_uuid_param(ctx["params"]["uuid"]))

    push("get", "GET", f"{base}/:uuid", get_handler)

    def make_envelope_validator(validator_key: str):
        # Mirror of entity-router.ts:880-893 — the derived invariants are the
        # entity CONTRACT: the hand schema wins shape/coercion, never bypasses
        # the meta-derived enforcement. Default with no hand schema: the full
        # entity_field_validator (strict envelope + field rules). Both
        # declared: hand schema validates shape, then assert_derived runs on
        # the RAW wire entity. partial semantics on update, never on create.
        partial = validator_key == "update_body"

        def validate(raw: Any) -> dict:
            from .entity_field_validator import assert_derived_entity_fields, entity_field_validator

            custom = (config.get("schemas") or {}).get(validator_key)
            meta = config.get("meta")
            default_validator = entity_field_validator(meta, partial=partial) if (custom is None and meta) else None
            validator = custom or default_validator
            validated = validator(raw) if validator else raw
            if not isinstance(validated, dict) or "entity" not in validated:
                raise ValidationError("Body must be the { entity } envelope")
            if custom is not None and meta:
                raw_entity = raw.get("entity") if isinstance(raw, dict) else None
                if isinstance(raw_entity, dict) and not isinstance(raw_entity, list):
                    assert_derived_entity_fields(meta, raw_entity, partial=partial)
            return validated

        return validate

    async def create_handler(ctx):
        from primebrick_core.ext_json import dumps

        created = await service.create(ctx["body"]["entity"])
        ctx["res"].write_head(201, {"Content-Type": "application/json"})
        ctx["res"].end(dumps(created))
        return None

    async def update_handler(ctx):
        uuid = require_uuid_param(ctx["params"]["uuid"])
        return await service.update(uuid, ctx["body"]["entity"])


    push_with_body("create", "POST", base, create_handler, make_envelope_validator("create_body"))
    push_with_body("update", "PUT", f"{base}/:uuid", update_handler, make_envelope_validator("update_body"))

    # Bulk registrations — the meta derivation depends on their EXISTENCE
    # (permission-derived like every op). The deep body-validation semantics
    # (parseBulkItems / parseBulkUpdate allowlists) is W16b surface — never
    # exercised by the crud-core vectors.
    async def duplicate_handler(ctx):
        return await service.duplicate(ctx["body"]["uuids"])

    push_with_body("duplicate", "POST", f"{base}/duplicate", duplicate_handler, default_duplicate_body)

    async def bulk_delete_handler(ctx):
        return await service.bulk_delete(ctx["body"], parse_reasons(_query_pairs(ctx["req"].query)))

    push_with_body("bulkDelete", "POST", f"{base}/bulk-delete", bulk_delete_handler, parse_bulk_items)

    async def bulk_restore_handler(ctx):
        return await service.bulk_restore(ctx["body"], parse_reasons(_query_pairs(ctx["req"].query)))

    push_with_body("bulkRestore", "POST", f"{base}/bulk-restore", bulk_restore_handler, parse_bulk_items)

    async def bulk_update_handler(ctx):
        merged = [{**i, **ctx["body"]["set"]} for i in ctx["body"]["items"]]
        return await service.bulk_update(merged)

    meta = config.get("meta")
    bulk_set_allowlist = None
    if meta and meta.get("columns"):
        bulk_set_allowlist = {
            c["key"]
            for c in meta["columns"]
            if not c.get("audited") and not c.get("managed") and not c.get("immutable") and not c.get("kind")
            and c["key"] != meta.get("uid") and c["key"] != "version"
        }

    def bulk_update_body(raw):
        return parse_bulk_update(raw, bulk_set_allowlist, meta)

    push_with_body("bulkUpdate", "POST", f"{base}/bulk-update", bulk_update_handler, bulk_update_body)

    async def delete_handler(ctx):
        uuid = require_uuid_param(ctx["params"]["uuid"])
        return await service.delete(uuid, require_version(ctx["query"]), parse_reasons(_query_pairs(ctx["req"].query)))

    push("delete", "DELETE", f"{base}/:uuid", delete_handler)

    async def restore_handler(ctx):
        uuid = require_uuid_param(ctx["params"]["uuid"])
        return await service.restore(uuid, require_version(ctx["query"]), parse_reasons(_query_pairs(ctx["req"].query)))

    push("restore", "POST", f"{base}/:uuid/restore", restore_handler)

    async def purge_handler(ctx):
        uuid = require_uuid_param(ctx["params"]["uuid"])
        return await service.purge(uuid, require_version(ctx["query"]))

    push("purge", "DELETE", f"{base}/:uuid/purge", purge_handler)

    return make_rpc_router(routes, config.get("deps") or {})
