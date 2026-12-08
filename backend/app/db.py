"""Connections scoped to the configured OpsLedger database and one schema."""

from contextlib import contextmanager
from functools import lru_cache
import os

from sqlalchemy import URL, create_engine, text

from backend.app.native import DB_NAME, DB_PORT, HOST, FoundationError, database_login, local_settings


def make_engine(login, *, database=DB_NAME):
    if os.environ.get("PGSERVICE"):
        raise FoundationError("DB_CONFIG_INVALID: use the project database settings without PGSERVICE")
    url = URL.create(
        "postgresql+psycopg", username=login.role, password=login.password,
        host=HOST, port=DB_PORT, database=database,
    )
    return create_engine(
        url, hide_parameters=True, pool_pre_ping=True,
        connect_args={
            "hostaddr": HOST, "connect_timeout": 3,
            "target_session_attrs": "any",
            "options": "-c search_path=pg_catalog,pg_temp -c statement_timeout=8000 -c lock_timeout=5000",
        },
    )


def run(connection, statement, **parameters):
    return connection.execute(text(statement), parameters)


def set_schema(connection, schema):
    identifier = connection.dialect.identifier_preparer.quote_identifier(schema)
    # PostgreSQL implicitly resolves pg_catalog first. Declare the target schema
    # first for unqualified CREATE and list pg_temp last to prevent shadowing.
    connection.exec_driver_sql(f"SET LOCAL search_path = {identifier}, pg_temp")


class Database:
    def __init__(self, engine, schema="public"):
        self.engine = engine
        self.schema = schema

    @contextmanager
    def transaction(self):
        with self.engine.begin() as connection:
            set_schema(connection, self.schema)
            yield connection


@lru_cache(maxsize=1)
def application_database():
    return Database(make_engine(database_login(local_settings(), "DATABASE_URL")))
