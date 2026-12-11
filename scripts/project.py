"""Native Windows command entry point for OpsLedger."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

from backend.app.native import (
    DATABASE_KEYS, DB_NAME, DB_PORT, HOST, ROOT, FoundationError,
    api_port, database_login, local_settings, native_tool, npm_command,
    probe_database, run_probe,
)


def tool_version(command, pattern):
    result = run_probe(command)
    match = re.fullmatch(pattern, result.stdout.strip())
    if result.returncode or not match:
        raise FoundationError(f"TOOL_VERSION_INVALID: {Path(command[0]).name}")
    return match[1]


def configured_logins(settings):
    logins = {key: database_login(settings, key) for key in DATABASE_KEYS}
    if len({login.role for login in logins.values()}) != len(logins):
        raise FoundationError("DB_ROLE_INVALID: application and migration roles must be distinct")
    return logins


def doctor():
    runtime = ".".join(map(str, sys.version_info[:3]))
    if sys.version_info[:2] != (3, 12):
        raise FoundationError(f"PYTHON_VERSION_INVALID: expected Python 3.12, found {runtime}")
    node = tool_version([native_tool("node"), "--version"], r"v(24\.\d+\.\d+)")
    npm = tool_version([*npm_command(), "--version"], r"(\d+\.\d+\.\d+)")
    psql = tool_version([native_tool("psql"), "--version"], r"psql \(PostgreSQL\) (17\.\d+)(?: .*)?")
    print(f"Python {runtime} | Node {node} | npm {npm} | psql {psql}", flush=True)

    if not (ROOT / ".env.local").is_file():
        raise FoundationError("CONFIG_FILE_MISSING: create the private .env.local from .env.example")
    ignored = run_probe([native_tool("git"), "check-ignore", "-q", "--", ".env.local"])
    if ignored.returncode:
        raise FoundationError("CONFIG_IGNORE_UNVERIFIED: git must confirm .env.local is ignored")
    settings = local_settings()
    api_port(settings)
    configured_logins(settings)
    print(".env.local is ignored. Both dedicated role URLs target the local database.", flush=True)

    pg_isready = Path(native_tool("psql")).with_name("pg_isready.exe" if sys.platform == "win32" else "pg_isready")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
    listener = run_probe([str(pg_isready), "-q", "-h", HOST, "-p", str(DB_PORT), "-t", "3"], env=env)
    if listener.returncode:
        raise FoundationError("DB_LISTENER_UNAVAILABLE: PostgreSQL did not accept connections on 127.0.0.1:5433")
    print(f"PostgreSQL listener {HOST}:{DB_PORT} is accepting connections. Run db-check to verify authenticated access.")
    return 0


def db_check():
    logins = configured_logins(local_settings())
    failed = False
    for key, login in logins.items():
        try:
            version = probe_database(login, key)
        except FoundationError as error:
            print(error, file=sys.stderr)
            failed = True
        else:
            print(f"{key}: PostgreSQL {version}, {DB_NAME}, read-only probe, restricted login.")
    return int(failed)


def migrate_command(*, check=False):
    from backend.app.migrations import migrate

    revision = migrate(configured_logins(local_settings()), check=check)
    print(f"Verified OpsLedger development schema at {revision}.")
    return 0


def serve():
    port = api_port(local_settings())
    try:
        import uvicorn
    except ImportError:
        raise FoundationError("DEPENDENCIES_MISSING: install backend/requirements.txt in the project virtual environment") from None
    try:
        uvicorn.run("backend.app.main:app", host=HOST, port=port, access_log=False, proxy_headers=False)
    except (ImportError, OSError):
        raise FoundationError("SERVE_FAILED: check the backend install and loopback port") from None
    return 0


def receiver():
    import uvicorn

    from backend.app.receiver import RECEIVER_PORT, configured_receiver_keys

    configured_receiver_keys()
    uvicorn.run("backend.app.receiver:app", host=HOST, port=RECEIVER_PORT, access_log=False, proxy_headers=False)
    return 0


def worker():
    from sqlalchemy.exc import SQLAlchemyError

    from backend.app.db import application_database
    from backend.app.receiver import configured_receiver_keys
    from backend.app.workflow_values import KEY_VERSION, ROTATED_KEY_VERSION
    from backend.app.worker import Worker

    try:
        keys = configured_receiver_keys()
        Worker(application_database(), keys.get(KEY_VERSION), rotated_key=keys.get(ROTATED_KEY_VERSION)).serve()
    except KeyboardInterrupt:
        return 0
    except SQLAlchemyError as error:
        state = getattr(getattr(error, "orig", None), "sqlstate", None)
        raise FoundationError(f"WORKER_DATABASE_ERROR: PostgreSQL SQLSTATE {state or 'unavailable'}") from None


def seed():
    from scripts.seed import seed_workspace

    return seed_workspace(api_port(local_settings()))


def smoke():
    port = api_port(local_settings())
    for route in ("/health/live", "/health/ready"):
        connection = HTTPConnection(HOST, port, timeout=6)
        try:
            connection.request("GET", route)
            with connection.getresponse() as response:
                status = response.status
                body = response.read(4097)
            if status != 200:
                raise FoundationError(f"SMOKE_UNHEALTHY: {route} returned HTTP {status}")
            if len(body) > 4096 or json.loads(body) != {"status": "ok"}:
                raise FoundationError(f"SMOKE_INVALID_RESPONSE: {route} did not return the health contract")
        except (OSError, HTTPException):
            raise FoundationError(f"SMOKE_UNREACHABLE: start the API on {HOST}:{port} with project serve") from None
        except ValueError:
            raise FoundationError(f"SMOKE_INVALID_RESPONSE: {route} did not return valid health JSON") from None
        finally:
            connection.close()
        print(f"GET {route} returned HTTP 200 with healthy status.", flush=True)
    return 0


def test():
    # The browser journey must exercise the frontend built from this checkout.
    build = [*npm_command(), "--prefix", "frontend", "run", "build"]
    try:
        exit_code = subprocess.run(build, cwd=ROOT, stdin=subprocess.DEVNULL, timeout=120).returncode
    except (OSError, subprocess.TimeoutExpired):
        raise FoundationError("TEST_FRONTEND_BUILD_FAILED: could not build the browser application") from None
    if exit_code:
        return exit_code

    suite = unittest.defaultTestLoader.discover(str(ROOT / "backend" / "tests"))
    if not suite.countTestCases():
        raise FoundationError("TESTS_MISSING: no backend tests were discovered")
    suite.addTests(unittest.defaultTestLoader.discover(
        str(ROOT / "backend" / "integration"), top_level_dir=str(ROOT),
    ))
    return int(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())


def restore_database(*, required=False):
    database = os.environ.get("OPSLEDGER_O10_RESTORE_DATABASE")
    if required and not database:
        raise FoundationError(
            "RESTORE_DATABASE_REQUIRED: set OPSLEDGER_O10_RESTORE_DATABASE to an empty disposable database"
        )
    if database is not None and not re.fullmatch(r"opsledger_o10_restore_[a-z0-9_]{1,32}", database):
        raise FoundationError("RESTORE_DATABASE_INVALID: expected opsledger_o10_restore_<label>")
    return database


def restore_check():
    restore_database(required=True)
    from backend.integration.test_o10 import BackupRestoreGate

    suite = unittest.defaultTestLoader.loadTestsFromTestCase(BackupRestoreGate)
    return int(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())


def verify():
    backend_checks = [
        [sys.executable, "-m", "scripts.project", command]
        for command in ("test", "doctor", "db-check", "migrate-check")
    ]
    checks = []
    try:
        npm = npm_command()
    except FoundationError as error:
        print(error, file=sys.stderr)
        npm = None
    results = []
    if npm:
        checks.append([*npm, "--prefix", "frontend", "test"])
    else:
        results.append({"command": ["npm", "--prefix", "frontend", "test"], "exit_code": 1})
    checks.extend(backend_checks)
    for command in checks:
        try:
            exit_code = subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, timeout=300).returncode
        except (OSError, subprocess.TimeoutExpired):
            print(f"VERIFY_COMMAND_FAILED: {Path(command[0]).name} {command[-1]}", file=sys.stderr)
            exit_code = 1
        results.append({"command": command, "exit_code": exit_code})

    git = run_probe([native_tool("git"), "rev-parse", "--verify", "HEAD"])
    commit = git.stdout.strip() if git.returncode == 0 else None
    now = datetime.now(timezone.utc)
    artifact = ROOT / ".cache" / "verification" / f"{now:%Y%m%dT%H%M%S%fZ}.json"
    try:
        artifact.parent.mkdir(parents=True, exist_ok=True)
        locks = ("backend/requirements.txt", "frontend/package-lock.json")
        artifact.write_text(json.dumps({
            "scope": "OpsLedger native and frontend verification",
            "recorded_at": now.isoformat(),
            "base_commit": commit,
            "python": sys.version.split()[0],
            "dependency_lock_sha256": {path: sha256((ROOT / path).read_bytes()).hexdigest() for path in locks},
            "checks": results,
            "artifact": artifact.relative_to(ROOT).as_posix(),
        }, indent=2) + "\n", encoding="utf-8")
    except OSError:
        raise FoundationError("VERIFY_REPORT_FAILED: could not write the local verification manifest") from None
    print(f"Verification manifest: {artifact.relative_to(ROOT).as_posix()}")
    return int(any(item["exit_code"] != 0 for item in results))


COMMANDS = {
    "doctor": doctor, "db-check": db_check, "serve": serve, "smoke": smoke, "test": test, "verify": verify,
    "migrate": migrate_command, "migrate-check": lambda: migrate_command(check=True),
    "seed": seed, "worker": worker, "receiver": receiver, "restore-check": restore_check,
}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    args = parser.parse_args(argv)
    if args.command not in {"doctor", "db-check", "smoke"} and sys.prefix == sys.base_prefix:
        relative = "Scripts/python.exe" if os.name == "nt" else "bin/python"
        interpreter = ROOT / ".venv" / relative
        if interpreter.is_file() and Path(sys.executable) != interpreter:
            return subprocess.run([str(interpreter), "-m", "scripts.project", args.command], cwd=ROOT).returncode
    try:
        return COMMANDS[args.command]()
    except FoundationError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
