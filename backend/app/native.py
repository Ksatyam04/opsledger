"""Local settings and read-only PostgreSQL diagnostics."""

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]
HOST = "127.0.0.1"
DB_PORT = 5433
DB_NAME = "opsledger_dev"
DATABASE_KEYS = ("DATABASE_URL", "MIGRATION_DATABASE_URL")
SETTINGS_KEYS = (*DATABASE_KEYS, "DATABASE_NAME", "DATABASE_PORT", "BIND_HOST", "API_PORT", "WEB_PORT")


class FoundationError(Exception):
    """A diagnostic safe to report without printing config or driver output."""


def local_settings():
    values = {}
    path = ROOT / ".env.local"
    if path.is_file():
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except OSError as error:
            raise FoundationError(f"CONFIG_UNREADABLE: cannot read .env.local (OS error {error.errno})") from None
        except UnicodeError:
            raise FoundationError("CONFIG_INVALID: .env.local must use UTF-8") from None
        for line_number, line in enumerate(lines, 1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise FoundationError(f"CONFIG_INVALID: .env.local line {line_number} needs KEY=VALUE")
            if value.startswith(('"', "'")):
                if len(value) < 2 or value[-1] != value[0]:
                    raise FoundationError(f"CONFIG_INVALID: .env.local line {line_number} has an open quote")
                value = value[1:-1]
            values[key] = value
    return {key: os.environ.get(key, values.get(key)) for key in SETTINGS_KEYS if key in os.environ or key in values}


def api_port(settings):
    if settings.get("BIND_HOST", HOST) != HOST:
        raise FoundationError("BIND_INVALID: BIND_HOST must be 127.0.0.1")
    port = settings.get("API_PORT", "8101")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise FoundationError("BIND_INVALID: API_PORT must be an integer from 1 to 65535")
    return int(port)


@dataclass(frozen=True)
class DatabaseLogin:
    role: str = field(repr=False)
    password: str | None = field(repr=False)


def database_login(settings, key):
    if settings.get("DATABASE_NAME", DB_NAME) != DB_NAME or settings.get("DATABASE_PORT", str(DB_PORT)) != str(DB_PORT):
        raise FoundationError(f"DB_CONFIG_INVALID: expected {DB_NAME} on {HOST}:{DB_PORT}")
    value = settings.get(key)
    if not value:
        raise FoundationError(f"DB_CONFIG_MISSING: configure {key} in .env.local or the process environment")
    try:
        address = urlsplit(value)
        role = unquote(address.username or "")
        password = unquote(address.password) if address.password is not None else None
        valid = (
            address.scheme in {"postgres", "postgresql"}
            and address.hostname == HOST
            and address.port == DB_PORT
            and address.path == f"/{DB_NAME}"
            and not address.query
            and not address.fragment
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", role)
            and role.upper() not in {"REPLACE_USER", "POSTGRES"}
            and password != "REPLACE_PASSWORD"
            and (password is None or "\x00" not in password)
        )
    except ValueError:
        valid = False
    if not valid:
        raise FoundationError(f"DB_CONFIG_INVALID: {key} needs a dedicated role on {HOST}:{DB_PORT}/{DB_NAME}")
    return DatabaseLogin(role, password)


def native_tool(name):
    executable = shutil.which(name)
    if not executable:
        raise FoundationError(f"TOOL_MISSING: put {name} on PATH")
    return executable


def npm_command():
    if os.name != "nt":
        return [native_tool("npm")]
    node = native_tool("node.exe")
    launcher = Path(native_tool("npm.cmd"))
    for directory in (launcher.parent, Path(node).parent):
        cli = directory / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if cli.is_file():
            return [node, str(cli)]
    raise FoundationError("TOOL_MISSING: npm-cli.js was not found in the native Node installation")


def run_probe(command, *, env=None, timeout=8):
    try:
        return subprocess.run(
            command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise FoundationError(f"TOOL_TIMEOUT: {Path(command[0]).name}") from None
    except (OSError, ValueError):
        raise FoundationError(f"TOOL_FAILED: could not execute {Path(command[0]).name}") from None


def probe_database(login, key):
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("PG")}
    for name in ("PGPASSFILE", "PGPASSWORD"):
        if name in os.environ:
            env[name] = os.environ[name]
    # The migration role must use its own URL password or its passfile entry.
    if key == "MIGRATION_DATABASE_URL":
        env.pop("PGPASSWORD", None)
    if login.password is not None:
        env["PGPASSWORD"] = login.password
    env.update(
        PGHOST=HOST, PGPORT=str(DB_PORT), PGDATABASE=DB_NAME, PGUSER=login.role,
        PGCONNECT_TIMEOUT="3", PGOPTIONS="-c default_transaction_read_only=on -c statement_timeout=3000",
        LANG="C", LC_ALL="C",
    )
    query = """
        SELECT current_setting('server_version_num'), host(inet_server_addr()), inet_server_port(), current_database(),
               current_setting('transaction_read_only'), rolsuper, rolbypassrls
        FROM pg_catalog.pg_roles WHERE rolname = current_user
    """
    result = run_probe(
        [native_tool("psql"), "-X", "-w", "-At", "-v", "ON_ERROR_STOP=1", "-c", query],
        env=env,
    )
    if result.returncode:
        error = result.stderr.lower()
        if "no password supplied" in error:
            raise FoundationError(f"DB_PASSWORD_REQUIRED: {key} needs a saved password")
        if "authentication failed" in error:
            raise FoundationError(f"DB_AUTH_FAILED: PostgreSQL rejected the login for {key}")
        raise FoundationError(f"DB_PROBE_FAILED: PostgreSQL query failed for {key} (psql exit {result.returncode})")
    version, *checks = result.stdout.strip().split("|")
    if not re.fullmatch(r"17[0-9]{4}", version) or checks != [HOST, str(DB_PORT), DB_NAME, "on", "f", "f"]:
        raise FoundationError(f"DB_CONTRACT_FAILED: check server version, endpoint and role privileges for {key}")
    return f"17.{int(version[2:])}"
