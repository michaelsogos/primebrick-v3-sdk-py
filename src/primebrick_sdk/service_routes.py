"""make_service_routes — python port of the boot-level composition contract.

One declaration produces entity routers, RPC routers and the OpenAPI handler;
custom entity operations are bound at construction and dead CTAs fail fast.
"""

from __future__ import annotations

from typing import Any

from .entity_router import make_entity_router, op_permissions, resolve_display_template, validate_action_chrome
from .openapi import build_openapi_spec, entity_crud_spec, make_openapi_handler, rpc_spec
from .rpc_router import Error, compose_route_handlers, make_rpc_router

OP_ORDER = [
    "meta", "list", "export", "get", "create", "update", "delete",
    "purge", "restore", "audit", "duplicate", "bulkDelete", "bulkRestore", "bulkUpdate",
]
ACTION_TO_SPEC_OP = {"bulkDelete": "bulk_delete", "bulkRestore": "bulk_restore", "bulkUpdate": "bulk_update"}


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
    row, bulk = [], []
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
        if placement == "row":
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
    return {**meta, "table": table}


def make_service_routes(input_decl: dict[str, Any]):
    """Python-native equivalent of makeServiceRoutes. Input keys are snake_case;
    served HTTP/OpenAPI output is the measured language-neutral contract."""
    handlers = []
    paths: dict[str, Any] = {}
    entity_decls = list(input_decl.get("entities") or [])
    all_rpc = list(input_decl.get("rpc") or [])

    custom_ops: dict[str, list[dict]] = {}
    cta_by_op: dict[str, dict] = {}
    for entry in all_rpc:
        routes = entry if isinstance(entry, list) else entry["routes"]
        for route in routes:
            entity_op = getattr(route, "entity_op", None)
            if not entity_op:
                continue
            entity, op = entity_op["entity"], entity_op["op"]
            if not any(d["entity_name"] == entity for d in entity_decls):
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

    for decl in entity_decls:
        declared = {c["op"] for c in custom_ops.get(decl["entity_name"], [])}
        table = (decl.get("meta") or {}).get("table") or {}
        for cta in list(table.get("row_custom_actions") or []) + list(table.get("bulk_custom_actions") or []):
            if cta["action_name"] not in declared:
                raise Error(
                    f'makeServiceRoutes: entity "{decl["entity_name"]}" declares custom action "{cta["action_name"]}" '
                    "in meta.table with no backing route — declare entity_op: { entity: "
                    f'"{decl["entity_name"]}", op: "{cta["action_name"]}" }} on its RpcRoute'
                )

    for decl in entity_decls:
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
        routes = entry if isinstance(entry, list) else entry["routes"]
        deps = {} if isinstance(entry, list) else entry.get("deps") or {}
        handlers.append(make_rpc_router(routes, deps))
        paths.update(rpc_spec(routes))

    spec = build_openapi_spec(
        info=input_decl["info"], paths=paths, server_url=input_decl.get("server_url"), tags=input_decl.get("tags")
    )
    handlers.append(make_openapi_handler(spec))
    composed = compose_route_handlers(*handlers)
    composed.spec = spec
    composed.entity_decls = entity_decls
    return composed
