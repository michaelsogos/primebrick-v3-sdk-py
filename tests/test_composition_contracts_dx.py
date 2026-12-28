"""W-TYPES.1 — runtime construction enforcement of the composition contracts.

The static tribunal (fabric-spec types-composition-authoring) measures the
mypy half. This suite measures the runtime half: python dataclass
constructors enforce shape AT CONSTRUCTION — the enforcement-over-verification
doctrine the reference cannot even express (TS types erase at runtime).
Garbage must die at the constructor/factory, never at the first request.
"""

import unittest

from primebrick_sdk.service_routes import (
    EntityPermissions,
    EntityRouteDecl,
    EntitySchemas,
    EntitySpec,
    ServiceInfo,
    ServiceRoutesInput,
    ServiceTag,
    make_service_routes,
)


class _Service:
    async def list(self, query):
        return {"items": []}

    async def get(self, uuid):
        return {}

    async def create(self, body):
        return {}

    async def update(self, uuid, body):
        return {}

    async def delete(self, uuid, version, reasons=None):
        return {}

    async def restore(self, uuid, version, reasons=None):
        return {}

    async def audit(self, uuid, page, limit):
        return {}


def _valid_decl():
    return EntityRouteDecl(
        entity_name="customer",
        service=_Service(),
        permissions=EntityPermissions(list=["_authenticated_user"]),
    )


class TestEntityPermissionsConstruction(unittest.TestCase):
    def test_valid_construction(self):
        perms = EntityPermissions(list=["_authenticated_user"], create=["a"], delete=False)
        self.assertEqual(perms.list, ["_authenticated_user"])
        self.assertEqual(perms.delete, False)

    def test_unknown_action_rejected_at_construction(self):
        with self.assertRaises(TypeError):
            EntityPermissions(destroy_all=["a"])

    def test_non_list_non_bool_value_rejected(self):
        with self.assertRaises(TypeError):
            EntityPermissions(list="_authenticated_user")

    def test_to_router_vocabulary_carries_only_declared(self):
        perms = EntityPermissions(list=["_authenticated_user"], delete=False)
        vocab = perms.to_router_vocabulary()
        self.assertEqual(vocab, {"list": ["_authenticated_user"], "delete": False})
        self.assertNotIn("meta", vocab)


class TestEntityRouteDeclConstruction(unittest.TestCase):
    def test_valid_construction_minimal(self):
        decl = _valid_decl()
        self.assertEqual(decl.entity_name, "customer")
        self.assertIsNone(decl.meta)

    def test_unknown_kwarg_rejected(self):
        with self.assertRaises(TypeError):
            EntityRouteDecl(
                entity_name="customer",
                service=_Service(),
                permissions=EntityPermissions(),
                entityName="camelCase leak",
            )

    def test_missing_required_rejected(self):
        with self.assertRaises(TypeError):
            EntityRouteDecl(entity_name="customer", service=_Service())

    def test_permissions_must_be_typed_object(self):
        with self.assertRaises(TypeError):
            EntityRouteDecl(
                entity_name="customer",
                service=_Service(),
                permissions={"list": ["_authenticated_user"]},
            )

    def test_spec_wrong_type_rejected(self):
        with self.assertRaises(TypeError):
            EntityRouteDecl(
                entity_name="customer",
                service=_Service(),
                permissions=EntityPermissions(),
                spec={"tag": "customers"},
            )

    def test_frozen_after_construction(self):
        decl = _valid_decl()
        with self.assertRaises(Exception):
            decl.entity_name = "mutated"


class TestEntitySchemasConstruction(unittest.TestCase):
    def test_validators_must_be_callable(self):
        with self.assertRaises(TypeError):
            EntitySchemas(create_body={"entity": {}})

    def test_valid_construction(self):
        schemas = EntitySchemas(create_body=lambda raw: {"entity": {}})
        self.assertTrue(callable(schemas.create_body))


class TestServiceRoutesInputEnforcement(unittest.TestCase):
    def test_make_service_routes_rejects_raw_dict(self):
        """The exact sin this wave kills — never accepted again, caught
        at construction rather than drifting into invisible misbehavior."""
        with self.assertRaises(TypeError):
            make_service_routes({"info": {"title": "X", "version": "1"}, "schemas": ["x"], "entities": []})

    def test_make_service_routes_rejects_untyped_entity_entries(self):
        with self.assertRaises(TypeError):
            make_service_routes(
                ServiceRoutesInput(
                    info=ServiceInfo(title="X", version="1"),
                    schemas=["x"],
                    entities=[{"entity_name": "customer"}],
                )
            )

    def test_input_entities_must_be_sequence(self):
        with self.assertRaises(TypeError):
            ServiceRoutesInput(info=ServiceInfo(title="X", version="1"), schemas=["x"], entities="not-a-list")

    def test_composes_with_typed_input(self):
        handler = make_service_routes(
            ServiceRoutesInput(
                info=ServiceInfo(title="X", version="1"),
                schemas=["x"],
                entities=[_valid_decl()],
                tags=[ServiceTag(name="customers", description="d")],
            )
        )
        self.assertTrue(callable(handler))
        self.assertIn("openapi", getattr(handler, "spec", {}))


class TestRpcRouteVocabularyEnforcement(unittest.TestCase):
    def test_method_vocabulary_enforced_at_construction(self):
        from primebrick_sdk.rpc_router import RpcRoute

        async def handler(ctx):
            return {}

        with self.assertRaises(Exception):
            RpcRoute("FETCH", "/api/v1/actions/x", handler)

    def test_auth_vocabulary_enforced(self):
        from primebrick_sdk.rpc_router import RpcRoute

        async def handler(ctx):
            return {}

        with self.assertRaises(Exception):
            RpcRoute("GET", "/api/v1/actions/x", handler, auth="maybe")


if __name__ == "__main__":
    unittest.main()
