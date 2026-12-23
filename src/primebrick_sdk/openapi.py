"""OpenAPI derivation — python port of sdk/src/http/openapi.ts.

The spec is generated from the same route metadata that serves traffic, never
hand-authored. End-user observable output is `GET /api/v1/openapi.json`.
"""

from __future__ import annotations

import re
from typing import Any

try:
    from primebrick_core.ext_json import dumps as ext_json_dumps
except ImportError:
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[3] / "primebrick-v3-core-py" / "src"))
    from primebrick_core.ext_json import dumps as ext_json_dumps

PATH_VERB = {"get": "get", "post": "create", "put": "update", "patch": "patch", "delete": "delete"}
AUTH_SECURITY: dict[str, list] = {
    "user": [{"bearerAuth": []}],
    "api_key": [{"apiKey": []}],
    "public": [],
}
ENTITY_WRITE_SCHEMA = {"type": "object", "required": ["entity"], "properties": {"entity": {"type": "object"}}}
UUID_PARAM = {"name": "uuid", "in": "path", "required": True, "schema": {"type": "string", "format": "uuid"}}


def _camel_to_snake(s: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()


def operation_id_for(method: str, path: str) -> str:
    verb = PATH_VERB.get(method.lower(), method.lower())
    segs = [s.lstrip(":").replace("-", "_") for s in path.split("/") if s and s not in ("api", "v1", "entities")]
    return _camel_to_snake(f"{verb}_{'_'.join(segs)}")


def rpc_spec(routes: list[Any]) -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for route in routes:
        oapi = getattr(route, "openapi", None) or (route.get("openapi") if isinstance(route, dict) else None)
        method: str = getattr(route, "method") if not isinstance(route, dict) else route["method"]
        path: str = getattr(route, "path") if not isinstance(route, dict) else route["path"]
        auth = getattr(route, "auth", "user") if not isinstance(route, dict) else route.get("auth", "user")
        body = getattr(route, "body", None) if not isinstance(route, dict) else route.get("body")
        streaming = getattr(route, "streaming", None) if not isinstance(route, dict) else route.get("streaming")
        open_api_path = re.sub(r":([^/]+)", r"{\1}", path)
        parameters = []
        for name in re.findall(r"\{([^}]+)\}", open_api_path):
            schema = ((oapi or {}).get("paramSchema") or (oapi or {}).get("param_schema") or {}).get(name) or {"type": "string"}
            parameters.append({"name": name, "in": "path", "required": True, "schema": schema})
        responses: dict[str, Any] = {"200": {"description": "Success"}}
        if (oapi or {}).get("responseSchema") or (oapi or {}).get("response_schema"):
            schema = (oapi or {}).get("responseSchema") or (oapi or {}).get("response_schema")
            responses["200"]["content"] = {"application/json": {"schema": schema}}
        if auth != "public":
            responses["401"] = {"description": "Unauthorized"}
            responses["403"] = {"description": "Forbidden — insufficient permissions"}
        if body:
            responses["400"] = {"description": "Validation error"}
        op: dict[str, Any] = {
            "operationId": operation_id_for(method, path),
            "security": AUTH_SECURITY[auth],
        }
        if (oapi or {}).get("summary") is not None:
            op["summary"] = (oapi or {})["summary"]
        if (oapi or {}).get("description") is not None:
            op["description"] = (oapi or {})["description"]
        if (oapi or {}).get("tags") is not None:
            op["tags"] = (oapi or {})["tags"]
        if parameters:
            op["parameters"] = parameters
        if body:
            content: dict[str, Any] = {"application/json": {}}
            req_schema = (oapi or {}).get("requestSchema") or (oapi or {}).get("request_schema")
            if req_schema:
                content = {"application/json": {"schema": req_schema}}
            op["requestBody"] = {"required": True, "content": content}
        if streaming == "sse":
            op["responses"] = {"200": {"description": "Server-Sent Events stream", "content": {"text/event-stream": {}}}}
        else:
            op["responses"] = responses
        # Match the reference's insertion order: operationId, summary,
        # description, tags, security, parameters, requestBody, responses.
        ordered = {}
        for key in ("operationId", "summary", "description", "tags", "security", "parameters", "requestBody", "responses"):
            if key in op:
                ordered[key] = op[key]
        paths.setdefault(open_api_path, {})[method.lower()] = ordered
    return paths


def _put(paths: dict[str, Any], path: str, method: str, tag: str, sec: list, op: dict[str, Any]) -> None:
    paths.setdefault(path, {})[method] = {"tags": [tag], "security": sec, **op}


def entity_crud_spec(entity: str, *, ops: list[str], tag: str | None = None, label: str | None = None, list_response: dict | None = None) -> dict[str, Any]:
    tag = tag or f"{entity}s"
    label = label or entity
    base = f"/api/v1/entities/{entity}"
    sec: list = [{"bearerAuth": []}, {"apiKey": []}]
    paths: dict[str, Any] = {}
    op_set = set(ops)
    if "meta" in op_set:
        _put(paths, f"{base}/meta", "get", tag, sec, {
            "operationId": f"get_{tag}_meta", "summary": f"Get {label} entity metadata",
            "description": f"Field schema, supported operations and actions for the {tag} entity.",
            "responses": {"200": {"description": "Entity metadata"}},
        })
    if "list" in op_set:
        response: dict[str, Any] = {"description": f"{label} list"}
        if list_response:
            response["content"] = {"application/json": {"schema": list_response}}
        _put(paths, f"{base}/list", "get", tag, sec, {
            "operationId": f"list_{tag}", "summary": f"List {tag}",
            "description": f"Paginated list of {tag}. Supports search, search_in, sort_key, sort_dir, page, page_size, filters, deleted_records.",
            "responses": {"200": response},
        })
    if "export" in op_set:
        _put(paths, f"{base}/export", "get", tag, sec, {"operationId": f"export_{tag}", "summary": f"Export {tag}", "responses": {"200": {"description": "Export file stream"}}})
    if "get" in op_set:
        _put(paths, f"{base}/{{uuid}}", "get", tag, sec, {
            "operationId": f"get_{entity}", "summary": f"Get a {label} by UUID", "parameters": [UUID_PARAM],
            "responses": {"200": {"description": f"{label} details"}, "404": {"description": "Not found"}},
        })
    if "create" in op_set:
        _put(paths, base, "post", tag, sec, {
            "operationId": f"create_{entity}", "summary": f"Create a {label}",
            "requestBody": {"required": True, "content": {"application/json": {"schema": ENTITY_WRITE_SCHEMA}}},
            "responses": {"201": {"description": f"{label} created"}},
        })
    if "update" in op_set:
        _put(paths, f"{base}/{{uuid}}", "put", tag, sec, {
            "operationId": f"update_{entity}", "summary": f"Update a {label} by UUID", "parameters": [UUID_PARAM],
            "requestBody": {"required": True, "content": {"application/json": {"schema": ENTITY_WRITE_SCHEMA}}},
            "responses": {"200": {"description": f"{label} updated"}, "404": {"description": "Not found"}},
        })
    if "delete" in op_set:
        _put(paths, f"{base}/{{uuid}}", "delete", tag, sec, {
            "operationId": f"delete_{entity}", "summary": f"Soft-delete a {label}", "parameters": [UUID_PARAM],
            "responses": {"204": {"description": f"{label} deleted"}, "404": {"description": "Not found"}},
        })
    if "purge" in op_set:
        _put(paths, f"{base}/{{uuid}}/purge", "delete", tag, sec, {"operationId": f"purge_{entity}", "summary": f"Permanently delete a {label}", "parameters": [UUID_PARAM], "responses": {"204": {"description": f"{label} purged"}, "404": {"description": "Not found"}}})
    if "restore" in op_set:
        _put(paths, f"{base}/{{uuid}}/restore", "post", tag, sec, {"operationId": f"restore_{entity}", "summary": f"Restore a soft-deleted {label}", "parameters": [UUID_PARAM], "responses": {"200": {"description": f"{label} restored"}, "404": {"description": "Not found"}}})
    if "audit" in op_set:
        _put(paths, f"{base}/{{uuid}}/audit", "get", tag, sec, {"operationId": f"get_{entity}_audit", "summary": f"Audit history for a {label}", "parameters": [UUID_PARAM], "responses": {"200": {"description": "Audit entries"}}})
    if "duplicate" in op_set:
        schema = {"type": "object", "required": ["uuids"], "properties": {"uuids": {"type": "array", "items": {"type": "string", "format": "uuid"}}}}
        _put(paths, f"{base}/duplicate", "post", tag, sec, {"operationId": f"duplicate_{entity}", "summary": f"Duplicate {tag}", "requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}, "responses": {"200": {"description": "Duplicated entities"}}})
    if "bulk_delete" in op_set:
        _put(paths, f"{base}/bulk-delete", "post", tag, sec, {"operationId": f"bulk_delete_{tag}", "summary": f"Bulk soft-delete {tag}", "responses": {"200": {"description": "Bulk delete result"}}})
    if "bulk_restore" in op_set:
        _put(paths, f"{base}/bulk-restore", "post", tag, sec, {"operationId": f"bulk_restore_{tag}", "summary": f"Bulk restore {tag}", "responses": {"200": {"description": "Bulk restore result"}}})
    if "bulk_update" in op_set:
        schema = {"type": "object", "required": ["items", "set"], "properties": {"items": {"type": "array", "maxItems": 100, "items": {"type": "object", "required": ["uuid"], "properties": {"uuid": {"type": "string", "format": "uuid"}, "version": {"type": "integer"}}}}, "set": {"type": "object", "description": "Columns applied to every item — update-editable columns only"}}}
        _put(paths, f"{base}/bulk-update", "post", tag, sec, {
            "operationId": f"bulk_update_{tag}", "summary": f"Bulk update {tag}",
            "description": "Apply-to-all patch: the same `set` of column values is applied to every item (per-row optimistic concurrency on `version`). Atomic — all-or-nothing; failures report per-row diagnostics (stale/vanished/incoherent).",
            "requestBody": {"required": True, "content": {"application/json": {"schema": schema}}},
            "responses": {"200": {"description": "Bulk update result"}, "400": {"description": "Validation error"}, "404": {"description": "Rows vanished"}, "409": {"description": "Version conflict — extra.issues carries the conflicting rows"}},
        })
    return paths


def build_openapi_spec(*, info: dict, paths: dict, server_url: str | None = None, tags: list[dict] | None = None) -> dict[str, Any]:
    spec: dict[str, Any] = {"openapi": "3.1.0", "info": info}
    if server_url:
        spec["servers"] = [{"url": server_url, "description": "Local development server"}]
    spec["security"] = [{"bearerAuth": []}, {"apiKey": []}]
    if tags:
        spec["tags"] = tags
    spec["paths"] = paths
    spec["components"] = {"securitySchemes": {
        "bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT", "description": "OAuth 2.1 Bearer token from the Primebrick backend."},
        "apiKey": {"type": "apiKey", "in": "header", "name": "X-API-Key", "description": "API key for service-to-service authentication."},
    }}
    return spec


def make_openapi_handler(spec: dict[str, Any]):
    body = ext_json_dumps(spec)

    async def handler(req, res):
        if req.path == "/api/v1/openapi.json" and req.method == "GET":
            res.write_head(200, {"Content-Type": "application/json"})
            res.end(body)
            return True
        return False

    from .rpc_router import ROUTE_FACTORY_BRAND

    setattr(handler, ROUTE_FACTORY_BRAND, True)
    return handler
