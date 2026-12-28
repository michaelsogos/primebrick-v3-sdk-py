"""entity_meta.py — the test_item entity-meta derivation chain (W1.3b).

The hand-transcribed literal is dead. What the testees serve is now COMPUTED
through the same machinery chain the TS reference runs:

    authored UX fragment + entity declaration
      -> with_column_constraints   (the merge — primebrick-dal meta machinery)
      -> assemble_meta             (display_name / collaboration / actions —
                                    the entity-router serving assembly)
      -> undefined-key stripping   (what JSON.stringify does to `undefined`
                                    values the merge carries — the served wire
                                    never shows them)

The inputs are declaration-as-data mirrors of the TS brick sources — exactly
what a python brick author would write, never the merged output:

  * TEST_ITEM_ENTITY_DECL mirrors boilerplate `test_item_entity.ts` in the
    dal-py declaration vocabulary — Deletable(Auditable(EntityBase)) mixin
    chain first (decorator registration order: audit columns, then deletable,
    then the class body), @Ref("user_profile") on the audit actors, the uuid
    @Key with its uuidv7() pin, name @Unique length-bound varchar.
  * TEST_ITEM_AUTHORED mirrors `test-item.meta.ts` — the three domain column
    rows plus table defaults, nothing else.
  * TEST_ITEM_ROUTER_CONFIG mirrors `entities-route.ts` — read/write sentinel
    permissions the brick declares on the router.

Byte proof: the conformance surfaces (entity-meta, http-crud) measure the
served bytes — they must not move by a single byte.
"""

from __future__ import annotations

try:
    from primebrick_dal.entity import Column, EntityDecl
    from primebrick_dal.meta_merge import with_column_constraints
except ImportError:  # sibling-dal resolution seam — same pattern as rpc_router/http_server
    import sys
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[3] / "primebrick-v3-dal-py" / "src"))
    from primebrick_dal.entity import Column, EntityDecl
    from primebrick_dal.meta_merge import with_column_constraints

from .entity_router import assemble_meta, op_permissions, ENTITY_ACTIONS

# ─── entity declaration — mirror of boilerplate test_item_entity.ts ─────────
# Column order is the decorator REGISTRATION order, not the class-body order:
# the mixin chain classes are defined before the entity body — Auditable
# (created_at/created_by/updated_at/updated_by/version), then Deletable
# (deleted_at/deleted_by), then the TestItemEntity body (uuid, name, note,
# enabled). The merged column sequence is byte-contract on exactly this.
TEST_ITEM_ENTITY_DECL = EntityDecl(
    entity_class="TestItemEntity",
    table="test_items",
    schema="boilerplate",
    columns=(
        # Auditable mixin — created_by/updated_by carry @Ref("user_profile")
        Column("created_at", "timestamptz", nullable=False, audit="created_at"),
        Column("created_by", "text", nullable=False, audit="created_by", ref_entity="user_profile"),
        Column("updated_at", "timestamptz", nullable=False, audit="updated_at"),
        Column("updated_by", "text", nullable=False, audit="updated_by", ref_entity="user_profile"),
        Column("version", "int4", nullable=False, audit="version"),
        # Deletable mixin — deleted_by carries @Ref("user_profile")
        Column("deleted_at", "timestamptz", nullable=True, deletable="deleted_at"),
        Column("deleted_by", "text", nullable=True, deletable="deleted_by", ref_entity="user_profile"),
        # class body — uuid @Key pgType uuid (uuidv7() pin), name @Unique
        # length-bound varchar, note plain nullable text, enabled plain boolean
        Column("uuid", "uuid", key=True, nullable=False),
        Column("name", "varchar", length=120, nullable=False, unique=True),
        Column("note", "text", nullable=True),
        Column("enabled", "boolean", nullable=False),
    ),
    domain_columns=("name", "note", "enabled"),
)

# ─── authored fragment — mirror of boilerplate test-item.meta.ts ────────────
# The brick author writes exactly this: the domain column rows (key, label_key,
# type, order) plus table defaults. Every infrastructure column is machinery-
# derived, never authored — "updated_at is NOT declared — auto-derived like
# every other entity".
TEST_ITEM_AUTHORED = {
    "entity": "test_item",
    "translation_key": "test_item",
    "entities_ns": "boilerplate",
    "uid": "uuid",
    "display_field": "name",
    "columns": [
        {"key": "name", "label_key": "boilerplate.entities.test_item.fields.name", "type": "text", "order": 10},
        {"key": "note", "label_key": "boilerplate.entities.test_item.fields.note", "type": "text", "order": 20},
        {"key": "enabled", "label_key": "boilerplate.entities.test_item.fields.enabled", "type": "boolean", "order": 30},
    ],
    "table": {
        "default_view": "table",
        "default_sort": {"key": "updated_at", "dir": "desc"},
        "default_page_size": 25,
        "page_size_options": [10, 25, 50],
    },
}

# ─── router declaration — mirror of boilerplate entities-route.ts ───────────
# readPerms = [AUTHENTICATED_USER], writePerms = [AUTHENTICATED_ADMIN]; the
# registered ops are exactly the permission-declared ones (purge/export/
# duplicate undeclared → no route → enabled:false in the served actions).
_READ = ["_authenticated_user"]
_WRITE = ["_authenticated_admin"]


def _strip_undefined(node):
    """The JSON.stringify projection: keys carrying `undefined` in the merged
    meta never reach the wire. The python merge mirrors undefined as None —
    stripping None-valued keys reproduces the served shape byte-exactly. The
    meta vocabulary carries no genuine null values, so the conflation is
    exact on every measured surface."""
    if isinstance(node, dict):
        return {k: _strip_undefined(v) for k, v in node.items() if v is not None}
    if isinstance(node, list):
        return [_strip_undefined(v) for v in node]
    return node


def derive_entity_meta(authored: dict, entity_decl, router_config: dict) -> dict:
    """The full derivation chain — (authored fragment, entity declaration,
    router declaration) -> the served entity meta. This is what a python brick
    composes; the router consumes the result, never a hand-transcribed copy."""
    merged = with_column_constraints(authored, entity_decl)
    cfg = dict(router_config)
    cfg["meta"] = merged
    # registered ops are permission-derived — the same computation the router
    # factory runs at construction (op_permissions non-None -> route exists).
    registered = {
        action
        for action in ENTITY_ACTIONS
        if op_permissions(cfg, action) is not None
    }
    return _strip_undefined(assemble_meta(cfg, registered))


def _test_item_router_config() -> dict:
    """Mirror of the boilerplate entities-route.ts declaration — the service
    is NOT audit-trailed (collaboration enabled:false derives from exactly
    this), the sentinel split is the brick author's read/write boundary."""
    return {
        "entity_name": "test_item",
        "service": {"auditable": False},
        "permissions": {
            "meta": _READ, "list": _READ, "get": _READ,
            "create": _WRITE, "update": _WRITE,
            "delete": _WRITE, "restore": _WRITE, "audit": _WRITE,
            "bulkDelete": _WRITE, "bulkRestore": _WRITE, "bulkUpdate": _WRITE,
        },
    }


TEST_ITEM_META = derive_entity_meta(TEST_ITEM_AUTHORED, TEST_ITEM_ENTITY_DECL, _test_item_router_config())
