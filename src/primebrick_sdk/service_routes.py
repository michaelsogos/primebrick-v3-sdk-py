"""make_service_routes — python port of the boot-level composition contract.

One declaration produces entity routers, RPC routers and the OpenAPI handler;
custom entity operations are bound at construction and dead CTAs fail fast.

The declaration surface is TYPED (W-TYPES.1): brick authors construct
EntityRouteDecl/ServiceRoutesInput objects, never raw dicts. Statically
checked by mypy, enforced at construction — a malformed declaration dies
at the constructor, never at the first request.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal, Sequence, Union

from .entity_router import EntityServiceLike, make_entity_router, op_permissions, resolve_display_template, validate_action_chrome
from .openapi import build_openapi_spec, entity_crud_spec, make_openapi_handler, rpc_spec
from .rpc_router import Error, compose_route_handlers, make_rpc_router

OP_ORDER = [
    "meta", "list", "export", "get", "create", "update", "delete",
    "purge", "restore", "audit", "duplicate", "bulkDelete", "bulkRestore", "bulkUpdate",
]
ACTION_TO_SPEC_OP = {"bulkDelete": "bulk_delete", "bulkRestore": "bulk_restore", "bulkUpdate": "bulk_update"}

# ─── Authoring contracts (W-TYPES.1) ─────────────────────────────────────────
# python mirror of the TS composition types (service-routes.ts:52-112,
# entity-router.ts:219-262). Frozen dataclasses: declarations are immutable
# facts. The camelCase bulk field names are the frozen WIRE vocabulary of the
# platform, not idiomatic naming — python mirrors them verbatim (the same
# spelling the TS reference and the served meta carry).

_EntityActionNames = (
    "meta", "list", "export", "create", "duplicate", "bulkDelete", "bulkRestore",
    "bulkUpdate", "get", "update", "delete", "purge", "restore", "audit",
)


def _validate_permission_value(action: str, value: object) -> None:
    if value is False or value is None:
        return
    if not isinstance(value, (list, tuple)) or not all(isinstance(p, str) for p in value):
        raise TypeError(
            f'EntityPermissions.{action} must be a list of permission strings or False — got {type(value).__name__}'
        )


# The precise static mirror of `readonly string[] | false`: list or tuple,
# never a bare string. Sequence[str] is REJECTED on purpose — str itself is
# a Sequence[str] in python's type system, so the wider type is statically
# blind to the classic authoring sin (a bare string where a list belongs).
PermissionSpec = Union[list[str], tuple[str, ...], bool, None]


@dataclass(frozen=True)
class EntityPermissions:
    """Mirror of TS `Partial<Record<EntityAction, readonly string[] | false>>`.
    A None field means the action is UNDECLARED (its route never registers);
    False explicitly disables an op that would otherwise default-on."""

    meta: PermissionSpec = None
    list: PermissionSpec = None
    export: PermissionSpec = None
    create: PermissionSpec = None
    duplicate: PermissionSpec = None
    bulkDelete: PermissionSpec = None
    bulkRestore: PermissionSpec = None
    bulkUpdate: PermissionSpec = None
    get: PermissionSpec = None
    update: PermissionSpec = None
    delete: PermissionSpec = None
    purge: PermissionSpec = None
    restore: PermissionSpec = None
    audit: PermissionSpec = None

    def __post_init__(self) -> None:
        for action in _EntityActionNames:
            _validate_permission_value(action, getattr(self, action))

    def to_router_vocabulary(self) -> dict:
        """The router-internal permission map — only declared entries, in the
        frozen wire vocabulary. None (undeclared) entries never materialize."""
        out = {}
        for action in _EntityActionNames:
            value = getattr(self, action)
            if value is not None:
                out[action] = list(value) if value is not False else False
        return out


@dataclass(frozen=True)
class EntitySchemas:
    """Mirror of TS `EntityRouterConfig.schemas` — plain validator callables.
    `create_body`/`update_body` MUST validate the `{entity}` envelope (strict —
    reject `translations`, mirror of the BE entityOnlyWriteBody)."""

    list_query: Callable | None = None
    create_body: Callable | None = None
    update_body: Callable | None = None
    audit_query: Callable | None = None
    duplicate_body: Callable | None = None
    export_query: Callable | None = None

    def __post_init__(self) -> None:
        for name in ("list_query", "create_body", "update_body", "audit_query", "duplicate_body", "export_query"):
            value = getattr(self, name)
            if value is not None and not callable(value):
                raise TypeError(f"EntitySchemas.{name} must be a validator callable — got {type(value).__name__}")

    def to_router_vocabulary(self) -> dict:
        return {name: getattr(self, name) for name in ("list_query", "create_body", "update_body", "audit_query", "duplicate_body", "export_query") if getattr(self, name) is not None}


@dataclass(frozen=True)
class EntitySpec:
    """Mirror of TS `EntityRouteDecl.spec` — shapes ONLY the generated OpenAPI
    block; the router ignores it."""

    tag: str | None = None
    label: str | None = None
    list_response: dict | None = None


@dataclass(frozen=True)
class EntityRouteDecl:
    """Mirror of TS `EntityRouteDecl` — the entity declaration for
    make_service_routes. `meta` stays an opaque dict in W-TYPES.1 (its deep
    typing is W-TYPES.3); `export` is opaque pending the export-config wave."""

    entity_name: str
    service: EntityServiceLike
    permissions: EntityPermissions
    meta: dict | None = None
    duplicate: Literal[False] | None = None
    schemas: EntitySchemas | None = None
    export: dict | None = None
    spec: EntitySpec | None = None
    nav: Literal[False] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.entity_name, str) or not self.entity_name:
            raise TypeError("EntityRouteDecl.entity_name must be a non-empty string")
        if not isinstance(self.permissions, EntityPermissions):
            raise TypeError(
                f"EntityRouteDecl.permissions must be an EntityPermissions object — got {type(self.permissions).__name__}. "
                "Raw dicts are dead authoring: construct the typed contract."
            )
        if self.schemas is not None and not isinstance(self.schemas, EntitySchemas):
            raise TypeError(f"EntityRouteDecl.schemas must be an EntitySchemas object — got {type(self.schemas).__name__}")
        if self.spec is not None and not isinstance(self.spec, EntitySpec):
            raise TypeError(f"EntityRouteDecl.spec must be an EntitySpec object — got {type(self.spec).__name__}")
        if self.meta is not None and not isinstance(self.meta, dict):
            raise TypeError(f"EntityRouteDecl.meta must be a dict — got {type(self.meta).__name__}")
        if self.duplicate is not None and self.duplicate is not False:
            raise TypeError('EntityRouteDecl.duplicate may only be False (explicit disable) — mirror of TS `duplicate?: false`')
        if self.nav is not None and self.nav is not False:
            raise TypeError('EntityRouteDecl.nav may only be False (explicit opt-out) — the ONLY escape hatch; absence must be chosen')


@dataclass(frozen=True)
class ServiceInfo:
    """OpenAPI document info — title required, version recommended."""

    title: str
    version: str
    description: str | None = None


@dataclass(frozen=True)
class ServiceTag:
    name: str
    description: str | None = None


@dataclass(frozen=True)
class RpcRoutesEntry:
    """One RPC route table in the composition input — mirror of TS
    `{ routes, deps }`: the router wiring (e.g. apiKeyPort) rides `deps`."""

    routes: Sequence
    deps: dict | None = None


@dataclass(frozen=True)
class ServiceRoutesInput:
    """Mirror of TS `ServiceRoutesInput` — the ONE composition declaration.
    `schemas` is the service's owned DB schema list ([0] = owned schema);
    `entities` the typed entity declarations; `rpc` route tables (bare lists
    or RpcRoutesEntry when wiring is needed)."""

    info: ServiceInfo
    schemas: Sequence[str]
    server_url: str | None = None
    tags: Sequence[ServiceTag] | None = None
    entities: Sequence[EntityRouteDecl] | None = None
    rpc: Sequence | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.info, ServiceInfo):
            raise TypeError(f"ServiceRoutesInput.info must be a ServiceInfo object — got {type(self.info).__name__}")
        if isinstance(self.schemas, str) or not isinstance(self.schemas, (list, tuple)):
            raise TypeError("ServiceRoutesInput.schemas must be a sequence of schema names")
        if self.tags is not None:
            for tag in self.tags:
                if not isinstance(tag, ServiceTag):
                    raise TypeError(f"ServiceRoutesInput.tags entries must be ServiceTag objects — got {type(tag).__name__}")
        if self.entities is not None:
            if isinstance(self.entities, (str, bytes)) or not isinstance(self.entities, (list, tuple)):
                raise TypeError("ServiceRoutesInput.entities must be a sequence of EntityRouteDecl")
            for decl in self.entities:
                if not isinstance(decl, EntityRouteDecl):
                    raise TypeError(
                        f"ServiceRoutesInput.entities entries must be EntityRouteDecl objects — got {type(decl).__name__}. "
                        "Raw dicts are dead authoring: construct the typed contract."
                    )


def _router_config_of(decl: EntityRouteDecl) -> dict:
    """The ONE boundary between the typed authoring representation and the
    router's internal config shape — total and lossless. The router interior
    keeps its dict config in W-TYPES.1 (measurement instrumentation constructs
    it directly); the interior typing is W-TYPES.4 and dissolves this boundary."""
    cfg: dict[str, Any] = {
        "entity_name": decl.entity_name,
        "service": decl.service,
        "permissions": decl.permissions.to_router_vocabulary(),
    }
    if decl.meta is not None:
        cfg["meta"] = decl.meta
    if decl.duplicate is False:
        cfg["duplicate"] = False
    if decl.schemas is not None:
        cfg["schemas"] = decl.schemas.to_router_vocabulary()
    if decl.export is not None:
        cfg["export"] = decl.export
    if decl.spec is not None:
        cfg["spec"] = {k: v for k, v in (("tag", decl.spec.tag), ("label", decl.spec.label), ("list_response", decl.spec.list_response)) if v is not None}
    return cfg


def _spec_ops_for(cfg: dict) -> list[str]:
    ops = []
    for action in OP_ORDER:
        if action == "meta" and not cfg.get("meta"):
            continue
        if op_permissions(cfg, action) is not None:
            ops.append(ACTION_TO_SPEC_OP.get(action, action))
    return ops


def _permission_display(perms: list[str]) -> list[str] | None:
    if not perms:
        return None
    return [p[1:].upper() if p.startswith("_") else p for p in perms]


def _merge_ctas(synth: list[dict], authored: list[dict] | None) -> list[dict]:
    merged = {c["action_name"]: c for c in synth}
    for authored_cta in authored or []:
        name = authored_cta["action_name"]
        merged[name] = {**merged.get(name, {}), **authored_cta}
    return list(merged.values())


def _with_synthesized_ctas(decl: dict, ops: list[dict], cta_by_op: dict) -> dict | None:
    meta = decl.get("meta")
    if meta is None:
        return None
    ns = meta.get("entities_ns") or "system"
    uid = meta.get("uid") or "uuid"
    row, bulk, entity_level = [], [], []
    for op in ops:
        if op.get("crud_action"):
            continue
        bound = cta_by_op.get(f"{decl['entity_name']}:{op['op']}", {})
        cta = bound.get("cta") or {}
        route = bound.get("route")
        placement = cta.get("placement") or ("bulk" if op["op"].endswith("_all") else "row")
        translation_key = cta.get("translation_key") or f"{ns}.actions.{op['op']}"
        required_permission = _permission_display(list(op.get("permissions") or []))
        chrome_err = validate_action_chrome(cta.get("icon"), cta.get("color"), cta.get("variant"))
        if chrome_err:
            raise Error(f'entity_op "{decl["entity_name"]}.{op["op"]}" cta: {chrome_err}')
        if placement == "entity":
            item = {
                "action_name": op["op"], "translation_key": translation_key,
                "icon": cta.get("icon"), "color": cta.get("color"), "variant": cta.get("variant"),
                "required_permission": required_permission,
                "require_step_up": cta.get("require_step_up", bool(getattr(route, "mfa", None))),
                "confirm_key": cta.get("confirm_key"),
            }
            entity_level.append({k: v for k, v in item.items() if v is not None})
        elif placement == "row":
            item = {
                "action_name": op["op"], "translation_key": translation_key,
                "icon": cta.get("icon"), "color": cta.get("color"), "variant": cta.get("variant"),
                "disabled_when_deleted": cta.get("disabled_when_deleted"),
                "required_permission": required_permission,
                "row_key": cta.get("row_key") or uid,
                "visible_on": cta.get("visible_on"),
            }
            row.append({k: v for k, v in item.items() if v is not None})
        else:
            item = {
                "action_name": op["op"], "translation_key": translation_key,
                "icon": cta.get("icon"), "color": cta.get("color"), "variant": cta.get("variant"),
                "required_permission": required_permission,
                "requires_selection": cta.get("requires_selection", False),
                "require_step_up": cta.get("require_step_up", bool(getattr(route, "mfa", None))),
                "confirm_key": cta.get("confirm_key"),
            }
            bulk.append({k: v for k, v in item.items() if v is not None})
    table = dict(meta.get("table") or {})
    table["row_custom_actions"] = _merge_ctas(row, table.get("row_custom_actions"))
    table["bulk_custom_actions"] = _merge_ctas(bulk, table.get("bulk_custom_actions"))
    table["entity_custom_actions"] = _merge_ctas(entity_level, table.get("entity_custom_actions"))
    return {**meta, "table": table}


def make_service_routes(input_decl: ServiceRoutesInput):
    """Python-native equivalent of makeServiceRoutes. The input is the typed
    ServiceRoutesInput contract — served HTTP/OpenAPI output is the measured
    language-neutral contract. A raw dict dies here, at construction."""
    if not isinstance(input_decl, ServiceRoutesInput):
        raise TypeError(
            f"make_service_routes input must be a ServiceRoutesInput object — got {type(input_decl).__name__}. "
            "Raw dicts are dead authoring: construct the typed contract."
        )
    handlers = []
    paths: dict[str, Any] = {}
    router_configs = [_router_config_of(decl) for decl in (input_decl.entities or [])]
    all_rpc = list(input_decl.rpc or [])

    custom_ops: dict[str, list[dict]] = {}
    cta_by_op: dict[str, dict] = {}
    def _entry_routes(entry):
        if isinstance(entry, (list, tuple)):
            return entry
        if isinstance(entry, RpcRoutesEntry):
            return list(entry.routes)
        raise TypeError(f"rpc entries must be route lists or RpcRoutesEntry objects — got {type(entry).__name__}")

    for entry in all_rpc:
        routes = _entry_routes(entry)
        for route in routes:
            entity_op = getattr(route, "entity_op", None)
            if not entity_op:
                continue
            entity, op = entity_op["entity"], entity_op["op"]
            if not any(d["entity_name"] == entity for d in router_configs):
                raise Error(
                    f"makeServiceRoutes: route {route.method} {route.path} declares entity_op "
                    f'on "{entity}" which has no entity decl — the op can never be reached'
                )
            existing = custom_ops.setdefault(entity, [])
            if any(c["op"] == op for c in existing):
                raise Error(f'makeServiceRoutes: duplicate custom op "{op}" on entity "{entity}" ({route.method} {route.path})')
            cta = entity_op.get("cta") or {}
            custom = {
                "op": op, "method": route.method, "path": route.path,
                "permissions": list(route.permissions or []),
            }
            if entity_op.get("crud_action"):
                custom["crud_action"] = entity_op["crud_action"]
            key_map = {"translation_key": "label_key", "icon": "icon", "color": "color", "variant": "variant", "confirm_key": "confirm_key", "busy_key": "busy_key"}
            for src, dst in key_map.items():
                if cta.get(src):
                    custom[dst] = cta[src]
            existing.append(custom)
            cta_by_op[f"{entity}:{op}"] = {"cta": cta, "route": route}

    for decl in router_configs:
        declared = {c["op"] for c in custom_ops.get(decl["entity_name"], [])}
        table = (decl.get("meta") or {}).get("table") or {}
        for cta in (
            list(table.get("row_custom_actions") or [])
            + list(table.get("bulk_custom_actions") or [])
            + list(table.get("entity_custom_actions") or [])
        ):
            if cta["action_name"] not in declared:
                raise Error(
                    f'makeServiceRoutes: entity "{decl["entity_name"]}" declares custom action "{cta["action_name"]}" '
                    "in meta.table with no backing route — declare entity_op: { entity: "
                    f'"{decl["entity_name"]}", op: "{cta["action_name"]}" }} on its RpcRoute'
                )

    for decl in router_configs:
        ops = custom_ops.get(decl["entity_name"])
        effective = dict(decl)
        if ops:
            meta = _with_synthesized_ctas(decl, ops, cta_by_op)
            if meta is not None:
                effective["meta"] = meta
            effective["custom_ops"] = ops
        service = effective.get("service") or {}
        register = service.get("register_ref_display") if isinstance(service, dict) else getattr(service, "register_ref_display", None)
        if callable(register):
            register(resolve_display_template(effective["meta"]) if effective.get("meta") else None)
        handlers.append(make_entity_router(effective))
        spec_cfg = effective.get("spec") or {}
        paths.update(entity_crud_spec(
            decl["entity_name"], ops=_spec_ops_for(decl), tag=spec_cfg.get("tag"), label=spec_cfg.get("label"), list_response=spec_cfg.get("list_response")
        ))

    for entry in all_rpc:
        routes = _entry_routes(entry)
        deps = entry.deps or {} if isinstance(entry, RpcRoutesEntry) else {}
        handlers.append(make_rpc_router(routes, deps))
        paths.update(rpc_spec(routes))

    info = {"title": input_decl.info.title, "version": input_decl.info.version}
    if input_decl.info.description is not None:
        info["description"] = input_decl.info.description
    tags = None
    if input_decl.tags is not None:
        tags = [{k: v for k, v in (("name", t.name), ("description", t.description)) if v is not None} for t in input_decl.tags]
    spec = build_openapi_spec(
        info=info, paths=paths, server_url=input_decl.server_url, tags=tags
    )
    handlers.append(make_openapi_handler(spec))
    composed = compose_route_handlers(*handlers)
    composed.spec = spec
    composed.entity_decls = list(input_decl.entities or [])
    return composed
