"""

Tests for file-from tables and the requests that read them

A file-from table (``{file_from: <catalog>, values: ..., params: ...}``) reads
the files of every catalog row that matches the request. These tests cover
where the table form is allowed and the startup checks of its settings, how the
SQL builder writes it, ``api-dock describe``, and requests that read it.

License: BSD 3-Clause

"""
#
# IMPORTS
#
import asyncio
import dataclasses
import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import MagicMock

import duckdb
import pytest
import yaml
from click.testing import CliRunner

from api_dock import catalogs as catalogs_module
from api_dock import database_backends, flask_api, route_mapper
from api_dock.catalogs import CatalogStore
from api_dock.cli import cli
from api_dock.database_config import resolve_table_reference
from api_dock.route_mapper import RouteMapper
from api_dock.storage_auth import setup_table_storage_authentication
from api_dock.sql_builder import (
    build_schema_view_statements,
    build_sql_query_with_tables,
    collect_table_references,
)
from api_dock.types import FileFromSpec, SqlContext, TableReference


#
# CONSTANTS
#
CATALOG: Dict[str, Any] = {
    "sql": "SELECT * FROM (VALUES ('a', 'm', '/files/a.parquet')) t(site_id, model, uri)",
    "columns": ["site_id", "model"],
    "allow": ["/files/"],
}
SITE_TABLE: Dict[str, Any] = {"file_from": "k", "values": {"model": "m"},
                              "params": {"site_id": "site"}}
SITE_ROUTE: Dict[str, Any] = {"route": "sites/{{site}}/", "sql": "SELECT * FROM [[t]]"}
FILE_FROM_KEYS: List[str] = ["file_from", "values", "params", "max_files"]


#
# PUBLIC
#
class TestTableForm:
    """Where a file-from table can be defined, and the startup checks of its settings."""

    def test_allowed_places(self, tmp_path: Path) -> None:
        routes = [
            {"route": "local/{{site}}/", "sql": "SELECT * FROM [[t]]"},
            {"route": "schema/{{site}}/", "sql": "SELECT * FROM [[readings]]"},
            {"route": "qualified/{{site}}/", "sql": "SELECT * FROM [[s1.readings]]"},
            {"route": "global/{{site}}/", "sql": "SELECT * FROM [[g]]"},
        ]
        shared = {"schema": {"s1": {"readings": SITE_TABLE}}, "g": SITE_TABLE}
        mapper = _mapper(tmp_path, {"schema": "s1", "tables": {"t": SITE_TABLE},
                                    "routes": routes}, shared=shared)
        assert mapper.database_names == ["db"]

    def test_settings_not_in_metadata(self) -> None:
        table = {**SITE_TABLE, "max_files": 5, "region": "r1"}
        reference = resolve_table_reference(
            "t", {"tables": {"t": table}}, {"meta": {"public": True}})
        assert reference.uri == ""
        assert reference.file_from == FileFromSpec("k", {"model": "m"}, {"site_id": "site"}, 5)
        assert reference.metadata == {"public": True, "region": "r1"}
        assert not set(FILE_FROM_KEYS) & set(reference.metadata)

    def test_max_files_not_written(self) -> None:
        reference = resolve_table_reference("t", {"tables": {"t": SITE_TABLE}}, None)
        assert reference.file_from.max_files is None
        assert reference.file_from.limit == 50

    def test_refused_as_a_value(self, tmp_path: Path) -> None:
        version = {"tables": {"t": {"uri": "{{lookup.k.uri}}"}},
                   "routes": [{"route": "r/", "sql": "SELECT * FROM [[t]]"}]}
        with pytest.raises(ValueError, match="'k'"):
            _mapper(tmp_path, version)

    @pytest.mark.parametrize("catalog", ["l", "nope", None, ""])
    def test_table_needs_a_catalog(self, tmp_path: Path, catalog: Optional[str]) -> None:
        lookups = {"l": {"sql": "SELECT 1 AS n", "allow": ["/files/"]}}
        _refused(tmp_path, {**SITE_TABLE, "file_from": catalog},
                 "table 't'.*file_from must name a catalog", lookups=lookups)

    @pytest.mark.parametrize("change", [{"values": ["model"]}, {"params": "site"}])
    def test_settings_are_mappings(self, tmp_path: Path, change: Dict[str, Any]) -> None:
        _refused(tmp_path, {**SITE_TABLE, **change}, "table 't'.*must be a mapping")

    def test_needs_a_condition(self, tmp_path: Path) -> None:
        _refused(tmp_path, {"file_from": "k"}, "table 't'.*needs at least one condition")

    def test_unknown_column(self, tmp_path: Path) -> None:
        _refused(tmp_path, {**SITE_TABLE, "values": {"other": "x"}},
                 "table 't'.*catalog 'k' has no column 'other'")

    def test_uri_column_is_not_a_condition(self, tmp_path: Path) -> None:
        _refused(tmp_path, {**SITE_TABLE, "values": {"uri": "x"}},
                 "table 't'.*catalog 'k' has no column 'uri'")

    def test_column_in_values_and_params(self, tmp_path: Path) -> None:
        _refused(tmp_path, {**SITE_TABLE, "values": {"site_id": "a"}},
                 "table 't'.*'site_id' is in both 'values' and 'params'")

    @pytest.mark.parametrize("value", ["a b", "", 5, None])
    def test_bad_fixed_value(self, tmp_path: Path, value: Any) -> None:
        _refused(tmp_path, {**SITE_TABLE, "values": {"model": value}},
                 "table 't'.*value for 'model'")

    @pytest.mark.parametrize("param", ["a b", "self.other", "", 5])
    def test_bad_param_name(self, tmp_path: Path, param: Any) -> None:
        _refused(tmp_path, {**SITE_TABLE, "params": {"site_id": param}},
                 "table 't'.*param for 'site_id'")

    @pytest.mark.parametrize("max_files", [0, -1, "5", True, 1.5])
    def test_bad_max_files(self, tmp_path: Path, max_files: Any) -> None:
        _refused(tmp_path, {**SITE_TABLE, "max_files": max_files},
                 "table 't'.*max_files must be a positive integer")

    @pytest.mark.parametrize("max_files", [5, 50])
    def test_max_files_without_params(self, tmp_path: Path, max_files: int) -> None:
        # 50 is also the default; writing it is still refused.
        _refused(tmp_path, {"file_from": "k", "values": {"model": "m"}, "max_files": max_files},
                 "table 't'.*max_files.*no 'params'", route={"route": "r/",
                                                             "sql": "SELECT * FROM [[t]]"})

    @pytest.mark.parametrize("route", [
        {"route": "r/", "sql": "SELECT * FROM [[t]]"},
        {"route": "r/{{other}}/", "sql": "SELECT * FROM [[t]]"},
        {"route": "r/", "sql": [{"when": "site", "then": "SELECT * FROM [[t]]"},
                                {"else": "SELECT 1"}]},
    ])
    def test_route_must_supply_param(self, tmp_path: Path, route: Dict[str, Any]) -> None:
        _refused(tmp_path, SITE_TABLE, r"route 'r/.*table 't'.*param 'site'", route=route)

    def test_param_with_default(self, tmp_path: Path) -> None:
        route = {"route": "r/", "sql": "SELECT * FROM [[t]]",
                 "query_params": [{"site": {"default": "a"}}]}
        _refused(tmp_path, SITE_TABLE,
                 r"route 'r/.*table 't'.*param 'site' has a default, but file-from tables "
                 r"read only values the request sends; use 'values: \{site_id: \.\.\.\}' "
                 r"for a fixed value, or remove the default", route=route)

    def test_key_not_matched(self, tmp_path: Path) -> None:
        catalogs = {"k": {**CATALOG, "key": ["site_id", "model"]}}
        table = {"file_from": "k", "params": {"site_id": "site"}}
        _refused(tmp_path, table,
                 r"table 't': catalog 'k' has key \[site_id, model\]; the table must match "
                 r"every key column in 'values' or 'params', and does not match 'model'",
                 catalogs=catalogs)

    @pytest.mark.parametrize("table", [
        SITE_TABLE,
        {"file_from": "k", "params": {"site_id": "site", "model": "site"}},
        {"file_from": "k", "values": {"site_id": "a", "model": "m"}},
    ])
    def test_key_matched(self, tmp_path: Path, table: Dict[str, Any]) -> None:
        catalogs = {"k": {**CATALOG, "key": ["site_id", "model"]}}
        route = {"route": "r/{{site}}/", "sql": "SELECT * FROM [[t]]"}
        _mapper(tmp_path, {"tables": {"t": table}, "routes": [route]}, catalogs=catalogs)

    def test_no_key_is_not_checked(self, tmp_path: Path) -> None:
        table = {"file_from": "k", "params": {"site_id": "site"}}
        _mapper(tmp_path, {"tables": {"t": table}, "routes": [SITE_ROUTE]})

    def test_query_param_supplies(self, tmp_path: Path) -> None:
        route = {"route": "r/", "sql": "SELECT * FROM [[t]]",
                 "query_params": [{"site": {"required": False}}]}
        _mapper(tmp_path, {"tables": {"t": SITE_TABLE}, "routes": [route]})

    def test_self_version_needs_versioned_database(self, tmp_path: Path) -> None:
        table = {**SITE_TABLE, "params": {"site_id": "self.version"}}
        route = {"route": "r/", "sql": "SELECT * FROM [[t]]"}
        _refused(tmp_path, table, "table 't'.*self.version needs a versioned database",
                 route=route)
        _mapper(tmp_path / "versioned", {"tables": {"t": table}, "routes": [route]},
                versioned=True)

    def test_self_schema_needs_a_schema(self, tmp_path: Path) -> None:
        table = {**SITE_TABLE, "params": {"site_id": "self.schema"}}
        route = {"route": "r/", "sql": "SELECT * FROM [[t]]"}
        _refused(tmp_path, table, "table 't'.*self.schema needs a database with a 'schema'",
                 route=route)
        _mapper(tmp_path / "with_schema", {"schema": "s1", "tables": {"t": table},
                                           "routes": [route]},
                shared={"schema": {"s1": {"other": "/files/o.parquet"}}})

    @pytest.mark.parametrize("reference", ["*.readings", "group.readings"])
    def test_not_in_a_union(self, tmp_path: Path, reference: str) -> None:
        route = {"route": "u/{{site}}/", "sql": f"SELECT * FROM [[{reference}]] u"}
        with pytest.raises(ValueError, match=r"table 's1.readings'.*union"):
            _mapper(tmp_path, {"routes": [route]},
                    shared={"schema": {"s1": {"readings": SITE_TABLE}}},
                    groups={"group": ["s1"]})

    def test_file_from_with_a_uri(self, tmp_path: Path) -> None:
        _refused(tmp_path, {**SITE_TABLE, "uri": "/files/a.parquet"},
                 "table 't'.*file_from can't be used with 'uri'")

    def test_lookup_sql_can_not_read_it(self, tmp_path: Path) -> None:
        lookups = {"reads": {"sql": "SELECT * FROM [[g]]", "required": True,
                             "allow": ["/files/"]}}
        with pytest.raises(ValueError, match=r"table 'g'.*only.*request"):
            _mapper(tmp_path, {"routes": [{"route": "one", "sql": "SELECT 1"}]},
                    shared={"g": SITE_TABLE}, lookups=lookups)


class TestSqlBuilder:
    """How the SQL builder writes a file-from table."""

    def test_files_are_literals(self) -> None:
        sql, values, tables = _build("SELECT * FROM [[t]]", files=["/files/a.parquet",
                                                                   "/files/it's.parquet"])
        assert "read_parquet(['/files/a.parquet', '/files/it''s.parquet']) AS t" in sql
        assert values == []
        assert tables[0].files == ["/files/a.parquet", "/files/it's.parquet"]
        assert tables[0].uri == ""

    def test_name_outside_from(self) -> None:
        sql, _, _ = _build("SELECT [[t]].* FROM [[t]]")
        assert sql.startswith("SELECT t.* FROM read_parquet(")

    def test_qualified_reference_reads_every_file(self) -> None:
        sql, _, tables = _build("SELECT * FROM [[s1.readings]]",
                                files=["/files/a.parquet", "/files/b.parquet"])
        assert "FROM s1.readings" in sql
        assert ("CREATE OR REPLACE VIEW s1.readings AS SELECT * FROM "
                "read_parquet(['/files/a.parquet', '/files/b.parquet'])"
                ) in build_schema_view_statements(tables)

    def test_request_values(self) -> None:
        seen: List[Dict[str, List[str]]] = []
        _build("SELECT * FROM [[t]] WHERE x = {{day}}", seen=seen,
               path={"site": "p", "day": "d", "self.name": "path"},
               query={"site": "q2", "self.name": "query"},
               multi={"site": ["q1", "q2"]})
        assert seen[0]["site"] == ["p"]
        assert seen[0]["day"] == ["d"]
        assert seen[0]["self.name"] == ["db"]
        assert seen[0]["self.version"] == ["1.0"]
        assert seen[0]["self.schema"] == ["s1"]

    def test_declared_query_param_values(self) -> None:
        seen: List[Dict[str, List[str]]] = []
        _build("SELECT * FROM [[t]]", seen=seen, path={},
               query={"site": "q2", "other": "o"}, multi={"site": ["q1", "q2"]},
               query_params=[{"site": {"required": False}}])
        assert seen[0]["site"] == ["q1", "q2"]
        assert "other" not in seen[0]

    def test_path_variable_wins_over_declared_query_param(self) -> None:
        seen: List[Dict[str, List[str]]] = []
        _build("SELECT * FROM [[t]]", seen=seen, path={"site": "p"},
               query={"site": "q"}, query_params=[{"site": {"required": False}}])
        assert seen[0]["site"] == ["p"]

    def test_resolved_once_per_name(self) -> None:
        seen: List[Dict[str, List[str]]] = []
        _build("SELECT * FROM [[t]] JOIN [[t]] USING (x)", seen=seen)
        assert len(seen) == 1

    def test_no_resolver_refused(self) -> None:
        with pytest.raises(ValueError, match=r"table 't'.*only.*request"):
            build_sql_query_with_tables({"sql": "SELECT * FROM [[t]]"}, _version(),
                                        shared_config=_shared(), context=SqlContext())

    def test_collecting_needs_no_resolver(self) -> None:
        tables = collect_table_references("SELECT * FROM [[t]]", _version(), _shared())
        assert tables[0].is_file_from and tables[0].files is None


class TestRequests:
    """Requests that read file-from tables, through the route mapper."""

    def test_path_route(self, tmp_path: Path) -> None:
        assert _get(_served(tmp_path), "sites/a/") == (200, [1, 2])

    @pytest.mark.parametrize("sites", [["b"], ["a", "b"]])
    def test_query_does_not_replace_a_path_variable(self, tmp_path: Path,
                                                    sites: List[str]) -> None:
        assert _get(_served(tmp_path), "sites/a/", site=sites) == (200, [1, 2])

    def test_list_of_values(self, tmp_path: Path) -> None:
        assert _get(_served(tmp_path), "list/", site=["a", "b"]) == (200, [1, 2, 3])

    @pytest.mark.parametrize("path, query, status, error", [
        ("sites/z/", {}, 404, "Not found"),
        ("pairs/", {"site": ["a", "b"], "model": ["m", "n"]}, 400, "Too many files: at most 2"),
        ("models/m/", {}, 500, "Catalog error"),
        ("sites/dup/", {}, 500, "Catalog error"),
        ("later/a/", {}, 503, "Database unavailable"),
    ])
    def test_errors_reach_the_client(self, tmp_path: Path, path: str,
                                     query: Dict[str, List[str]], status: int,
                                     error: str) -> None:
        assert _get(_served(tmp_path), path, **query) == (status, {"error": error})

    def test_fixed_value_selects_rows(self, tmp_path: Path) -> None:
        files = _data_files(tmp_path)
        route = {"route": "sites/{{site}}/", "sql": "SELECT id FROM [[readings]] ORDER BY id"}
        shared = {"schema": {
            "s1": {"readings": {**SITE_TABLE, "values": {"model": "m"}}},
            "s2": {"readings": {**SITE_TABLE, "values": {"model": "n"}}},
        }}
        config = _write_config(tmp_path, {"schema": "s1", "routes": [route]}, shared=shared,
                               catalogs={"k": _catalog(files, required=True)},
                               others={"db2": {"schema": "s2", "routes": [route]}})
        mapper = RouteMapper(config)
        assert _get(mapper, "sites/a/") == (200, [1, 2])
        assert _get(mapper, "sites/a/", database="db2") == (200, [10])

    @pytest.mark.parametrize("param, ids", [
        ("self.schema", [1, 2]), ("self.name", [3]), ("self.version", [10]),
    ])
    def test_param_from_the_database(self, tmp_path: Path, param: str, ids: List[int]) -> None:
        files = _data_files(tmp_path)
        rows = [("s1", files["a"]), ("db", files["b"]), ("1.0", files["a_n"])]
        owners = {"sql": _owner_sql(rows), "columns": ["owner"], "allow": [files["dir"]],
                  "required": True}
        version = {"schema": "s1", "tables": {"o": {"file_from": "owners",
                                                    "params": {"owner": param}}},
                   "routes": [{"route": "own/", "sql": "SELECT id FROM [[o]] ORDER BY id"}]}
        config = _write_config(tmp_path, version, versioned=True, catalogs={"owners": owners},
                               shared={"schema": {"s1": {"x": files["a"]}}})
        assert _get(RouteMapper(config), "1.0/own/") == (200, ids)

    @pytest.mark.parametrize("value", ["a' OR '1'='1", "a%27%20OR%201=1", "a;DROP TABLE k"])
    def test_request_values_never_reach_the_sql(self, tmp_path: Path, value: str) -> None:
        mapper = _served(tmp_path)
        assert _get(mapper, "list/", site=[value]) == (404, {"error": "Not found"})
        assert _get(mapper, "sites/a/") == (200, [1, 2])

    def test_no_rows_is_not_found(self, tmp_path: Path) -> None:
        mapper = _served(tmp_path, where="WHERE false")
        assert mapper.catalogs.results["k"].row_count == 0
        assert _get(mapper, "sites/a/") == (404, {"error": "Not found"})

    def test_no_run_yet_then_refresh(self, tmp_path: Path) -> None:
        mapper = _served(tmp_path)
        assert _get(mapper, "later/a/") == (503, {"error": "Database unavailable"})
        assert mapper.catalogs.run(["k2"])["refreshed"] == ["k2"]
        assert _get(mapper, "later/a/") == (200, [1, 2])

    def test_flask(self, tmp_path: Path) -> None:
        _served(tmp_path)
        client = flask_api.create_app(str(tmp_path / "api_dock_config" / "config.yaml")
                                      ).test_client()
        response = client.get("/db/list/?site=a&site=b")
        assert response.status_code == 200
        assert [row["id"] for row in response.get_json()] == [1, 2, 3]

    def test_local_table_files_authenticated(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mapper = _served(tmp_path, table_metadata={"region": "us-east-9", "public": False})
        seen: List[List[TableReference]] = []

        def record(conn: Any, tables: List[TableReference]) -> Dict[str, bool]:
            seen.append(list(tables))
            return setup_table_storage_authentication(conn, tables)

        monkeypatch.setattr(database_backends, "setup_table_storage_authentication", record)
        assert _get(mapper, "sites/a/")[0] == 200
        tables = {table.sql_name: table for table in seen[0]}
        assert tables["t"].files == [str(tmp_path / "files" / "a.parquet")]
        assert tables["t"].metadata["region"] == "us-east-9"
        assert all(not table.is_file_from or table.files for table in seen[0])

    def test_main_query_takes_one_slot(self, tmp_path: Path) -> None:
        mapper = _served(tmp_path, settings={"duckdb": {"max_concurrent_queries": 1}})
        slots = MagicMock()
        mapper.duckdb_backend._slots = slots
        assert _get(mapper, "sites/a/") == (200, [1, 2])
        slots.acquire.assert_called_once()

    def test_route_without_catalog_builds_on_the_loop(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        mapper = _served(tmp_path)
        opened: List[bool] = []
        original = CatalogStore.reader

        def reader(store: CatalogStore) -> Any:
            opened.append(True)
            return original(store)

        monkeypatch.setattr(CatalogStore, "reader", reader)
        assert _get(mapper, "one/") == (200, [{"n": 1}])
        assert opened == []
        assert _get(mapper, "sites/a/") == (200, [1, 2])
        assert opened == [True]


class TestTimer:
    """Catalogs that are not required load after startup, on their own timer."""

    def test_timer_starts_with_catalogs_only(self, tmp_path: Path) -> None:
        mapper = RouteMapper(_write_config(tmp_path, {"routes": [SITE_ROUTE],
                                                      "tables": {"t": SITE_TABLE}}))

        async def run() -> None:
            await mapper.start()
            task = mapper._catalog_refresh_task
            assert task is not None
            assert mapper._refresh_task is None
            await mapper.aclose()
            assert task.cancelled() or task.done()
            assert mapper._catalog_refresh_task is None
        asyncio.run(run())

    def test_optional_catalog_loads_after_start(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(route_mapper, "MIN_REFRESH_WAIT", 0.01)
        mapper = _served(tmp_path)

        async def run() -> List[Tuple[int, Any]]:
            answers = [await _request(mapper, "later/a/")]
            await mapper.start()
            await _until(lambda: mapper.catalogs.results["k2"].fetched_at is not None)
            answers.append(await _request(mapper, "later/a/"))
            await mapper.aclose()
            return answers
        assert asyncio.run(run()) == [(503, {"error": "Database unavailable"}), (200, [1, 2])]

    def test_slow_catalog_does_not_delay_lookups(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(route_mapper, "MIN_REFRESH_WAIT", 0.01)
        lookups = {"l": {"sql": "SELECT 1 AS n", "refresh": "0.1s", "allow": ["/files/"]}}
        mapper = _served(tmp_path, lookups=lookups)
        release, writing = threading.Event(), threading.Event()
        original = catalogs_module._write_file

        def slow_write(*args: Any) -> None:
            writing.set()
            release.wait(10)
            original(*args)

        monkeypatch.setattr(catalogs_module, "_write_file", slow_write)
        before = mapper.lookups.results["l"].fetched_at

        async def run() -> bool:
            await mapper.start()
            started = await _until(writing.is_set, seconds=5)
            refreshed = started and await _until(
                lambda: mapper.lookups.results["l"].fetched_at != before, seconds=5)
            release.set()
            if started:
                await _until(lambda: mapper.catalogs.results["k2"].fetched_at is not None)
            await mapper.aclose()
            return started and refreshed
        assert asyncio.run(run())

    def test_aclose_waits_for_a_running_refresh(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(route_mapper, "MIN_REFRESH_WAIT", 0.01)
        mapper = _served(tmp_path)
        release, writing = threading.Event(), threading.Event()
        original = catalogs_module._write_file

        def slow_write(*args: Any) -> None:
            writing.set()
            release.wait(10)
            original(*args)

        monkeypatch.setattr(catalogs_module, "_write_file", slow_write)

        async def run() -> Tuple[bool, bool, Any]:
            await mapper.start()
            assert await _until(writing.is_set, seconds=5)
            closing = asyncio.create_task(mapper.aclose())
            await asyncio.sleep(0.2)
            waited = not closing.done()
            release.set()
            await asyncio.wait_for(closing, 5)
            await mapper.start()
            restarted = mapper._catalog_refresh_task is not None
            return waited, restarted, await _request(mapper, "sites/a/")
        waited, restarted, answer = asyncio.run(run())
        assert waited
        assert mapper.catalogs.results["k2"].error is None
        assert mapper.catalogs.files is None
        assert not restarted
        assert answer[0] == 503

    def test_background_refresh_with_catalogs_only(self, tmp_path: Path) -> None:
        mapper = _served(tmp_path)
        assert mapper.catalogs.due() == ["k2"]
        mapper.refresh_due_catalogs_in_background()
        mapper._catalog_refresh_thread.join(10)
        assert mapper.catalogs.results["k2"].fetched_at is not None

    def test_flask_requests_start_the_catalog_refresh(self, tmp_path: Path) -> None:
        _served(tmp_path)
        app = flask_api.create_app(str(tmp_path / "api_dock_config" / "config.yaml"))
        client = app.test_client()
        client.get("/db/one/")
        mapper = app.config["route_mapper"]
        mapper._catalog_refresh_thread.join(10)
        assert client.get("/db/later/a/").status_code == 200


class TestDescribe:
    """``api-dock describe`` shows a file-from table without reading the catalog."""

    def test_file_from_table(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _write_config(tmp_path, {"tables": {"t": SITE_TABLE}, "routes": [SITE_ROUTE]})
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(cli, ["describe"])
        assert result.exit_code == 0, result.output
        assert "t: <files from k where model=m, site_id=<site>>" in result.output
        assert "<files from k where model=m, site_id=<site>>']) AS t" in result.output
        assert "not expanded" not in result.output


#
# INTERNAL
#
def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def _write_config(root: Path, version: Dict[str, Any], shared: Optional[Dict[str, Any]] = None,
                  catalogs: Optional[Dict[str, Any]] = None,
                  lookups: Optional[Dict[str, Any]] = None,
                  groups: Optional[Dict[str, List[str]]] = None, versioned: bool = False,
                  settings: Optional[Dict[str, Any]] = None,
                  others: Optional[Dict[str, Dict[str, Any]]] = None) -> str:
    """Write a config with one database 'db'; return the main config's path."""
    config_dir = root / "api_dock_config"
    (root / "catalogs").mkdir(parents=True, exist_ok=True)
    shared_file: Dict[str, Any] = {"catalogs": {"k": CATALOG} if catalogs is None else catalogs,
                                   "lookups": lookups or {}, "database": shared or {}}
    if groups:
        shared_file["schema_groups"] = groups
    _write(config_dir / "databases" / "config.yaml", shared_file)
    database = {"name": "db", **version}
    if versioned:
        _write(config_dir / "databases" / "db" / "1.0.yaml", database)
    else:
        _write(config_dir / "databases" / "db.yaml", database)
    for other, other_version in (others or {}).items():
        _write(config_dir / "databases" / f"{other}.yaml", {"name": other, **other_version})
    _write(config_dir / "config.yaml", {
        "name": "t", "databases": ["db"] + list(others or {}),
        "settings": {"catalogs": {"directory": str(root / "catalogs")}, **(settings or {})},
    })
    return str(config_dir / "config.yaml")


def _mapper(root: Path, version: Dict[str, Any], **options: Any) -> RouteMapper:
    root.mkdir(parents=True, exist_ok=True)
    return RouteMapper(_write_config(root, version, **options), open_catalogs=False)


def _refused(root: Path, table: Dict[str, Any], message: str,
             route: Optional[Dict[str, Any]] = None, **options: Any) -> None:
    version = {"tables": {"t": table}, "routes": [route or SITE_ROUTE]}
    with pytest.raises(ValueError, match=message):
        _mapper(root, version, **options)


def _version() -> Dict[str, Any]:
    return {"name": "db", "schema": "s1", "tables": {"t": SITE_TABLE}}


def _shared() -> Dict[str, Any]:
    return {"schema": {"s1": {"readings": SITE_TABLE}}}


def _build(sql: str, files: Optional[List[str]] = None,
           seen: Optional[List[Dict[str, List[str]]]] = None,
           path: Optional[Dict[str, str]] = None, query: Optional[Dict[str, str]] = None,
           multi: Optional[Dict[str, List[str]]] = None,
           query_params: Optional[List[Dict[str, Any]]] = None) -> Any:
    """Build SQL with a stub resolver that gives each file-from table ``files``."""
    def resolve(reference: TableReference, values: Dict[str, List[str]]) -> TableReference:
        if seen is not None:
            seen.append(values)
        return dataclasses.replace(reference, files=files or ["/files/a.parquet"])

    context = SqlContext(name="db", version="1.0", file_from=resolve)
    return build_sql_query_with_tables(
        {"sql": sql, "query_params": query_params or []}, _version(),
        path_params={"site": "a", "day": "d"} if path is None else path,
        query_params=query, multi_query_params=multi, shared_config=_shared(),
        context=context,
    )


def _data_files(root: Path) -> Dict[str, str]:
    """Write the data files (an ``id`` column each); return name -> path, and "dir"."""
    folder = root / "files"
    folder.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect()
    paths = {"dir": str(folder) + "/"}
    for name, ids in {"a": [1, 2], "b": [3], "a_n": [10], "d1": [20], "d2": [21]}.items():
        paths[name] = str(folder / f"{name}.parquet")
        values = ", ".join(f"({i})" for i in ids)
        conn.execute(f"COPY (SELECT * FROM (VALUES {values}) t(id)) TO '{paths[name]}'")
    return paths


def _catalog(files: Dict[str, str], where: str = "", required: bool = False) -> Dict[str, Any]:
    """Catalog rows: sites a and b (model m), a (model n), and dup twice (model m)."""
    rows = [("a", "m", files["a"]), ("b", "m", files["b"]), ("a", "n", files["a_n"]),
            ("dup", "m", files["d1"]), ("dup", "m", files["d2"])]
    values = ", ".join(f"('{site}', '{model}', '{uri}')" for site, model, uri in rows)
    return {"sql": f"SELECT * FROM (VALUES {values}) t(site_id, model, uri) {where}",
            "columns": ["site_id", "model"],
            "allow": [files["dir"]], "required": required}


def _owner_sql(rows: List[Tuple[str, str]]) -> str:
    values = ", ".join(f"('{owner}', '{uri}')" for owner, uri in rows)
    return f"SELECT * FROM (VALUES {values}) t(owner, uri)"


def _served(root: Path, where: str = "", settings: Optional[Dict[str, Any]] = None,
            table_metadata: Optional[Dict[str, Any]] = None,
            lookups: Optional[Dict[str, Any]] = None) -> RouteMapper:
    """A mapper whose catalog 'k' loaded at startup and whose 'k2' has not loaded."""
    files = _data_files(root)
    query_site = [{"site": {"required": False}}]
    version = {
        "tables": {
            "t": {**SITE_TABLE, **(table_metadata or {})},
            "by_model": {"file_from": "k", "params": {"model": "model"}, "max_files": 2},
            "pairs": {"file_from": "k", "params": {"site_id": "site", "model": "model"},
                      "max_files": 2},
            "later": {"file_from": "k2", "params": {"site_id": "site"}, "values": {"model": "m"}},
        },
        "routes": [
            {"route": "sites/{{site}}/", "sql": "SELECT id FROM [[t]] ORDER BY id"},
            {"route": "list/", "sql": "SELECT id FROM [[t]] ORDER BY id",
             "query_params": query_site},
            {"route": "models/{{model}}/", "sql": "SELECT id FROM [[by_model]] ORDER BY id"},
            {"route": "pairs/", "sql": "SELECT id FROM [[pairs]] ORDER BY id",
             "query_params": [{"site": {"required": False}}, {"model": {"required": False}}]},
            {"route": "later/{{site}}/", "sql": "SELECT id FROM [[later]] ORDER BY id"},
            {"route": "one/", "sql": "SELECT 1 AS n"},
        ],
    }
    catalogs = {"k": _catalog(files, where, required=True), "k2": _catalog(files)}
    return RouteMapper(_write_config(root, version, catalogs=catalogs, settings=settings,
                                     lookups=lookups))


def _get(mapper: RouteMapper, path: str, database: str = "db",
         **multi: List[str]) -> Tuple[int, Any]:
    """Request a database route; return the status and the ids (or the body)."""
    return asyncio.run(_request(mapper, path, database, **multi))


async def _request(mapper: RouteMapper, path: str, database: str = "db",
                   **multi: List[str]) -> Tuple[int, Any]:
    """Request a database route on the running event loop (see _get)."""
    query = {name: values[-1] for name, values in multi.items()}
    response = await mapper.map_database_route(
        database, path, query_params=query, multi_query_params=multi)
    body = json.loads(response.content)
    if response.status_code == 200 and body and "id" in body[0]:
        return response.status_code, [row["id"] for row in body]
    return response.status_code, body


async def _until(condition: Any, seconds: float = 10.0) -> bool:
    """Wait on the event loop until ``condition()`` is true; return whether it became true."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.02)
    return False
