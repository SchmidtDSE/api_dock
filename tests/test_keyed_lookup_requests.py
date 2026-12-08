"""

Tests for keyed tables: the table form, the URI checks, and requests

A keyed table is a table defined as ``{lookup: <name>}`` for a keyed lookup.
Each request selects the lookup's row by the request's key values and reads
the file in that row's ``uri`` column. Covers the table form, the URI checks
of every row, the startup checks, the responses (404, 400, 503), the snapshot
of rows that a request reads, and ``api-dock describe``. The index and data
files are local Parquet files.

License: BSD 3-Clause

"""
#
# IMPORTS
#
import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import duckdb
import pytest
import yaml
from click.testing import CliRunner
from fastapi.testclient import TestClient

from api_dock import fast_api, flask_api
from api_dock.cli import cli
from api_dock.route_mapper import RouteMapper
from api_dock.sql_builder import (
    build_sql_query_with_tables,
    collect_table_references,
    KeyedTableError,
)
from api_dock.types import SqlContext


#
# CONSTANTS
#
SITE_AND_DAY_KEY: List[Dict[str, str]] = [
    {"column": "site_id", "param": "site_id"},
    {"column": "day", "param": "day"},
]
SITE_KEY: List[Dict[str, str]] = [{"column": "site_id", "param": "site_id"}]
# (site, day) of each data file in the index.
FILES: List[Tuple[str, str]] = [("a17", "d1"), ("a17", "d2"), ("b02", "d1")]
SITES: List[str] = ["a17", "b02"]
KEYED_TABLE: Dict[str, str] = {"lookup": "site_files"}
ROUTES: List[Dict[str, Any]] = [
    {"route": "sites/{{site_id}}/days/{{day}}/readings/",
     "sql": "SELECT [[site_readings]].* FROM [[site_readings]] ORDER BY id"},
    {"route": "readings/",
     "sql": [{"when": "site_id",
              "then": "SELECT [[site_readings]].* FROM [[site_readings]] ORDER BY id"},
             {"else": "SELECT [[readings]].* FROM [[readings]] ORDER BY id"}],
     "query_params": [{"site_id": {"required": False}}, {"day": {"required": False}}]},
    {"route": "echo/{{site_id}}/{{day}}/",
     "sql": "SELECT {{site_id}} AS asked, [[site_readings]].* FROM [[site_readings]] "
            "ORDER BY id"},
    {"route": "info/{{site_id}}/{{day}}/",
     "sql": "SELECT site_readings.id, site_info.label FROM [[site_readings]], [[site_info]] "
            "ORDER BY site_readings.id"},
    {"route": "pair/{{site_id}}/{{day}}/",
     "sql": "SELECT count(*) AS n FROM [[site_readings]], [[day_copy]] "
            "WHERE site_readings.id = day_copy.id"},
    {"route": "qualified/{{site_id}}/{{day}}/",
     "sql": "SELECT * FROM [[survey_s.site_readings]] ORDER BY id"},
]


#
# PUBLIC
#
class TestTableForm:
    """A keyed lookup is used as a table, ``{lookup: <name>}``, and nowhere else."""

    def test_allowed_places(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path)
        assert mapper.database_names == ["survey"]

    @pytest.mark.parametrize("version", [
        {"tables": {"t": {"uri": "{{lookup.site_files.uri}}"}}},
        {"description": "{{lookup.site_files.uri}}"},
    ])
    def test_refused_as_a_value(self, tmp_path: Path, version: Dict[str, Any]) -> None:
        with pytest.raises(ValueError, match=r"keyed lookup 'site_files'.*\{lookup: site_files\}"):
            _mapper(tmp_path, version=version)

    def test_keyed_lookup_refused_as_from(self, tmp_path: Path) -> None:
        slug = {"from": "site_files", "name": "{{row.site_id}}", "version": "1.0"}
        with pytest.raises(ValueError, match=r"'from: site_files'.*keyed lookup"):
            _mapper(tmp_path, slugs=[slug])

    @pytest.mark.parametrize("lookup, message", [
        ("nope", "'nope' is not a defined lookup"),
        ("no_rows", "lookup 'no_rows' has no 'key'"),
        (None, "'lookup' must name a keyed lookup"),
        ("", "'lookup' must name a keyed lookup"),
    ])
    def test_table_needs_a_keyed_lookup(self, tmp_path: Path, lookup: Optional[str],
                                        message: str) -> None:
        version = {"tables": {"readings": str(tmp_path / "all_readings.parquet"),
                              "day_copy": {"lookup": lookup}}}
        with pytest.raises(ValueError, match=rf"route 'pair/.*table 'day_copy'.*{message}"):
            _mapper(tmp_path, version=version)

    def test_lookup_without_key_keeps_existing_rules(self, tmp_path: Path) -> None:
        version = {"tables": {"t": {"uri": "{{lookup.no_rows.uri}}"}}}
        with pytest.raises(ValueError, match="needs exactly one row"):
            _mapper(tmp_path, version=version)


class TestUriChecks:
    """Every row's ``uri`` is checked each time the rows are fetched."""

    @pytest.mark.parametrize("uri, message", [
        ("s3://elsewhere/a.parquet", "doesn't start with an allowed prefix"),
        ("RUNS/it's.parquet", "unsafe characters"),
        ("RUNS/../a.parquet", "contains '..'"),
        ("RUNS/%2e%2e/a.parquet", "contains '..'"),
        ("RUNS/{{site_id}}.parquet", "'{' or '}'"),
        (None, "must be text, got None"),
    ])
    def test_bad_value_stops_startup(self, tmp_path: Path, uri: Optional[str],
                                     message: str) -> None:
        value = None if uri is None else uri.replace("RUNS", str(tmp_path / "runs"))
        rows = _file_rows(tmp_path) + [("c33", "d1", value)]
        with pytest.raises(ValueError, match=rf"site_files.*site_id='c33'.*{message}"):
            _mapper(tmp_path, index=rows, site_files={"required": True})

    def test_bad_value_when_not_required_starts_unavailable(self, tmp_path: Path) -> None:
        rows = _file_rows(tmp_path) + [("c33", "d1", "s3://elsewhere/a.parquet")]
        mapper = _mapper(tmp_path, index=rows)
        assert mapper.lookups.rows("site_files") is None
        assert _request(mapper, "sites/a17/days/d1/readings/").status_code == 503

    def test_missing_column_stops_startup(self, tmp_path: Path) -> None:
        lookup = {"sql": "SELECT site AS site_id, day FROM [[site_index]]", "required": True}
        with pytest.raises(ValueError, match=r"site_files', row 0 \(site_id=.*has no column 'uri'"):
            _mapper(tmp_path, site_files=lookup)

    @pytest.mark.parametrize("allow", [None, []])
    def test_needs_allow(self, tmp_path: Path, allow: Any) -> None:
        with pytest.raises(ValueError, match="site_files.*needs an 'allow'"):
            _mapper(tmp_path, site_files={"allow": allow})

    def test_other_columns_not_checked(self, tmp_path: Path) -> None:
        lookup = {"sql": "SELECT site AS site_id, day, uri, 's3://elsewhere/x' AS other "
                         "FROM [[site_index]]"}
        _mapper(tmp_path, site_files=lookup)

    def test_refresh_with_bad_value_keeps_rows(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path)
        _index(tmp_path, "site_index", _file_rows(tmp_path) + [("c33", "d1", "s3://x/y")])
        report = mapper.refresh_lookups()
        assert "site_files" not in report["refreshed"] and "site_meta" in report["refreshed"]
        assert "allowed prefix" in report["failed"]["site_files"]
        assert ("c33", "d1") not in mapper.lookups.results["site_files"].index
        assert _get(mapper, "sites/a17/days/d1/readings/")[0]["site"] == "a17"


class TestStartupChecks:
    """Routes and lookups that can't use a keyed table stop startup."""

    @pytest.mark.parametrize("route", [
        {"route": "all/", "sql": "SELECT * FROM [[site_readings]]"},
        {"route": "sites/{{site}}/days/{{day}}/", "sql": "SELECT * FROM [[site_readings]]"},
        {"route": "only/{{day}}/",
         "sql": [{"when": "day", "then": "SELECT * FROM [[readings]]"},
                 {"else": "SELECT * FROM [[site_readings]]"}]},
        {"route": "named/{{day}}/", "sql": "[[keyed_query]]"},
        {"route": "when_only/{{day}}/",
         "sql": [{"when": "site_id", "then": "SELECT * FROM [[site_readings]]"},
                 {"else": "SELECT * FROM [[readings]]"}]},
    ])
    def test_key_value_with_no_source(self, tmp_path: Path, route: Dict[str, Any]) -> None:
        version = {"routes": ROUTES + [route],
                   "queries": {"keyed_query": "SELECT * FROM [[site_readings]]"}}
        with pytest.raises(ValueError, match=rf"route '{re.escape(route['route'])}'.*"
                                             r"keyed table 'site_readings'.*'site_id'"):
            _mapper(tmp_path, version=version)

    @pytest.mark.parametrize("route", [
        {"route": "q/", "sql": "SELECT * FROM [[site_readings]]",
         "query_params": [{"site_id": {"required": True}}, {"day": {"required": False}}]},
        {"route": "w/{{day}}/",
         "sql": [{"when": "site_id", "then": "SELECT * FROM [[site_readings]]"},
                 {"else": "SELECT * FROM [[readings]]"}],
         "query_params": [{"site_id": {"required": False}}]},
    ])
    def test_key_value_from_query(self, tmp_path: Path, route: Dict[str, Any]) -> None:
        _mapper(tmp_path, version={"routes": ROUTES + [route]})

    def test_shared_query_param_counts(self, tmp_path: Path) -> None:
        route = {"route": "all/", "sql": "SELECT * FROM [[site_readings]]"}
        version = {"routes": ROUTES + [route],
                   "query_params": [{"site_id": {"required": False}},
                                    {"day": {"required": False}}]}
        _mapper(tmp_path, version=version)

    def test_default_on_key_param(self, tmp_path: Path) -> None:
        route = {"route": "sites/{{site_id}}/", "sql": "SELECT * FROM [[site_readings]]",
                 "query_params": [{"day": {"default": "d1"}}]}
        with pytest.raises(ValueError, match=r"route 'sites/\{\{site_id\}\}/'.*'day'.*default"):
            _mapper(tmp_path, version={"routes": ROUTES + [route]})

    @pytest.mark.parametrize("reference", ["*.site_readings", "*!.site_readings",
                                           "group.site_readings", "group!.site_readings"])
    def test_union(self, tmp_path: Path, reference: str) -> None:
        route = {"route": "u/{{site_id}}/{{day}}/", "sql": f"SELECT * FROM [[{reference}]] u"}
        with pytest.raises(ValueError, match=r"keyed table 'survey_s.site_readings'.*union"):
            _mapper(tmp_path, version={"routes": ROUTES + [route]},
                    groups={"group": ["survey_s"]})

    def test_lookup_sql(self, tmp_path: Path) -> None:
        lookup = {"sql": "SELECT * FROM [[site_info]]", "required": True}
        with pytest.raises(ValueError, match=r"lookup 'reads_keyed' failed.*"
                                             r"keyed table 'site_info'.*a request"):
            _mapper(tmp_path, lookups={"reads_keyed": lookup})


class TestRequests:
    """Requests that read keyed tables."""

    @pytest.fixture
    def client(self, tmp_path: Path) -> Iterator[TestClient]:
        _setup(tmp_path)
        with TestClient(fast_api.create_app(str(tmp_path / "config.yaml"))) as test_client:
            yield test_client

    def test_path_route(self, client: TestClient) -> None:
        body = client.get("/survey/1.0/sites/a17/days/d2/readings/").json()
        assert [(r["id"], r["site"], r["day"]) for r in body] == [(1, "a17", "d2"),
                                                                 (2, "a17", "d2")]

    def test_query_route(self, client: TestClient) -> None:
        body = client.get("/survey/1.0/readings/?site_id=b02&day=d1").json()
        assert {(r["site"], r["day"]) for r in body} == {("b02", "d1")}

    def test_else_branch_needs_no_key(self, client: TestClient) -> None:
        assert [r["site"] for r in client.get("/survey/1.0/readings/").json()] == ["all"]

    def test_path_and_query_value_with_the_same_name(self, client: TestClient) -> None:
        body = client.get("/survey/1.0/echo/b02/d1/?site_id=a17").json()
        assert {(r["asked"], r["site"]) for r in body} == {("a17", "a17")}

    def test_two_lookups(self, client: TestClient) -> None:
        body = client.get("/survey/1.0/info/b02/d1/").json()
        assert [(r["id"], r["label"]) for r in body] == [(1, "site b02"), (2, "site b02")]

    def test_two_tables_of_one_lookup(self, client: TestClient) -> None:
        assert client.get("/survey/1.0/pair/a17/d1/").json() == [{"n": 2}]

    def test_qualified_reference(self, client: TestClient) -> None:
        body = client.get("/survey/1.0/qualified/a17/d2/").json()
        assert {r["day"] for r in body} == {"d2"}

    @pytest.mark.parametrize("path, status, error", [
        ("sites/zz9/days/d1/readings/", 404, "Not found"),
        ("sites/A17/days/d1/readings/", 404, "Not found"),
        ("info/c33/d1/", 404, "Not found"),
        ("readings/?site_id=a17", 400, "Required parameter 'day' is missing"),
    ])
    def test_errors(self, client: TestClient, path: str, status: int, error: str) -> None:
        response = client.get(f"/survey/1.0/{path}")
        assert response.status_code == status and response.json() == {"error": error}

    @pytest.mark.parametrize("value", ["a17' OR '1'='1", "{{x}}", "a17; DROP TABLE t"])
    def test_request_values_never_reach_the_sql(self, client: TestClient, value: str) -> None:
        response = client.get("/survey/1.0/readings/", params={"site_id": value, "day": "d1"})
        assert response.status_code == 404 and response.json() == {"error": "Not found"}

    def test_no_rows_is_not_found(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path, index=[])
        response = _request(mapper, "sites/a17/days/d1/readings/")
        assert response.status_code == 404 and json.loads(response.content) == {
            "error": "Not found"}

    def test_no_run_yet_then_refresh(self, tmp_path: Path, caplog: Any) -> None:
        _setup(tmp_path)
        (tmp_path / "site_index.parquet").unlink()
        mapper = RouteMapper(str(tmp_path / "config.yaml"))
        with caplog.at_level("WARNING"):
            response = _request(mapper, "sites/a17/days/d1/readings/")
        assert response.status_code == 503
        assert json.loads(response.content) == {"error": "Database unavailable"}
        assert "site_files" in caplog.text
        _index(tmp_path, "site_index", _file_rows(tmp_path))
        assert "site_files" in mapper.refresh_lookups()["refreshed"]
        assert _get(mapper, "sites/a17/days/d1/readings/")[0]["site"] == "a17"

    def test_refresh_removes_a_key(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path)
        _index(tmp_path, "site_index", _file_rows(tmp_path)[1:])
        mapper.refresh_lookups()
        assert _request(mapper, "sites/a17/days/d1/readings/").status_code == 404

    def test_flask(self, tmp_path: Path) -> None:
        _setup(tmp_path)
        client = flask_api.create_app(str(tmp_path / "config.yaml")).test_client()
        body = client.get("/survey/1.0/sites/b02/days/d1/readings/").get_json()
        assert {r["site"] for r in body} == {"b02"}
        assert client.get("/survey/1.0/sites/zz9/days/d1/readings/").status_code == 404


class TestKeyFromTheDatabase:
    """A key param can be ``self.schema``, ``self.name`` or ``self.version``.

    One lookup then serves every database/version: each one reads the row of
    its own schema (or name, or version) and the request's other key values.
    """

    @pytest.mark.parametrize("param, models", [
        ("self.schema", ("survey_s", "other_s")),
        ("self.version", ("1.0", "2.0")),
    ])
    def test_each_version_reads_its_own_row(self, tmp_path: Path, param: str,
                                            models: Tuple[str, str]) -> None:
        mapper = _model_mapper(tmp_path, param, models)
        assert {r["day"] for r in _get(mapper, "models/a17/")} == {"d1"}
        assert {r["day"] for r in _model_get(mapper, "2.0", "models/a17/")} == {"d2"}

    def test_request_value_does_not_replace_it(self, tmp_path: Path) -> None:
        mapper = _model_mapper(tmp_path, "self.schema", ("survey_s", "other_s"))
        body = _get_with_query(mapper, "models/a17/", {"self.schema": "other_s"})
        assert {r["day"] for r in body} == {"d1"}

    def test_no_row_for_this_version(self, tmp_path: Path) -> None:
        mapper = _model_mapper(tmp_path, "self.schema", ("survey_s", "other_s"))
        response = asyncio.run(mapper.map_database_route("survey", "2.0/models/b02/", {}, {}))
        assert response.status_code == 404 and json.loads(response.content) == {
            "error": "Not found"}

    def test_other_key_values_still_need_a_source(self, tmp_path: Path) -> None:
        route = {"route": "all_models/", "sql": "SELECT * FROM [[model_readings]]"}
        with pytest.raises(ValueError, match=r"route 'all_models/'.*keyed table "
                                             r"'model_readings'.*'site_id'"):
            _model_mapper(tmp_path, "self.schema", ("survey_s", "other_s"), route=route)

    def test_schema_param_needs_a_schema(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"route 'models/\{\{site_id\}\}/'.*keyed table "
                                             r"'model_readings'.*'self.schema'.*no 'schema'"):
            _model_mapper(tmp_path, "self.schema", ("survey_s", "other_s"), schema=None)

    def test_query_param_does_not_supply_a_schema(self, tmp_path: Path) -> None:
        route = {"route": "models/{{site_id}}/", "sql": "SELECT * FROM [[model_readings]]",
                 "query_params": [{"self.schema": {"required": False}}]}
        with pytest.raises(ValueError, match=r"'self.schema'.*no 'schema'"):
            _model_mapper(tmp_path, "self.schema", ("survey_s", "other_s"), schema=None,
                          route=route)

    @pytest.mark.parametrize("query_params", [None, [{"self.version": {"required": False}}]])
    def test_version_param_needs_a_version(self, tmp_path: Path,
                                           query_params: Optional[List[Any]]) -> None:
        lookup = {"sql": "SELECT site AS site_id, uri FROM [[meta_index]]",
                  "key": [{"column": "site_id", "param": "self.version"}],
                  "allow": [str(tmp_path / "runs") + "/"]}
        _setup(tmp_path, lookups={"by_version": lookup},
               shared={"by_version_table": {"lookup": "by_version"}})
        _write(tmp_path / "databases" / "flat.yaml", {"routes": [
            {"route": "rows/", "sql": "SELECT * FROM [[by_version_table]]",
             "query_params": query_params or []}]})
        _write(tmp_path / "config.yaml", {"name": "test", "databases": ["survey", "flat"]})
        with pytest.raises(ValueError, match=r"Database 'flat', route 'rows/'.*keyed table "
                                             r"'by_version_table'.*'self.version'.*"
                                             r"not versioned"):
            RouteMapper(str(tmp_path / "config.yaml"))


class TestSqlBuilder:
    """The URI of a keyed table is filled when the SQL that runs is written."""

    ROUTE: Dict[str, Any] = {"sql": "SELECT * FROM [[t]]"}
    TABLES: Dict[str, Any] = {"tables": {"t": KEYED_TABLE}}

    def test_uri_is_a_literal_and_no_value_is_bound(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path)
        sql, values, tables = build_sql_query_with_tables(
            self.ROUTE, self.TABLES, path_params={"site_id": "a17", "day": "d1"},
            context=_context(mapper),
        )
        uri = str(tmp_path / "runs" / "a17_d1.parquet")
        assert sql == f"SELECT * FROM '{uri}' AS t" and values == []
        assert tables[0].uri == uri

    def test_query_value_wins(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path)
        _, _, tables = build_sql_query_with_tables(
            self.ROUTE, self.TABLES, path_params={"site_id": "b02", "day": "d1"},
            query_params={"site_id": "a17"}, context=_context(mapper),
        )
        assert tables[0].uri.endswith("a17_d1.parquet")

    def test_default_does_not_supply_a_key_value(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path)
        route = {**self.ROUTE, "query_params": [{"day": {"default": "d1"}}]}
        with pytest.raises(KeyedTableError) as error:
            build_sql_query_with_tables(route, self.TABLES, path_params={"site_id": "a17"},
                                        context=_context(mapper))
        assert error.value.status_code == 400

    def test_snapshot(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path)
        context = _context(mapper)
        moved = [("a17", "d1", str(tmp_path / "runs" / "b02_d1.parquet"))]
        _index(tmp_path, "site_index", moved)
        assert "site_files" in mapper.refresh_lookups()["refreshed"]
        _, _, tables = build_sql_query_with_tables(
            self.ROUTE, self.TABLES, path_params={"site_id": "a17", "day": "d1"},
            context=context,
        )
        assert tables[0].uri.endswith("a17_d1.parquet")

    def test_startup_checks_see_the_lookup(self) -> None:
        tables = collect_table_references(self.ROUTE["sql"], self.TABLES)
        assert tables[0].lookup == "site_files"

    def test_no_request_refused(self) -> None:
        with pytest.raises(ValueError, match="keyed table 't'.*a request"):
            build_sql_query_with_tables(self.ROUTE, self.TABLES)

    def test_quote_in_a_static_uri_is_escaped(self, tmp_path: Path) -> None:
        path = tmp_path / "it's.parquet"
        duckdb.sql(f"COPY (SELECT 1 AS id) TO '{str(path).replace(chr(39), chr(39) * 2)}' "
                   "(FORMAT parquet)")
        sql, _, _ = build_sql_query_with_tables(self.ROUTE, {"tables": {"t": str(path)}})
        assert duckdb.sql(sql).fetchall() == [(1,)]


class TestDescribe:
    """api-dock describe writes a keyed table as a placeholder for its lookup row."""

    def test_keyed_route(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        root = tmp_path / "api_dock_config"
        _setup(root, data=tmp_path)
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(cli, ["describe"])
        assert result.exit_code == 0, result.output
        assert ("SELECT site_readings.* FROM '<site_files row for site_id, day>' AS "
                "site_readings ORDER BY id") in result.output
        assert "not expanded" not in result.output
        assert "day_copy: {'lookup': 'site_files'}" in result.output


#
# INTERNAL
#
def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def _parquet(path: Path, sql: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    duckdb.sql(f"COPY ({sql}) TO '{path}' (FORMAT parquet)")


def _file_rows(data: Path) -> List[Tuple[str, str, Optional[str]]]:
    return [(site, day, str(data / "runs" / f"{site}_{day}.parquet")) for site, day in FILES]


def _index(data: Path, name: str, rows: List[Tuple[str, str, Optional[str]]]) -> None:
    if not rows:
        _parquet(data / f"{name}.parquet", "SELECT NULL::VARCHAR AS site, NULL::VARCHAR AS day, "
                                           "NULL::VARCHAR AS uri WHERE false")
        return
    values = ", ".join(
        f"('{site}', '{day}', {_literal(uri)})" for site, day, uri in rows
    )
    _parquet(data / f"{name}.parquet",
             f"SELECT * FROM (VALUES {values}) t(site, day, uri)")


def _literal(value: Optional[str]) -> str:
    return "NULL" if value is None else "'" + value.replace("'", "''") + "'"


def _data_files(data: Path) -> None:
    for site, day in FILES:
        _parquet(data / "runs" / f"{site}_{day}.parquet",
                 f"SELECT * FROM (VALUES (1, '{site}', '{day}'), (2, '{site}', '{day}')) "
                 "t(id, site, day)")
    for site in SITES:
        _parquet(data / "runs" / f"{site}_meta.parquet",
                 f"SELECT * FROM (VALUES (1, 'site {site}')) t(id, label)")
    _parquet(data / "all_readings.parquet", "SELECT 1 AS id, 'all' AS site, 'all' AS day")


def _setup(root: Path, data: Optional[Path] = None, index: Optional[List[Any]] = None,
           site_files: Optional[Dict[str, Any]] = None, version: Optional[Dict[str, Any]] = None,
           shared: Optional[Dict[str, Any]] = None, slugs: Optional[List[Any]] = None,
           groups: Optional[Dict[str, List[str]]] = None,
           lookups: Optional[Dict[str, Any]] = None) -> None:
    data = root if data is None else data
    _data_files(data)
    _index(data, "site_index", _file_rows(data) if index is None else index)
    _index(data, "meta_index",
           [(site, "", str(data / "runs" / f"{site}_meta.parquet")) for site in SITES])
    runs = str(data / "runs") + "/"
    files_lookup: Dict[str, Any] = {
        "sql": "SELECT site AS site_id, day, uri FROM [[site_index]] ORDER BY site, day",
        "key": SITE_AND_DAY_KEY, "allow": [runs],
    }
    for name, value in (site_files or {}).items():
        if value is None:
            files_lookup.pop(name, None)
        else:
            files_lookup[name] = value
    _write(root / "databases" / "config.yaml", {
        "lookups": {
            "site_files": files_lookup,
            "site_meta": {"sql": "SELECT site AS site_id, uri FROM [[meta_index]] ORDER BY site",
                          "key": SITE_KEY, "allow": [runs]},
            "no_rows": {"sql": "SELECT 'x' AS name, 'x' AS uri WHERE false",
                        "allow": [runs]},
            **(lookups or {}),
        },
        "database": {
            "site_index": str(data / "site_index.parquet"),
            "meta_index": str(data / "meta_index.parquet"),
            "site_info": {"lookup": "site_meta"},
            "schema": {"survey_s": {"site_readings": KEYED_TABLE}},
            **(shared or {}),
        },
        "slugs": slugs or [],
        "schema_groups": groups or {},
    })
    _write(root / "databases" / "survey" / "1.0.yaml", {
        "schema": "survey_s",
        "tables": {"readings": str(data / "all_readings.parquet"), "day_copy": KEYED_TABLE},
        "routes": ROUTES,
        **(version or {}),
    })
    _write(root / "config.yaml", {"name": "test", "databases": ["survey"]})


def _mapper(root: Path, **kwargs: Any) -> RouteMapper:
    _setup(root, **kwargs)
    return RouteMapper(str(root / "config.yaml"))


def _request(mapper: RouteMapper, path: str, query: Optional[Dict[str, str]] = None) -> Any:
    return asyncio.run(mapper.map_database_route("survey", f"1.0/{path}", query or {}, {}))


def _get(mapper: RouteMapper, path: str) -> Any:
    return json.loads(_request(mapper, path).content)


def _context(mapper: RouteMapper) -> SqlContext:
    return SqlContext(lookup_specs=mapper.lookups.specs, lookup_results=mapper.lookups.results)


def _model_mapper(root: Path, param: str, models: Tuple[str, str],
                  route: Optional[Dict[str, Any]] = None,
                  schema: Optional[str] = "other_s") -> RouteMapper:
    """A mapper with one lookup keyed by a database value and a site.

    survey/1.0 (schema survey_s) and survey/2.0 (schema ``schema``) both read
    the global keyed table model_readings. The first model has a17 (day d1)
    and b02; the second model has a17 (day d2) only.
    """
    data = root
    first, second = models
    rows = [(first, "a17", "a17_d1"), (second, "a17", "a17_d2"), (first, "b02", "b02_d1")]
    values = ", ".join(f"('{model}', '{site}', '{data / 'runs' / name}.parquet')"
                       for model, site, name in rows)
    model_route = {"route": "models/{{site_id}}/",
                   "sql": "SELECT [[model_readings]].* FROM [[model_readings]] ORDER BY id"}
    lookup = {"sql": "SELECT model, site AS site_id, uri FROM [[model_index]]",
              "key": [{"column": "model", "param": param},
                      {"column": "site_id", "param": "site_id"}],
              "allow": [str(data / "runs") + "/"]}
    _setup(root, lookups={"model_files": lookup},
           version={"routes": ROUTES + [model_route]},
           shared={"model_index": str(data / "model_index.parquet"),
                   "model_readings": {"lookup": "model_files"},
                   "schema": {"survey_s": {"site_readings": KEYED_TABLE},
                              "other_s": {"readings": str(data / "all_readings.parquet")}}})
    _parquet(data / "model_index.parquet",
             f"SELECT * FROM (VALUES {values}) t(model, site, uri)")
    second_version: Dict[str, Any] = {"routes": [route or model_route]}
    if schema is not None:
        second_version["schema"] = schema
    _write(root / "databases" / "survey" / "2.0.yaml", second_version)
    return RouteMapper(str(root / "config.yaml"))


def _model_get(mapper: RouteMapper, version: str, path: str) -> Any:
    response = asyncio.run(mapper.map_database_route("survey", f"{version}/{path}", {}, {}))
    return json.loads(response.content)


def _get_with_query(mapper: RouteMapper, path: str, query: Dict[str, str]) -> Any:
    return json.loads(_request(mapper, path, query).content)
