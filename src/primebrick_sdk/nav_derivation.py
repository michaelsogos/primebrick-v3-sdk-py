"""nav_derivation — the facade wire: the SAME entity declarations that build
the routes also derive the module's navigation leaves, so an entity can never
be served-but-invisible again.

Python mirror of `@primebrick/sdk` `http/derive-entity-nav.ts`. Recognition
is structural, never import-based: the service object exposes the entity
class's derived markers as attributes — `relation_facet`/`dict_facet`/
`table_name` — mirroring the getters dal-pg exposes on every TS
DomainService.

    service["relation_facet"]  -> NEVER a leaf — bridge/edge entities (the
                                  CRUD API stays for machine consumers)
    service["dict_facet"]      -> one `dict` leaf under the recursive
                                  settings/enumerators group path
    otherwise                  -> standard list leaf in the module's
                                  operational placement + `create` route when
                                  `permissions.create` is declared

Opt-out: `nav: false` on the decl — the entity keeps its routes but
contributes no leaf (the ONLY escape hatch; absence must be chosen).

Derivation is TOTAL and unconditional (user-ratified 2026-11-27): an authored
leaf is a COSMETIC override carrier only — icon/label/order/default merge
onto the derived leaf by href, they NEVER suppress the autowire, NEVER change
a route, NEVER change a page kind.

Fidelity rules that are contract, not style:
- object key insertion order mirrors the TS object-literal order byte-for-byte
  (the conformance comparison is key-order sensitive)
- error messages are byte-exact the reference text — they are measured golden
  output, em-dashes included (a candidate divergence — python facet guidance
  vs dal-pg getter references — is ledgered for user decision, never
  silently resolved)
"""

from primebrick_core.nav_tree import NavTreeError, upsert_nav_leaf

__all__ = ["derive_entity_nav", "derived_nav_group_factory", "cosmetic_nav_merge", "NavDerivationError", "NavTreeError"]


class NavDerivationError(Exception):
    """Construction error of the derivation — carries js_name so the
    conformance testee formats it exactly like the reference `Error:` prefix."""

    js_name = "Error"


def derived_nav_group_factory(module_ns):
    """The structural group-label conventions — the ONLY labels the derivation
    may invent, because they belong to structure, never to entities: settings
    is module-namespaced, enumerators/operational_area are shared platform
    keys, authored custom groups follow the `<module>.nav.groups.<id>`
    convention. Key insertion order mirrors the reference literal exactly."""

    def make_group(group_id, _path_slice):
        group = {"kind": "group", "id": group_id}
        if group_id == "settings":
            group["label_key"] = f"{module_ns}.settings.nav.label"
        elif group_id == "enumerators":
            group["label_key"] = "app.nav.enumerators"
        elif group_id == "operational_area":
            group["label_key"] = "app.nav.groups.operational_area"
        else:
            group["label_key"] = f"{module_ns}.nav.groups.{group_id}"
        if group_id == "settings":
            group["icon"] = "settings"
        elif group_id == "enumerators":
            group["icon"] = "tables-dictionary"
        group["children"] = []
        return group

    return make_group


def cosmetic_nav_merge(existing, incoming):
    """The cosmetic merge policy (user-ratified 2026-11-27): the DERIVED leaf
    owns structure — id, href, sidebar semantics; the AUTHored leaf contributes
    ONLY cosmetics — label_key/icon/order/default. Insertion order mirrors the
    reference spread semantics: incoming keys first, overrides replace in
    place or append in declaration order."""
    merged = dict(incoming)
    if existing.get("label_key"):
        merged["label_key"] = existing["label_key"]
    if existing.get("icon"):
        merged["icon"] = existing["icon"]
    if existing.get("order") is not None:
        merged["order"] = existing["order"]
    if existing.get("default") is not None:
        merged["default"] = existing["default"]
    return merged


def _create_form_fields(decl):
    """Columns editable on a create surface — class-derived semantics decide,
    never authored placement: audit stamps (`audited`), DB-filled keys
    (`managed`) and read-only materializations (`kind`) are never client-
    supplied; `immutable` IS editable on create so it stays. Ordered by the
    column's meta `order`."""
    meta = decl.meta or {}
    columns = meta.get("columns")
    if not columns:
        return []
    uid = meta.get("uid")
    editable = [
        c for c in columns
        if not c.get("audited")
        and not c.get("managed")
        and not c.get("kind")
        and not c.get("hidden")
        and c.get("key") != uid
        and c.get("key") != "version"
    ]
    editable.sort(key=lambda c: c.get("order") or 0)
    return [{"key": c["key"]} for c in editable]


def derive_entity_nav(decls, nav, opts):
    """Mirror of deriveEntityNav — consumes the snake_case wire-shaped
    documents natively (decls are typed EntityRouteDecl objects, the
    declaration vocabulary is snake_case throughout)."""
    if not nav or len(decls) == 0:
        return nav
    primary = (nav.get("route_prefixes") or [None])[0]
    if not primary:
        return nav
    suppressed = opts.get("suppress_entities") or set()
    make_group = derived_nav_group_factory(opts["module_code"])
    # Self-rooted <=> the collapsed single-segment primary prefix — the exact
    # structure the enrollment validator derives. Shared-system modules carry
    # a two-segment prefix (`/system/job`) by the same contract.
    self_rooted = primary == f"/{opts['module_code']}"
    tree = list(nav.get("nav") or [])
    routes = list(nav.get("routes") or [])

    def operational_path(meta_path):
        """Operational placement for standard entities — precedence step 3."""
        if meta_path and len(meta_path) > 0:
            return list(meta_path)
        if nav.get("default_operational_group"):
            return [nav["default_operational_group"]]
        return ["operational_area"] if self_rooted else []

    def upsert(leaf, group_path):
        nonlocal tree
        tree = upsert_nav_leaf(tree, leaf, {"group_path": group_path, "make_group": make_group, "merge": cosmetic_nav_merge})

    for decl in decls:
        if decl.nav is False:
            continue
        if decl.entity_name in suppressed:
            continue
        svc = decl.service
        if getattr(svc, "relation_facet", None) is not None:
            continue
        table = getattr(svc, "table_name", None)
        if not table:
            raise NavDerivationError(
                f'deriveEntityNav: entity "{decl.entity_name}" exposes no service.tableName — '
                "the nav derivation builds leaf paths from it. Expose the getter (dal-pg DomainService does) "
                "or opt out explicitly with nav:false on the decl"
            )
        is_dict = getattr(svc, "dict_facet", None) is not None
        meta = decl.meta or {}
        navigation = meta.get("navigation") or {}
        meta_group_path = navigation.get("group_path")
        if is_dict:
            settings_prefix = f"{primary}/settings"
            # `@ReasonOf` companions get the VERTICAL path by construction
            # (TIC-26, user-ratified): owner -> field -> kind, never a monster
            # flat slug; non-companions never get a vertical one.
            companion = getattr(svc, "reason_companion_facet", None)
            if companion:
                kind_leaf = "reasons" if companion.get("kind") == "vocab" else "reason_graphs"
                href = f"{settings_prefix}/{companion['owner_table']}/{companion['parent_field']}/{kind_leaf}"
            else:
                href = f"{settings_prefix}/{table}"
            # the label belongs to the ENTITY, never to its placement — one
            # canonical key shape (`<module>.<table>.nav`) everywhere.
            label_key = f"{opts['module_code']}.{table}.nav"
            upsert(
                {"id": table, "label_key": label_key, "href": href},
                list(meta_group_path) if meta_group_path and len(meta_group_path) > 0 else ["settings", "enumerators"],
            )
            if not any(r.get("route") == href for r in routes):
                routes.append({"route": href, "kind": "dict", "entity": decl.entity_name, "label_key": label_key})
            continue
        # Standard entity — list leaf in the operational placement; create when
        # the permission is declared (presence registers the route — the leaf
        # never outlives the surface it points at).
        permissions = decl.permissions
        if permissions.list is None or permissions.list is False:
            continue
        label_key = f"{opts['module_code']}.{table}.nav"
        list_href = f"{primary}/{table}"
        placement = operational_path(meta_group_path)
        upsert({"id": table, "label_key": label_key, "href": list_href}, placement)
        if permissions.create is not None and permissions.create is not False:
            # The create leaf ALWAYS follows the route's fate (user-ratified
            # 2026-11-27). Placement: POPOVER-ONLY — `sidebar:false` is derived
            # structure, never authored-overridable.
            create_href = f"{list_href}/create"
            upsert(
                {"id": f"{table}-create", "label_key": f"{opts['module_code']}.{table}.nav.create", "href": create_href, "sidebar": False},
                placement,
            )
        if not any(r.get("route") == list_href for r in routes):
            routes.append({"route": list_href, "kind": "list", "entity": decl.entity_name, "label_key": label_key})
        if permissions.create is not None and permissions.create is not False:
            create_href = f"{list_href}/create"
            if not any(r.get("route") == create_href for r in routes):
                fields = _create_form_fields(decl)
                routes.append({
                    "route": create_href,
                    "kind": "create",
                    "entity": decl.entity_name,
                    "label_key": f"{opts['module_code']}.{table}.nav.create",
                    "page_props": {"form": {"fields": fields}},
                })

    result = dict(nav)
    result["nav"] = tree
    result["routes"] = routes
    return result
