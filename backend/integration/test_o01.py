"""O01 integration tests. All records are synthetic and confined to temporary schemas."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.cookies import SimpleCookie
from http.client import HTTPConnection
import json
from secrets import token_urlsafe
import socket
from threading import Thread
from time import monotonic, sleep
import unittest
from uuid import UUID, uuid4

from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError, ProgrammingError
from starlette.requests import Request
import uvicorn

from backend.app.access import CONTRIBUTORS, SESSION_COOKIE, Problem, audit, tenant_access, token_digest
from backend.app.db import Database, application_database, make_engine, run
from backend.app.main import app
from backend.app.migrations import check_runtime_access, migration_config, upgrade
from backend.app.native import FoundationError, HOST, api_port, local_settings
from scripts.project import configured_logins


class Browser:
    def __init__(self, port):
        self.port = port
        self.origin = f"http://{HOST}:{api_port(local_settings())}"
        self.cookies = {}
        self.csrf = None
        self.set_cookie_headers = []

    @property
    def cookie_header(self):
        return "; ".join(f"{name}={token}" for name, token in self.cookies.items())

    def call(self, method, path, data=None, *, origin=True, csrf=True, key=None):
        headers = {"Cookie": self.cookie_header}
        if origin:
            headers["Origin"] = self.origin if origin is True else origin
        if csrf and self.csrf is not None:
            headers["X-CSRF-Token"] = self.csrf
        if key:
            headers["Idempotency-Key"] = key
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data)
        client = HTTPConnection(HOST, self.port, timeout=10)
        try:
            client.request(method, "/api/v1" + path, body, headers)
            with client.getresponse() as response:
                cookies = [value for name, value in response.getheaders() if name.lower() == "set-cookie"]
                if cookies:
                    self.set_cookie_headers = cookies
                    for line in cookies:
                        for name, cookie in SimpleCookie(line).items():
                            if cookie["max-age"] == "0":
                                self.cookies.pop(name, None)
                            else:
                                self.cookies[name] = cookie.value
                content = response.read()
                return response.status, json.loads(content) if content else None
        finally:
            client.close()

    def refresh(self):
        status, value = self.call("GET", "/auth/csrf", origin=False)
        if status != 200:
            raise AssertionError(f"CSRF bootstrap returned {status} ({value.get('code')})")
        self.csrf = value["csrf_token"]

    def copy(self):
        other = Browser(self.port)
        other.cookies = self.cookies.copy()
        other.csrf = self.csrf
        return other


class PostgreSQLGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        logins = configured_logins(local_settings())
        cls.role = logins["DATABASE_URL"].role
        cls.owner_engine = make_engine(logins["MIGRATION_DATABASE_URL"])
        cls.runtime_engine = make_engine(logins["DATABASE_URL"])
        cls.addClassCleanup(cls.owner_engine.dispose)
        cls.addClassCleanup(cls.runtime_engine.dispose)
        cls.migration_db = cls.enterClassContext(cls.temporary_schema())
        upgrade(cls.migration_db, cls.role)
        cls.db = Database(cls.runtime_engine, cls.migration_db.schema)

        previous_override = app.dependency_overrides.copy()
        app.dependency_overrides[application_database] = lambda: cls.db
        cls.addClassCleanup(lambda: app.dependency_overrides.update(previous_override))
        cls.addClassCleanup(app.dependency_overrides.clear)
        cls.listener = socket.socket()
        cls.addClassCleanup(cls.listener.close)
        cls.listener.bind((HOST, 0))
        cls.listener.listen()
        cls.port = cls.listener.getsockname()[1]
        cls.server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error", proxy_headers=False))
        thread = Thread(target=cls.server.run, kwargs={"sockets": [cls.listener]}, daemon=True)
        thread.start()

        def stop():
            cls.server.should_exit = True
            thread.join(timeout=6)
            if thread.is_alive():
                raise RuntimeError("Integration HTTP server did not stop")

        cls.addClassCleanup(stop)
        deadline = monotonic() + 5
        while not cls.server.started:
            if monotonic() > deadline or not thread.is_alive():
                raise RuntimeError("Integration HTTP server did not start")
            sleep(0.02)

    @classmethod
    @contextmanager
    def temporary_schema(cls):
        name = f"opsledger_o01_{uuid4().hex}"
        identifier = cls.owner_engine.dialect.identifier_preparer.quote_identifier(name)
        with cls.owner_engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {identifier}")
        try:
            yield Database(cls.owner_engine, name)
        finally:
            with cls.owner_engine.begin() as connection:
                connection.exec_driver_sql(f"DROP SCHEMA {identifier} CASCADE")

    def expect(self, result, expected):
        status, value = result
        self.assertEqual(status, expected, value.get("code") if isinstance(value, dict) else None)
        return value

    def register(self, label):
        browser = Browser(self.port)
        credentials = {"email": f"{label}-{uuid4().hex}@opsledger.example", "password": token_urlsafe(24)}
        browser.refresh()
        identity = self.expect(browser.call("POST", "/auth/register", credentials), 201)
        browser.refresh()
        return browser, identity["user"]["id"], credentials

    def create_tenant(self, owner, name="Synthetic test tenant"):
        return self.expect(owner.call("POST", "/tenants", {"name": name}), 201)["id"]

    def add(self, owner, tenant, email, role):
        return self.expect(owner.call(
            "POST", f"/tenants/{tenant}/memberships", {"email": email, "role": role}, key=uuid4().hex,
        ), 201)

    def inventory(self, owner, tenant, sku):
        return self.expect(owner.call(
            "POST", f"/tenants/{tenant}/inventory",
            {"sku": sku, "name": "Synthetic stock", "initial_units": 7}, key=uuid4().hex,
        ), 201)

    def test_clean_migrations_and_runtime_role_boundary(self):
        upgrade(self.migration_db, self.role)
        check_runtime_access(self.db, self.role)
        with self.db.transaction() as connection:
            self.assertEqual(run(connection, "SHOW server_version_num").scalar_one()[:2], "17")
            self.assertEqual(run(connection, "SELECT current_database()").scalar_one(), "opsledger_dev")
            safe = run(connection, """
                SELECT NOT (r.rolsuper OR r.rolbypassrls OR r.rolcreatedb OR r.rolcreaterole)
                    AND NOT has_schema_privilege(n.oid, 'CREATE')
                    AND count(*) FILTER (WHERE c.relrowsecurity AND c.relforcerowsecurity) = 22
                    AND bool_and(NOT pg_has_role(c.relowner, 'MEMBER'))
                FROM pg_roles r CROSS JOIN pg_namespace n JOIN pg_class c ON c.relnamespace = n.oid
                WHERE r.rolname = current_user AND n.nspname = :schema AND c.relkind = 'r'
                GROUP BY r.oid, r.rolsuper, r.rolbypassrls, r.rolcreatedb, r.rolcreaterole, n.oid
            """, schema=self.db.schema).scalar_one()
            self.assertTrue(safe)
        with self.migration_db.transaction() as connection:
            config = migration_config(connection, self.migration_db.schema, self.role)
            expected = ScriptDirectory.from_config(config).get_current_head()
            self.assertEqual(run(connection, "SELECT version_num FROM opsledger_alembic_version").scalar_one(),
                             expected)
            self.assertEqual(run(connection, "SELECT revision FROM portfolio_schema_migrations").scalar_one(),
                             "shared-domain-v1")

    def test_existing_baseline_is_adopted_with_existing_rows_and_tables(self):
        with self.temporary_schema() as fixture:
            upgrade(fixture, self.role, "0001_shared_domain")
            with fixture.transaction() as connection:
                before = run(connection, """
                    INSERT INTO tenants (name) VALUES ('Synthetic upgrade fixture') RETURNING id, created_at
                """).one()
                before_oid = run(connection, "SELECT 'tenants'::regclass::oid").scalar_one()
                connection.exec_driver_sql("DROP TABLE opsledger_alembic_version")
            upgrade(fixture, self.role)
            with Database(self.runtime_engine, fixture.schema).transaction() as connection:
                self.assertEqual(run(connection, "SELECT id, created_at FROM tenants").one(), before)
                self.assertEqual(run(connection, "SELECT 'tenants'::regclass::oid").scalar_one(), before_oid)

    def test_runtime_check_rejects_tenant_policy_drift(self):
        with self.temporary_schema() as fixture:
            upgrade(fixture, self.role)
            runtime = Database(self.runtime_engine, fixture.schema)
            check_runtime_access(runtime, self.role)
            with fixture.transaction() as connection:
                connection.exec_driver_sql("ALTER TABLE ops_inventory_items NO FORCE ROW LEVEL SECURITY")
            with self.assertRaisesRegex(FoundationError, "DB_RUNTIME_RLS_INVALID"):
                check_runtime_access(runtime, self.role)

    def test_login_rotation_csrf_and_revocation(self):
        browser = Browser(self.port)
        credentials = {"email": f"auth-{uuid4().hex}@opsledger.example", "password": token_urlsafe(24)}
        browser.refresh()
        outsider = Browser(self.port)
        outsider.csrf = browser.csrf
        for client, options in (
            (outsider, {}), (browser, {"csrf": False}), (browser, {"origin": False}),
            (browser, {"origin": "http://127.0.0.1:1"}),
        ):
            self.expect(client.call("POST", "/auth/register", credentials, **options), 403)
        self.expect(browser.call("POST", "/auth/register", credentials), 201)
        session_header = next(header for header in browser.set_cookie_headers if header.startswith(SESSION_COOKIE + "="))
        self.assertTrue("HttpOnly" in session_header and "SameSite=lax" in session_header)
        with self.db.transaction() as connection:
            stored = run(connection, "SELECT password_hash FROM users WHERE email = :email",
                         email=credentials["email"]).scalar_one()
            self.assertTrue(stored.startswith("$argon2id$"))
            stored = run(connection, "SELECT token_hash FROM auth_sessions WHERE token_hash = :hash",
                         hash=token_digest(browser.cookies[SESSION_COOKIE])).scalar_one()
            self.assertEqual(stored, token_digest(browser.cookies[SESSION_COOKIE]))

        # Authenticated CSRF also gates login and rotation.
        browser.refresh()
        before = browser.copy()
        self.expect(browser.call("POST", "/auth/login", credentials), 200)
        self.expect(before.call("GET", "/me"), 401)
        self.expect(browser.call("POST", "/auth/logout"), 403)
        browser.refresh()
        current = browser.copy()
        self.expect(browser.call("POST", "/auth/logout"), 204)
        self.expect(current.call("GET", "/me"), 401)

        browser.refresh()
        self.expect(browser.call("POST", "/auth/login", {**credentials, "password": token_urlsafe(24)}), 401)
        self.expect(browser.call("POST", "/auth/login", credentials), 403)
        browser.refresh()
        self.expect(browser.call("POST", "/auth/login", credentials), 200)
        with self.migration_db.transaction() as connection:
            run(connection, "UPDATE auth_sessions SET expires_at = now() WHERE token_hash = :digest",
                digest=token_digest(browser.cookies[SESSION_COOKIE]))
        self.expect(browser.call("GET", "/me"), 401)

    def test_inventory_and_membership_routes_enforce_roles_and_tenant_scope(self):
        owner, owner_id, _ = self.register("owner")
        editor, editor_id, editor_credentials = self.register("editor")
        viewer, _, viewer_credentials = self.register("viewer")
        outsider, _, _ = self.register("outsider")
        self.expect(owner.call("POST", "/tenants", {"name": "Synthetic denied tenant"}, csrf=False), 403)
        tenant = self.create_tenant(owner)
        self.expect(owner.call("POST", f"/tenants/{tenant}/memberships",
                               {"email": editor_credentials["email"], "role": "editor"},
                               csrf=False, key=uuid4().hex), 403)
        self.add(owner, tenant, editor_credentials["email"], "editor")
        self.add(owner, tenant, viewer_credentials["email"], "viewer")
        other = self.create_tenant(outsider)
        item = self.inventory(owner, tenant, "SYNTH-ONE")
        foreign = self.inventory(outsider, other, "SYNTH-TWO")
        inventory_path = f"/tenants/{tenant}/inventory"
        members_path = f"/tenants/{tenant}/memberships"
        for member in (owner, editor, viewer):
            visible = self.expect(member.call("GET", inventory_path + "?q=SYNTH"), 200)["items"]
            self.assertEqual([row["id"] for row in visible], [item["id"]])
            self.expect(member.call("GET", f"{inventory_path}/{foreign['id']}"), 404)
            self.expect(member.call("GET", members_path + "?limit=1"), 200)
        self.expect(outsider.call("GET", inventory_path), 404)
        self.expect(outsider.call("GET", members_path), 404)
        body = {"sku": "DENIED", "name": "Synthetic denied stock", "initial_units": 2}
        for member in (editor, viewer):
            self.expect(member.call("POST", inventory_path, body, key=uuid4().hex), 403)
            self.expect(member.call("POST", members_path,
                                    {"email": viewer_credentials["email"], "role": "owner"}, key=uuid4().hex), 403)
        self.expect(outsider.call("POST", inventory_path, body, key=uuid4().hex), 404)
        self.expect(owner.call("POST", inventory_path, body, csrf=False, key=uuid4().hex), 403)
        self.expect(owner.call("POST", inventory_path, body, key=None), 422)

        # The same server gateway distinguishes editor permissions from viewer permissions.
        for browser, allowed in ((owner, True), (editor, True), (viewer, False)):
            request = Request({"type": "http", "headers": [
                (b"cookie", browser.cookie_header.encode()), (b"origin", browser.origin.encode()),
                (b"x-csrf-token", browser.csrf.encode()),
            ]})
            with self.db.transaction() as connection:
                if allowed:
                    tenant_access(connection, request, UUID(tenant), CONTRIBUTORS, mutation=True)
                    self.assertEqual(run(connection, "SELECT current_setting('app.tenant_id')").scalar_one(), tenant)
                else:
                    with self.assertRaises(Problem) as denied:
                        tenant_access(connection, request, UUID(tenant), CONTRIBUTORS, mutation=True)
                    self.assertEqual(denied.exception.code, "ROLE_FORBIDDEN")

        self.expect(owner.call("PATCH", f"{members_path}/{owner_id}", {"role": "viewer", "active": True},
                               key=uuid4().hex), 409)
        self.expect(owner.call("PATCH", f"{members_path}/{editor_id}", {"role": "editor", "active": False},
                               csrf=False, key=uuid4().hex), 403)
        self.expect(editor.call("GET", inventory_path), 200)
        self.expect(owner.call("PATCH", f"{members_path}/{editor_id}", {"role": "editor", "active": False},
                               key=uuid4().hex), 200)
        self.expect(editor.call("GET", inventory_path), 404)
        self.assertEqual(self.expect(editor.call("GET", "/me"), 200)["memberships"], [])

    def test_inventory_and_tenant_reject_null_characters(self):
        owner, _, _ = self.register("input-owner")
        self.expect(owner.call("POST", "/tenants", {"name": "Synthetic\x00tenant"}), 422)
        tenant = self.create_tenant(owner)
        path = f"/tenants/{tenant}/inventory"
        key = uuid4().hex
        invalid = {"sku": "SYNTH-NULL", "name": "Synthetic\x00item", "initial_units": 3}
        self.expect(owner.call("POST", path, invalid, key=key), 422)
        self.expect(owner.call("GET", path + "?q=%00"), 422)
        self.expect(owner.call("POST", path, {**invalid, "name": "Synthetic item"}, key=key), 201)

    def test_runtime_rls_and_composite_foreign_key(self):
        alice, alice_id, _ = self.register("alice")
        bob, bob_id, _ = self.register("bob")
        tenant_a, tenant_b = UUID(self.create_tenant(alice)), UUID(self.create_tenant(bob))
        item_a = self.inventory(alice, tenant_a, "SYNTH-SHARED")
        item_b = self.inventory(bob, tenant_b, "SYNTH-SHARED")
        with self.db.transaction() as connection:
            run(connection, "SELECT set_config('app.tenant_id', :tenant, true)", tenant=str(tenant_a))
            ids = run(connection, "SELECT id FROM ops_inventory_items").scalars().all()
            self.assertEqual(ids, [UUID(item_a["id"])])
            audit(connection, tenant_a, UUID(alice_id), "synthetic.test", "tenant", tenant_a)
        with self.db.transaction() as connection:
            self.assertEqual(run(connection, "SELECT count(*) FROM ops_inventory_items").scalar_one(), 0)
        with self.assertRaises(ProgrammingError) as blocked_rls, self.db.transaction() as connection:
            run(connection, "SELECT set_config('app.tenant_id', :tenant, true)", tenant=str(tenant_a))
            run(connection, """
                INSERT INTO ops_inventory_items (tenant_id, sku, name) VALUES (:other, 'BLOCKED', 'Synthetic')
            """, other=tenant_b)
        self.assertEqual(blocked_rls.exception.orig.sqlstate, "42501")
        with self.assertRaises(IntegrityError) as blocked_fk, self.db.transaction() as connection:
            run(connection, "SELECT set_config('app.tenant_id', :tenant, true)", tenant=str(tenant_a))
            audit(connection, tenant_a, UUID(bob_id), "synthetic.test", "tenant", tenant_a)
        self.assertEqual(blocked_fk.exception.orig.sqlstate, "23503")
        with self.assertRaises(ProgrammingError) as blocked_write, self.db.transaction() as connection:
            run(connection, "UPDATE users SET disabled_at = now() WHERE id = :actor", actor=UUID(alice_id))
        self.assertEqual(blocked_write.exception.orig.sqlstate, "42501")

        # O01 grants the runtime no receiver writes. Exercise the domain FK
        # under the disposable schema owner, with forced RLS still active.
        with self.migration_db.transaction() as connection:
            run(connection, "SELECT set_config('app.tenant_id', :tenant, true)", tenant=str(tenant_a))
            receipt = run(connection, """
                INSERT INTO ops_receiver_receipts (tenant_id, logical_event_id, body_sha256, response)
                VALUES (:tenant, gen_random_uuid(), repeat('0', 64), '{}') RETURNING id
            """, tenant=tenant_a).scalar_one()
            insert_adjustment = """
                INSERT INTO ops_inventory_adjustments (tenant_id, item_id, receipt_id, delta, reason)
                VALUES (:tenant, :item, :receipt, 1, 'Synthetic constraint fixture')
            """
            with self.assertRaises(IntegrityError) as blocked_item, connection.begin_nested():
                run(connection, insert_adjustment, tenant=tenant_a, item=UUID(item_b["id"]), receipt=receipt)
            self.assertEqual(blocked_item.exception.orig.sqlstate, "23503")
            run(connection, insert_adjustment, tenant=tenant_a, item=UUID(item_a["id"]), receipt=receipt)

    def test_concurrent_owner_changes_keep_one_owner(self):
        first, first_id, _ = self.register("first-owner")
        second, second_id, credentials = self.register("second-owner")
        tenant = self.create_tenant(first)
        self.add(first, tenant, credentials["email"], "owner")
        path = f"/tenants/{tenant}/memberships"
        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [
                pool.submit(browser.call, "PATCH", f"{path}/{actor}", {"role": "viewer", "active": True},
                            key=uuid4().hex)
                for browser, actor in ((first, first_id), (second, second_id))
            ]
            self.assertEqual(sorted(write.result()[0] for write in writes), [200, 409])
        members = self.expect(first.call("GET", path), 200)["items"]
        self.assertEqual(sum(member["role"] == "owner" for member in members), 1)

    def test_concurrent_inventory_creation_replays_one_audited_item(self):
        owner, _, _ = self.register("inventory-owner")
        tenant = self.create_tenant(owner)
        path = f"/tenants/{tenant}/inventory"
        body = {"sku": "SYNTH-IDEMPOTENT", "name": "Synthetic duplicate request", "initial_units": 5}
        key = uuid4().hex
        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [pool.submit(owner.copy().call, "POST", path, body, key=key) for _ in range(2)]
            items = [self.expect(write.result(), 201) for write in writes]
        self.assertEqual(items[0], items[1])
        self.expect(owner.call("POST", path, {**body, "initial_units": 9}, key=key), 409)
        self.assertEqual(self.expect(owner.call("GET", path), 200)["items"], items[:1])
        with self.migration_db.transaction() as connection:
            run(connection, "SELECT set_config('app.tenant_id', :tenant, true)", tenant=tenant)
            self.assertEqual(run(connection, "SELECT count(*) FROM audit_events WHERE action = 'inventory.created'")
                             .scalar_one(), 1)
