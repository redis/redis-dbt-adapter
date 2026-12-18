"""dbt sources over the driver's live and unmanaged HASH tables.

The test profile builds dbt models in managed schemas. Live tables
(application-owned HASHes, driver-owned Search index)
and unmanaged tables (application-owned HASHes and index) can be sources for
any model or snapshot once the profile's driver_options enable them. Models over
live tables need driver v0.0.33 or later. A minimal RESP client stands in for the
application: it writes the HASHes, creates and drops the unmanaged index, and
deletes the live table's keys, which the driver's DROP TABLE keeps.
"""

import os
import socket
import ssl
import time
from decimal import Decimal
from urllib.parse import urlsplit

import pytest

from dbt.tests.util import run_dbt

pytestmark = pytest.mark.skipif(
    os.environ.get("REDIS_ADBC_TRANSPORT") == "flightsql",
    reason="adbc.redis.* options are configured on the Flight server, not in client profiles",
)

TABLE_MODE_OPTIONS = {
    "adbc.redis.live_tables": True,
    # The driver requires the mode before foreign_indexes is enabled.
    "adbc.redis.foreign_indexes_mode": "unmanaged",
    "adbc.redis.foreign_indexes": True,
    "adbc.redis.foreign_indexes_discovery": "reference",
}

USERS = {"1": ("Ada", 37), "2": ("Grace", 38), "3": ("Linus", 29)}
ORDERS = {"1": (1, "12.5", "paid"), "2": (2, "40", "paid"), "3": (1, "7.25", "refunded")}


class Application:
    """A RESP2 connection to the test database, as an application would hold."""

    def __init__(self):
        uri = urlsplit(os.environ["REDIS_URI"])
        context = ssl.create_default_context(cafile=os.environ.get("REDIS_TLS_CA_FILE") or None)
        self.sock = context.wrap_socket(
            socket.create_connection((uri.hostname, uri.port), timeout=30),
            server_hostname=uri.hostname,
        )
        self.stream = self.sock.makefile("rb")
        self.call("AUTH", os.environ["REDIS_USERNAME"], os.environ["REDIS_PASSWORD"])

    def call(self, *args):
        parts = [str(arg).encode() for arg in args]
        self.sock.sendall(b"*%d\r\n" % len(parts) + b"".join(
            b"$%d\r\n%s\r\n" % (len(part), part) for part in parts))
        return self.read()

    def read(self):
        line = self.stream.readline()
        if not line:
            raise ConnectionError("Redis closed the connection")
        kind, value = line[:1], line[1:-2]
        if kind == b"-":
            raise RuntimeError(value.decode())
        if kind == b"+":
            return value.decode()
        if kind == b":":
            return int(value)
        if kind == b"$":
            if int(value) == -1:
                return None
            data = self.stream.read(int(value))
            self.stream.read(2)
            return data.decode()
        if kind == b"*":
            return [self.read() for _ in range(int(value))]
        raise RuntimeError("unexpected Redis reply")

    def close(self):
        self.stream.close()
        self.sock.close()


def wait_for(check, description, seconds=60):
    """Search indexes HASH writes asynchronously."""
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {description}")
        time.sleep(0.2)


SOURCES = """
sources:
  - name: live
    schema: redis_live
    tables:
      - name: users
        identifier: {live_table}
        columns:
          - name: __key
            data_tests: [unique, not_null]
          - name: name
            data_tests: [not_null]
  - name: unmanaged
    schema: redis_foreign
    tables:
      - name: orders
        identifier: {foreign_index}
        columns:
          - name: user_id
            data_tests: [not_null]
          - name: status
            data_tests:
              - accepted_values:
                  arguments:
                    values: [paid, refunded]
"""

MODELS = {
    # Live sources: every materialization.
    "live_adults.sql": """
{{ config(materialized='ephemeral') }}
select name, age from {{ source('live', 'users') }} where age >= 30
""",
    "live_users_table.sql": """
{{ config(materialized='table') }}
select name, age from {{ source('live', 'users') }}
""",
    "live_users_view.sql": """
{{ config(materialized='view') }}
select name, age from {{ source('live', 'users') }}
""",
    "live_users_incremental.sql": """
{{ config(materialized='incremental', unique_key='name', incremental_strategy='merge') }}
select name, age from {{ source('live', 'users') }}
""",
    # Unmanaged sources: every materialization.
    "orders.sql": """
{{ config(materialized='view') }}
select __key as order_key, user_id, amount, status from {{ source('unmanaged', 'orders') }}
""",
    "paid_totals.sql": """
{{ config(materialized='table') }}
select user_id, sum(amount) as total_amount, count(*) as order_count
from {{ source('unmanaged', 'orders') }}
where status = 'paid'
group by user_id
""",
    "order_totals.sql": """
{{ config(materialized='incremental', unique_key='user_id', incremental_strategy='merge') }}
select user_id, sum(amount) as total_amount from {{ source('unmanaged', 'orders') }} group by user_id
""",
}

SNAPSHOTS = """
snapshots:
  - name: orders_snapshot
    relation: ref('orders')
    config:
      unique_key: order_key
      strategy: check
      check_cols: [status]
  - name: live_users_snapshot
    relation: source('live', 'users')
    config:
      unique_key: name
      strategy: check
      check_cols: [age]
"""

LIVE_TEST = """
select * from {{ ref('live_adults') }} where age < 30
"""


class TestDriverTableModeSources:
    @pytest.fixture(scope="class")
    def names(self, unique_schema):
        return {
            "live_table": f"{unique_schema}_users",
            "live_prefix": f"{unique_schema}:users:",
            "foreign_index": f"{unique_schema}_orders",
            "foreign_prefix": f"{unique_schema}:orders:",
        }

    @pytest.fixture(scope="class")
    def application(self, names):
        """The application's connection. It deletes the HASHes it wrote."""
        app = Application()
        try:
            yield app
        finally:
            for key in ("1", "2", "3", "4"):
                app.call("DEL", names["foreign_prefix"] + key, names["live_prefix"] + key)
            app.close()

    @pytest.fixture(scope="class")
    def dbt_profile_target(self, dbt_profile_target):
        options = dict(dbt_profile_target.get("driver_options") or {}, **TABLE_MODE_OPTIONS)
        return dict(dbt_profile_target, driver_options=options)

    @pytest.fixture(scope="class")
    def models(self, names):
        return {"sources.yml": SOURCES.format(**names), **MODELS}

    @pytest.fixture(scope="class")
    def snapshots(self):
        return {"orders_snapshot.yml": SNAPSHOTS}

    @pytest.fixture(scope="class")
    def tests(self):
        return {"live_adults_are_30_plus.sql": LIVE_TEST}

    @pytest.fixture(scope="class", autouse=True)
    def registrations(self, project, application, names):
        """The application writes its data, then both tables are registered.

        The application writes only after the project's setup has connected.
        The first driver connection to a fresh database creates the driver's
        catalog, and a connection without these options refuses to create it
        once the database holds keys or Search indexes, so writing earlier
        would fail other tests that connect in parallel. The driver registers
        the unmanaged index when first queried. DROP TABLE keeps the source
        HASHes; the application fixture deletes them.
        """
        orders, index = names["foreign_prefix"], names["foreign_index"]
        users, live = names["live_prefix"], f'redis_live."{names["live_table"]}"'

        def index_ready():
            reply = application.call("FT.INFO", index)
            info = dict(zip(reply[::2], reply[1::2]))
            assert int(info["hash_indexing_failures"]) == 0, info["Index Errors"]
            return (int(info["indexing"]) == 0 and float(info["percent_indexed"]) >= 1
                    and int(info["num_docs"]) == len(ORDERS))

        try:
            for key, (user_id, amount, status) in ORDERS.items():
                application.call("HSET", orders + key, "user_id", user_id, "amount", amount, "status", status)
            application.call("FT.CREATE", index, "ON", "HASH", "PREFIX", 1, orders, "SCHEMA",
                             "user_id", "NUMERIC", "amount", "NUMERIC", "status", "TAG")
            wait_for(index_ready, "the unmanaged index's initial scan")
            project.run_sql(f"create table {live} (name text, age bigint) with (prefix = '{users}')")
            for key, (name, age) in USERS.items():
                application.call("HSET", users + key, "name", name, "age", age)
            self.wait_for_value(project, f"select count(*) from {live}", len(USERS))
            self.wait_for_value(project, f'select count(*) from redis_foreign."{index}"', len(ORDERS))
            yield
        finally:
            try:
                project.run_sql(f"drop table if exists {live}")
            finally:
                try:
                    project.run_sql(f'drop table if exists redis_foreign."{index}"')
                finally:
                    try:
                        application.call("FT.DROPINDEX", index)
                    except RuntimeError:  # FT.CREATE didn't run
                        pass

    @staticmethod
    def wait_for_value(project, sql, expected):
        wait_for(lambda: project.run_sql(sql, fetch="one")[0] == expected, f"{sql} = {expected!r}")

    def test_sources_feed_every_materialization(self, project, application, names):
        results = run_dbt(["build"])
        assert {r.node.name for r in results} >= {
            "live_adults_are_30_plus", "live_users_table", "live_users_view", "live_users_incremental",
            "live_users_snapshot", "orders", "paid_totals", "order_totals", "orders_snapshot"}
        assert len([r for r in results if r.node.resource_type == "test"]) == 6

        schema = project.test_schema
        users_sql = "select name, age from {} order by name"
        initial_users = [("Ada", 37), ("Grace", 38), ("Linus", 29)]
        assert project.run_sql(users_sql.format(f"{schema}.live_users_table"), fetch="all") == initial_users
        assert project.run_sql(
            f"select user_id, total_amount, order_count from {schema}.paid_totals order by user_id",
            fetch="all") == [(1, Decimal("12.50"), 1), (2, Decimal("40.00"), 1)]

        # The application changes its data in place.
        orders, users = names["foreign_prefix"], names["live_prefix"]
        live, foreign = f'redis_live."{names["live_table"]}"', f'redis_foreign."{names["foreign_index"]}"'
        application.call("HSET", orders + "3", "status", "paid")
        application.call("HSET", orders + "4", "user_id", 2, "amount", "10", "status", "paid")
        application.call("HSET", users + "2", "age", 39)
        application.call("HSET", users + "4", "name", "Edsger", "age", 72)
        self.wait_for_value(project, f"select count(*) from {foreign}", 4)
        self.wait_for_value(project, f"select count(*) from {live}", 4)
        self.wait_for_value(project, f"select age from {live} where name = 'Grace'", 39)

        # A view reads the live rows at each query; a table keeps its copy until rebuilt.
        current_users = [("Ada", 37), ("Edsger", 72), ("Grace", 39), ("Linus", 29)]
        assert project.run_sql(users_sql.format(f"{schema}.live_users_view"), fetch="all") == current_users
        assert project.run_sql(users_sql.format(f"{schema}.live_users_table"), fetch="all") == initial_users

        run_dbt(["build"])
        for model in ("live_users_table", "live_users_incremental"):
            assert project.run_sql(users_sql.format(f"{schema}.{model}"), fetch="all") == current_users
        assert project.run_sql(
            f"select age, dbt_valid_to is null from {schema}.live_users_snapshot "
            "where name = 'Grace' order by age",
            fetch="all") == [(38, False), (39, True)]
        assert project.run_sql(
            f"select user_id, total_amount, order_count from {schema}.paid_totals order by user_id",
            fetch="all") == [(1, Decimal("19.75"), 2), (2, Decimal("50.00"), 2)]
        assert project.run_sql(
            f"select user_id, total_amount from {schema}.order_totals order by user_id",
            fetch="all") == [(1, Decimal("19.75")), (2, Decimal("50.00"))]
        assert project.run_sql(
            f"select status, dbt_valid_to is null from {schema}.orders_snapshot "
            f"where order_key = '{orders}3' order by status",
            fetch="all") == [("paid", True), ("refunded", False)]
