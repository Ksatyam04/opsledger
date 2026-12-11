"""Synthetic configuration and process fixtures. No live database is needed."""

import contextlib
import io
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import call, patch

from backend.app.native import FoundationError, api_port, database_login, probe_database
from scripts.project import configured_logins, main, smoke
from secrets import token_urlsafe
from urllib.parse import quote, urlunsplit


KEY = "DATABASE_URL"
FAKE_PASSWORD = "synthetic+" + token_urlsafe(18)
URL = urlunsplit((
    'postgresql', f"synthetic_app:{quote(FAKE_PASSWORD, safe='')}@127.0.0.1:5433",
    '/opsledger_dev', "", "",
))


class NativeTests(unittest.TestCase):
    def test_login_decodes_password_without_adding_it_to_repr(self):
        login = database_login({KEY: URL}, KEY)
        self.assertEqual(login.password, FAKE_PASSWORD)
        self.assertNotIn(FAKE_PASSWORD, repr(login))

    def test_rejects_alternate_databases_and_libpq_overrides(self):
        for value in (
            URL.replace("127.0.0.1", "192.0.2.1"),
            URL.replace("5433", "5432"),
            URL.replace("opsledger_dev", "another_database"),
            URL + "?hostaddr=192.0.2.1",
            URL.replace("synthetic_app", "postgres"),
        ):
            with self.subTest(), self.assertRaisesRegex(FoundationError, "DB_CONFIG_INVALID") as error:
                database_login({KEY: value}, KEY)
            self.assertNotIn("synthetic", str(error.exception))

    def test_roles_must_be_distinct(self):
        with self.assertRaisesRegex(FoundationError, "DB_ROLE_INVALID"):
            configured_logins({KEY: URL, "MIGRATION_DATABASE_URL": URL})

    def test_api_binding_stays_loopback(self):
        self.assertEqual(api_port({"API_PORT": "18001"}), 18001)
        with self.assertRaisesRegex(FoundationError, "BIND_INVALID"):
            api_port({"BIND_HOST": "0.0.0.0"})

    @patch("backend.app.native.native_tool", return_value="psql")
    @patch("backend.app.native.run_probe")
    def test_probe_checks_restricted_role_and_passes_password_outside_argv(self, run, _tool):
        run.return_value = subprocess.CompletedProcess([], 0, "170012|127.0.0.1|5433|opsledger_dev|on|f|f\n", "")
        login = database_login({KEY: URL}, KEY)
        with patch.dict("os.environ", {"PGHOSTADDR": "192.0.2.10", "PGSERVICE": "synthetic-other"}):
            self.assertEqual(probe_database(login, KEY), "17.12")
        args, kwargs = run.call_args
        self.assertNotIn(FAKE_PASSWORD, " ".join(args[0]))
        self.assertEqual(kwargs["env"]["PGPASSWORD"], FAKE_PASSWORD)
        self.assertNotIn("PGHOSTADDR", kwargs["env"])
        self.assertNotIn("PGSERVICE", kwargs["env"])
        self.assertIn("default_transaction_read_only=on", kwargs["env"]["PGOPTIONS"])
        run.return_value.stdout = run.return_value.stdout.replace("|f|f", "|f|t")
        with self.assertRaisesRegex(FoundationError, "DB_CONTRACT_FAILED"):
            probe_database(login, KEY)

    @patch("backend.app.native.native_tool", return_value="psql")
    @patch("backend.app.native.run_probe")
    def test_psql_failure_has_a_safe_message(self, run, _tool):
        run.return_value = subprocess.CompletedProcess([], 2, "", f"no password supplied {FAKE_PASSWORD}")
        with self.assertRaisesRegex(FoundationError, "DB_PASSWORD_REQUIRED") as error:
            probe_database(database_login({KEY: URL}, KEY), KEY)
        self.assertNotIn(FAKE_PASSWORD, str(error.exception))

    @patch.dict("os.environ", {"OPSLEDGER_RECEIVER_KEY": ""})
    def test_receiver_requires_a_private_key(self):
        diagnostic = io.StringIO()
        with contextlib.redirect_stderr(diagnostic):
            status = main(["receiver"])
        self.assertEqual(status, 1)
        self.assertIn("RECEIVER_KEY_REQUIRED", diagnostic.getvalue())

    def test_restore_check_rejects_missing_and_development_targets(self):
        for settings, code in (
            ({}, "RESTORE_DATABASE_REQUIRED"),
            ({"OPSLEDGER_O10_RESTORE_DATABASE": "opsledger_dev"}, "RESTORE_DATABASE_INVALID"),
        ):
            diagnostic = io.StringIO()
            with self.subTest(code=code), patch.dict("os.environ", settings, clear=True):
                with contextlib.redirect_stderr(diagnostic):
                    self.assertEqual(main(["restore-check"]), 1)
            self.assertIn(code, diagnostic.getvalue())

    @patch("scripts.project.local_settings", return_value={})
    @patch("scripts.project.HTTPConnection")
    def test_smoke_does_not_treat_failed_readiness_as_success(self, connection, _settings):
        client = connection.return_value
        client.getresponse.side_effect = [
            contextlib.nullcontext(SimpleNamespace(status=200, read=lambda _: b'{"status":"ok"}')),
            contextlib.nullcontext(SimpleNamespace(status=503, read=lambda _: b'{"status":503}')),
        ]
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(
            FoundationError, r"SMOKE_UNHEALTHY: /health/ready"
        ):
            smoke()
        self.assertEqual(client.request.call_args_list, [call("GET", "/health/live"), call("GET", "/health/ready")])
        self.assertEqual(client.close.call_count, 2)
