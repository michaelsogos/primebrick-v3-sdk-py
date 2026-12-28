# primebrick-sdk (python)

Python implementation of the Primebrick microservice SDK — the mirror of
`@primebrick/sdk`. The platform runtime every Python brick boots on:
boot orchestration, service registration, configuration, authentication,
HTTP routing, OpenAPI serving, NATS wiring, health, graceful shutdown.

## What lives here

- **create_microservice** — the single boot entry point: fifteen wired
  stages from closed-set env preflight to registration, contractual order.
- **service registration** — enrolment in the platform registry with
  entities, events, nav and capabilities; heartbeats, re-registration on
  gateway restart, unregister on shutdown.
- **HTTP surface** — entity CRUD routes derived from declarations, OpenAPI
  generated from the same source: the spec can never drift from the routes.
- **configuration** — database-backed config entries with hot reload;
  boot-time env is a closed set.
- **authentication & authorization** — gateway-resolved identity, RBAC per
  operation, MFA step-up: enforced by the route factory construction.
- **health & degradation** — truthful health reporting; degraded migrations
  wall domain traffic to typed 503 while liveness keeps serving.

## Who needs this

Every Python brick. You almost never consume it piecemeal — the boilerplate
brick is the consumption shape: clone it, declare your entities and routes,
and the SDK does the rest.

## Contract

Measured byte-exact against the language-neutral golden vectors of
`primebrick-v3-fabric-spec`; never assumed, never approximated.
