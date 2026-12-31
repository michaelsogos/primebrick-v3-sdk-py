"""create_microservice — python mirror of the sdk boot orchestrator.

Measured-contract scope: the boot ordering, config/auth/vault/NATS wiring,
migration degraded gate with heartbeat-driven remediation, deferred memoized
on_ready, factory-brand route enforcement, registration and graceful shutdown
exactly as the boot-orchestration golden surface measures them. Docs-pack
emission, telemetry pipelines and cache wiring are TS build-time/deployment
concerns outside the measured surface.
"""

import asyncio
import os
import sys
from typing import Any, Awaitable, Callable

from .auth_config import init_auth_config, load_auth_config
from .config_loader import ConfigLoader
from .env_validator import require_env
from .graceful_shutdown import GracefulShutdown
from .http_server import HealthCheck, create_http_server
from .logger import logger
from .message_key_provider import MessageKeyProvider, set_message_key_provider
from .nav_derivation import derive_entity_nav
from .rpc_router import compose_route_handlers
from .secret_vault import SecretVaultReader
from .service_registrar import ServiceRegistrar
from .shared_config import fetch_shared_config


class MigrationState:
    def __init__(self) -> None:
        self.degraded = False
        self.result: dict[str, Any] | None = None
        self.last_error: str | None = None


def _degraded_problem(service_name: str) -> dict[str, Any]:
    return {
        "type": "https://primebrick.io/errors/db_migration_failed",
        "title": "Service Unavailable",
        "status": 503,
        "detail": (
            f"service '{service_name}' is degraded — a database migration failed; "
            "an admin can remediate via /api/v1/system/db-migration"
        ),
        "internal_code": "DB_MIGRATION_FAILED",
    }


async def create_microservice(
    *,
    service_name: str,
    service_display_name: str,
    service_description: str,
    icon: str,
    icon_type: str,
    schemas: list[str],
    part_of: str,
    env_schema: dict[str, Any] | None,
    init_dal: Callable[[], Any],
    dal_close: Callable[[], Awaitable[None]],
    dal_pool: Callable[[], Any],
    config_repository_adapter: Callable[[], Any],
    auth_config_port: Callable[[], Any],
    health_check_port: Callable[[], Any],
    route_handler: Any,
    internal_provenance: str,
    endpoints: dict[str, str],
    nav: dict[str, Any] | None = None,
    db_patches: dict[str, Any] | None = None,
    db_banner: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    on_ready: Callable[[], Awaitable[None]] | None = None,
    mesh_sync_port: Callable[[], Awaitable[None]] | None = None,
    sequence_revive: dict[str, Any] | None = None,
) -> dict[str, Any]:
    logger.info(f"Starting {service_name} microservice...", {"tags": ["core"]})

    # 1. closed-set env preflight — before any side effect.
    require_env(env_schema or {})

    schema = schemas[0]
    migration_state = MigrationState()
    shutdown = GracefulShutdown()

    # 2. DAL init — first boot side effect.
    init_dal()  # standards-exempt: dal-gateway — boot orchestrator invokes the injected port; this IS the sanctioned seam

    if db_banner is not None:
        try:
            banner = await db_banner()
            logger.done(f"{banner['name']} {banner.get('version') or 'unknown'} connected ({banner['url']})", {"tags": ["core"]})
        except Exception:
            logger.warn("Database banner probe failed (connection up? /health will report)", {"tags": ["core"]})

    # 3. migration step — before ANY config table read.
    engine = None
    if db_patches is not None:
        engine = db_patches["engine"]
        result = await engine.run_migrations({})
        migration_state.result = result if isinstance(result, dict) else vars(result)
        failed = migration_state.result.get("failed") or []
        migration_state.degraded = bool(migration_state.result.get("degraded")) or bool(failed)
        if failed:
            migration_state.last_error = failed[0].get("error")

    # 4. module configuration — from the scripted config repository port.
    repo = config_repository_adapter()
    loader = ConfigLoader(repo)
    try:
        loaded = await loader.load()
        logger.done(f"Module configuration loaded — {len(loaded)} keys found ({schema}.config_entries)", {"tags": ["core"]})
    except Exception as error:
        logger.error("Failed to load config (non-fatal — table may be empty)", {"tags": ["core"], "error": str(error)})
        raise
    nats_url = loader.require("nats_url")
    # Advertise truth composition (mirror of the reference create-microservice.ts:763-774):
    # the registered base_url is DEPLOYMENT truth, not service truth — two instances of
    # the same service share the config row yet MUST advertise distinct reachable
    # addresses. Derivation order:
    #   (1) PRIMEBRICK_ADVERTISE_URL — orchestrator-injected deployment truth.
    #       Boot-construction env, same sanctioned class as DATABASE_URL: the container
    #       cannot learn its own reachable address from inside, so whoever created the
    #       container declares it.
    #   (2) the shared config row `service_base_url` (legacy static shape).
    service_base_url = os.environ.get("PRIMEBRICK_ADVERTISE_URL") or loader.require("service_base_url")
    be_base_url = loader.require("be_base_url")
    http_port = int(loader.require("http_port"))

    # 5. auth settings.
    init_auth_config(auth_config_port())
    try:
        await load_auth_config()
        logger.done("Auth settings resolved", {"tags": ["core"]})
    except Exception as error:
        logger.error("Failed to load auth config (non-fatal — config table may be empty)", {"tags": ["core"], "error": str(error)})
        raise

    # 6. vault boot refresh — tolerant by construction: key material absence
    # must not wall the boot; sealing fails closed at first traffic instead.
    # The process-level singleton is set UNCONDITIONALLY exactly like the
    # reference — the reactive debounced self-heal closes the gap on first
    # traffic through the one shared injection point.
    # wave-5 custody: the reader carries a live mesh RAM view — raw rows pass
    # through unchanged (graduation window), wrapped rows open in memory and
    # never anywhere else. The store is empty here (redis wires at step 8):
    # the post-redis sync below fills it and the provider re-reads then —
    # the boot-tolerant refresh already absorbs the gap. Mirror of the
    # reference create-microservice.ts fabric-key mesh wiring.
    from .kms_mesh import MeshRootStore

    fabric_key_mesh_store = MeshRootStore()
    reader = SecretVaultReader(dal_pool(), "system", mesh_store=fabric_key_mesh_store)
    provider = MessageKeyProvider(lambda: reader.read_generations("global", "service_message_key_material"))
    try:
        await provider.refresh()
    except Exception:
        logger.warn("fabric message-key material not readable yet — reactive self-heal will retry on first traffic", {"tags": ["core"]})
    set_message_key_provider(provider)

    # 7. NATS connect.
    import nats

    nc = await nats.connect(nats_url)

    # wave-4 runtime certification — the holder cell lives ahead of the mesh
    # rotation subscription so the re-enroll hook can reference it; the holder
    # itself is created at registration time when the manifest is present.
    runtime_identity_cell: dict[str, Any] = {"value": None}

    # 7b. vault rotation hints — metadata-only broadcast on the dedicated
    # subject: the correct consumer reaction is a direct-DAL re-read, never a
    # secret.get fetch. Unqueued broadcast: every instance must refresh its
    # key window. Hint loss is irrelevant by construction — the provider's
    # reactive debounced self-heal re-reads on the first message that meets
    # a generation it does not know. (Reference: create-microservice.ts
    # VAULT_SUBJECTS.ROTATED subscription — contract subject secret_vault.rotated.)
    from .service_registrar import decode_inbound_message

    async def _on_vault_rotated(msg: Any) -> None:
        if provider is None:
            return
        try:
            hint = decode_inbound_message(provider, msg.data)
        except Exception:
            # malformed or unauthenticated traffic is a no-op, never a trigger
            return
        if not isinstance(hint, dict):
            return
        if hint.get("scope") == "global" and hint.get("name") == "service_message_key_material":
            # bare-await — reference fidelity (create-microservice.ts): a failed
            # refresh surfaces in the subscription callback exactly like the TS
            # counterpart; the reactive self-heal remains the safety net either way.
            await provider.refresh()

    await nc.subscribe("secret_vault.rotated", cb=_on_vault_rotated)
    await nc.flush()

    # 7c. mesh rotation hints — metadata-only broadcast on the galahad
    # subjects (mirror of the reference rotation-sweep-wiring.ts:92-98):
    # the correct consumer reaction is a re-pull of the rendezvous, never a
    # material fetch — key material NEVER travels the bus. Fire-and-forget
    # convergence: a lost hint is irrelevant by construction because the
    # watchdog re-syncs on interval and the next hint re-pulls.
    if mesh_sync_port is not None:
        async def _on_mesh_rotation(msg: Any) -> None:
            try:
                await mesh_sync_port()
            except Exception as sync_err:
                logger.warn(f"mesh re-sync on rotation hint failed — watchdog converges: {sync_err}", {"tags": ["core", "fle"]})
            # wave-4: the certificate pins the mesh generation at issuance —
            # re-enroll the same boot key against the new generation (mirror
            # of the reference re-enroll-on-rotation wiring). Absent holder
            # (unsigned artifact) the hook is a no-op by construction.
            holder = runtime_identity_cell.get("value")
            if holder is not None:
                holder.reenroll()

        await nc.subscribe("galahad.rotation_committed", cb=_on_mesh_rotation)
        await nc.subscribe("galahad.rotation_retired", cb=_on_mesh_rotation)
        await nc.flush()

    # 7d. entity-events emission wiring (W-EV.1) — mirror of the reference
    # wireEntityEventEmission onConnect effects: ensure the ENTITY_EVENTS
    # stream, bind the emission port over the process key provider, install
    # the singleton every service composition reads. Tolerant by construction
    # — a failed ensure never walls the boot; emission retries honestly at
    # first traffic and the vault reactive self-heal closes key gaps.
    try:
        from .nats_events import wire_entity_events

        await wire_entity_events(nc, dal_pool(), service_code=service_name)
    except Exception as evt_err:
        logger.warn(f"entity-events wiring failed at boot — writes stay eventless until a restart: {evt_err}", {"tags": ["core"]})

    # 8. shared config — best effort. The redis singleton wires here (mirror of
    # the reference initCacheFromSharedConfig inside the factory boot): the FLE
    # mesh rendezvous consumes it through get_redis_client() — best-effort by
    # construction, a failed connect never walls the boot.
    try:
        shared = await fetch_shared_config(nc, provider)
        global_keys = [k for k in ("redis_url", "telemetry") if isinstance(shared, dict) and shared.get(k)]
        logger.done(
            f"Global configuration received from BE — {len(global_keys)} keys found ({', '.join(global_keys) or 'none'})",
            {"tags": ["core"]},
        )
        redis_url = shared.get("redis_url") if isinstance(shared, dict) else None
        if redis_url:
            from .redis_client import create_redis_client

            try:
                # sync-shaped client (port decision — the mesh machinery is
                # sync); the connect ping is milliseconds-fast, dispatched
                # through to_thread like every blocking call in the brick.
                await asyncio.to_thread(create_redis_client, redis_url)
                logger.done("Redis connected (mesh rendezvous channel)", {"tags": ["core"]})
            except Exception as redis_err:
                logger.warn(f"Redis connection failed — mesh sync stays fail-closed: {redis_err}", {"tags": ["core"]})
    except Exception:
        pass

    # 8b. wave-5 custody — mesh sync for the fabric-key reader as soon as the
    # redis rendezvous is reachable (mirror of the reference post-cache sync
    # in create-microservice.ts). Write-capable ports when the pool exposes
    # the raw connection: the collective-memory watchdog keeps the view
    # convergent for the process lifetime. Tolerant by construction: no
    # redis/no mesh yet = raw rows still read fine, wrapped rows retry at
    # the next sync occasion (rotation hint or brick-owned re-sync).
    try:
        from .redis_client import get_redis_client

        redis = get_redis_client()
        if redis is not None:
            from .kms_mesh import anchor_exists_pg, max_anchor_generation_pg, sync_mesh_from_infra

            raw_conn = getattr(dal_pool(), "raw", None)

            def _run_fabric_key_mesh_sync():
                def pg_execute(sql, params):
                    cur = raw_conn.execute(sql, params)
                    if cur.description is None:
                        return []
                    cols = [d.name if hasattr(d, "name") else d[0] for d in cur.description]
                    return [dict(zip(cols, row)) for row in cur.fetchall()]

                ports = {}
                if raw_conn is not None:
                    ports["redis_set_nx"] = lambda key, value: bool(redis.set(key, value, nx=True))
                    ports["max_anchor_generation"] = lambda: max_anchor_generation_pg(pg_execute)
                    anchor_probe = lambda: anchor_exists_pg(pg_execute)
                else:
                    anchor_probe = lambda: False
                return sync_mesh_from_infra(
                    fabric_key_mesh_store,
                    lambda key: redis.get(key),
                    anchor_probe,
                    **ports,
                )

            outcome = await asyncio.to_thread(_run_fabric_key_mesh_sync)
            logger.done(f"fabric-key mesh sync resolved: {outcome.get('action', outcome)}", {"tags": ["core"]})
            try:
                await provider.refresh()
            except Exception:
                pass
    except Exception as mesh_err:
        logger.warn(f"fabric-key mesh sync degraded at boot — cadence/hint convergence applies: {mesh_err}", {"tags": ["core"]})

    # 9. health assembly — db + nats checks; migration health is reported
    # on the heartbeat channel (measured: /health checks stay db+nats).
    health_port = health_check_port()

    async def db_ok() -> bool:
        try:
            return bool(await health_port.ping())
        except Exception:
            return False

    async def nats_check() -> dict:
        return {"ok": bool(getattr(nc, "is_connected", False))}

    health = HealthCheck(health_port, {"nats": nats_check})

    # 10. route composition — compose ALWAYS, so the factory-brand invariant
    # is enforced at construction for every boot, exactly like the reference.
    composed = compose_route_handlers(route_handler)

    # 11. degraded gate — domain traffic walled to 503 problem+json while the
    # migration state is degraded; health stays public before every gate.
    from .http_server import HttpResponse  # noqa: F401 — typing surface

    async def gated_handler(req, res) -> bool:
        if migration_state.degraded:
            import json as _json

            res.write_head(503, {"Content-Type": "application/problem+json"})
            res.end(_json.dumps(_degraded_problem(service_name), ensure_ascii=False))
            return True
        return await composed(req, res)

    # 12. HTTP listen — before registration, the BE may fetch openapi at once.
    server = await create_http_server(
        port=http_port,
        service_name=service_name,
        service_version=_detect_version(),
        service_url=service_base_url,
        health_check=health,
        route_handler=gated_handler,
        internal_provenance=internal_provenance,
    )

    logger.done(f"Listening on {service_base_url}", {"tags": ["core"]})

    # 13. migration recovery inside the heartbeat health path — the first
    # heartbeat is immediate, so scripted recovery needs no wall-clock wait.
    recovery_armed = {"value": False}

    async def attempt_recovery() -> None:
        if not migration_state.degraded or engine is None or not recovery_armed["value"]:
            return
        try:
            await engine.retry_failed_patches(None, schema, "system:heartbeat")
            rerun = await engine.run_migrations({})
            rerun_d = rerun if isinstance(rerun, dict) else vars(rerun)
            failed = rerun_d.get("failed") or []
            migration_state.result = rerun_d
            migration_state.degraded = bool(rerun_d.get("degraded")) or bool(failed)
            migration_state.last_error = (failed[0].get("error") if failed else None)
            if not migration_state.degraded:
                await complete_on_ready()
        except Exception:
            pass

    async def registrar_health() -> dict[str, Any]:
        await attempt_recovery()
        checks: dict[str, Any] = {
            "db": {"ok": await db_ok()},
            "nats": {"ok": bool(getattr(nc, "is_connected", False))},
        }
        migration_check: dict[str, Any] = {"ok": not migration_state.degraded}
        if migration_state.degraded and migration_state.last_error:
            migration_check["error"] = migration_state.last_error
        checks["db_migration"] = migration_check
        return {"http_healthy": all(c.get("ok") for c in checks.values()), "checks": checks}

    # 14. registration — endpoints carry auto-declared entities/events.
    entity_decls = list(getattr(route_handler, "entity_decls", None) or getattr(route_handler, "entityDecls", []) or [])
    entities = sorted(d.entity_name for d in entity_decls)
    event_emits = [{"subject": f"events.{schema}.{e}.>"} for e in entities]
    registrar_endpoints: dict[str, Any] = {"health": "/health", **endpoints}
    # Entity-nav derivation — the SAME entity decls that built the routes
    # derive the module's navigation leaves (mirror of the TS wiring at
    # create-microservice.ts: relation facets never leaf, dict under
    # settings/enumerators, standard list+create from declared permissions,
    # nav:false opt-out; authored leaves merge cosmetics only). The TS
    # builtin-nav merge is vacuous in python by construction — dal-py carries
    # no builtin entities, so the suppression set is empty and the merge is a
    # documented passthrough, never a mock. The verbatim derived object rides
    # endpoints.nav exactly like the reference — the BE merges it into module
    # meta and the routes census at enrollment.
    derived_nav = derive_entity_nav(entity_decls, nav, {"module_code": service_name, "suppress_entities": set()})
    if derived_nav:
        registrar_endpoints["nav"] = derived_nav
    if entities:
        registrar_endpoints["entities"] = entities
    registrar_endpoints["events"] = {"emits": event_emits}

    # wave-4 runtime certification (arch-module-certification §11, mirror of
    # the reference create-microservice wiring): read the signed brick manifest
    # from the artifact root — absent means unsigned artifact, observe-mode by
    # construction and nothing else happens. Present: the self-healing
    # enrollment loop starts in the background (never blocks boot, retries
    # while galahad is down, stops on typed rejection) and the registrar
    # receives the identity provider — registration and heartbeat carry the
    # proof the moment the certificate lands.
    from .runtime_identity import read_brick_manifest, start_enrollment_loop

    brick_manifest = read_brick_manifest(os.getcwd())
    identity_provider = None
    if brick_manifest is not None:
        holder = start_enrollment_loop(brick_manifest, nc, service_name)
        runtime_identity_cell["value"] = holder
        identity_provider = holder.current
        shutdown.add_cleanup(lambda: holder.stop())

    registrar = ServiceRegistrar(
        nc,
        provider,
        {
            "service_code": service_name,
            "name": service_display_name,
            "description": service_description,
            "base_url": service_base_url,
            "part_of": part_of,
            "service_version": _detect_version(),
            "icon": icon,
            "icon_type": icon_type,
            "gateway_url": be_base_url,
            "endpoints": registrar_endpoints,
            # owned schemas ride the register frame exactly like the TS
            # reference (`schemas: this.config.schemas ?? []`) — the BE
            # translations gateway discovers `<code>.translations` only for
            # services whose registry row declares them; dropping them here
            # made the brick's labels undiscoverable (404 Unknown module).
            "schemas": list(schemas),
        },
        registrar_health,
        pkg_name=f"primebrick-{service_name}",
        identity_provider=identity_provider,
    )
    try:
        await registrar.register()
    except Exception:
        pass
    registrar.start_heartbeat()
    recovery_armed["value"] = True

    # 15. graceful shutdown — cleanup chain parallel, exit code propagates.
    async def close_server() -> None:
        close = getattr(server, "close", None)
        if close is not None:
            maybe = close()
            if asyncio.iscoroutine(maybe):
                await maybe

    # 15b. sequence-revive firing — the lane-adapted transport (design
    # ledgered W-SEQNOW.2): the reference fires through the chancellor job
    # harness, which the lane does not have yet. The executor semantics are
    # reference-exact — the owning service itself, in process — and the
    # primitive is idempotent + FOR UPDATE-serialized by construction, so
    # concurrent replica fires are safe (same documented properties as the
    # reference). Fire at boot (restart catches up immediately) + hourly
    # tick — never later than 1h past a boundary vs the reference seed's
    # 24h; strictly closer to the boundary, never in violation. When
    # W-JOBS lands, the transport upgrades, the algorithm stays untouched.
    revive_task = None
    if sequence_revive is not None and sequence_revive.get("needed"):
        async def _revive_loop() -> None:
            while True:
                try:
                    await asyncio.to_thread(sequence_revive["run"])
                    logger.done("sequence-revive sweep executed", {"tags": ["core"]})
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    # a late/failed fire never halts the loop — the next
                    # tick catches the chain up (idempotent re-fires).
                    logger.warn(f"sequence-revive sweep failed: {e}", {"tags": ["core"]})
                await asyncio.sleep(3600)

        revive_task = asyncio.ensure_future(_revive_loop())

        def _cancel_revive() -> None:
            if revive_task is not None:
                revive_task.cancel()

        shutdown.add_cleanup(_cancel_revive)

    shutdown.add_cleanup(lambda: registrar.stop_heartbeat())
    shutdown.add_cleanup(lambda: registrar.unregister())
    shutdown.add_cleanup(close_server)
    shutdown.add_cleanup(lambda: nc.close())
    shutdown.add_cleanup(dal_close)
    shutdown.install()

    # 16. deferred memoized on_ready — runs when clean, unlatches on remediation.
    onready_state = {"done": False, "in_flight": False}

    async def complete_on_ready() -> None:
        if on_ready is None or onready_state["done"] or onready_state["in_flight"]:
            return
        onready_state["in_flight"] = True
        try:
            await on_ready()
            onready_state["done"] = True
        finally:
            onready_state["in_flight"] = False

    if not migration_state.degraded:
        await complete_on_ready()

    return {
        "shutdown": shutdown,
        "registrar": registrar,
        "server": server,
        "migration_state": migration_state,
        "config": loader,
    }


def _detect_version() -> str:
    # package identity walking — fixture services pin their version in the
    # owning package.json next to the entry file (argv[1] walk).
    import json
    from pathlib import Path

    entry = Path(sys.argv[0]).resolve().parent if sys.argv and sys.argv[0] else Path.cwd()
    current = entry
    for _ in range(8):
        pkg = current / "package.json"
        if pkg.exists():
            try:
                return str(json.loads(pkg.read_text(encoding="utf-8")).get("version", "unknown"))  # standards-exempt: ext-json — local package.json version read, never wire traffic; the codec dependency would be circular here
            except Exception:
                return "unknown"
        if current.parent == current:
            break
        current = current.parent
    return "unknown"
