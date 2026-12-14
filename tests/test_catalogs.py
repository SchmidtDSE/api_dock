"""

Tests for catalogs: config, value checks, refresh and startup

A catalog is a local copy of an SQL query result whose rows name files. These
tests cover how catalogs are defined (``columns``, ``key``), the
value check for stored text, ``settings.catalogs``, and the store: refresh
(write a new file, check it, publish it), refused rows, the refresh schedule and status, and
how the route mapper opens and loads catalogs at startup.

License: BSD 3-Clause

"""
#
# IMPORTS
#
import asyncio
import dataclasses
import logging
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import MagicMock

import duckdb
import pytest
import yaml
from click.testing import CliRunner

from api_dock import catalog_files, catalogs
from api_dock.catalogs import (
    CatalogStore,
    FileFromError,
    check_rows,
    check_unique_names,
    is_match_value,
    load_catalog_specs,
    parse_catalog_settings,
    parse_catalogs,
    NEVER_LOADED_RETRY_SECONDS,
)
from api_dock.database_backends import DuckDBBackend
from api_dock.cli import cli
from api_dock.lookups import LookupContext, LookupFailure, parse_lookups
from api_dock.route_mapper import RouteMapper
from api_dock.types import FileFromSpec, TableReference


#
# CONSTANTS
#
ALLOW: str = "s3://bucket/files/"
CATALOG: Dict[str, Any] = {
    "sql": "SELECT site_id, tags, 's3://bucket/files/a.parquet' AS uri FROM sites",
    "columns": ["site_id", "tags"],
    "key": ["site_id"],
    "allow": [ALLOW],
}
URI_A: str = "s3://bucket/files/a.parquet"
URI_B: str = "s3://bucket/files/b.parquet"
URI_C: str = "s3://bucket/files/c.parquet"
# Two good rows: (site_id, tags, uri).
GOOD_SQL: str = (
    "SELECT * FROM (VALUES ('a17', 'p0', 's3://bucket/files/a.parquet'), "
    "('b2', 'p1', 's3://bucket/files/b.parquet')) t(site_id, tags, uri)"
)
STATUS_KEYS: List[str] = [
    "name", "source", "columns", "key", "rows", "fetched_at", "attempted_at",
    "next_refresh", "error",
]




def _one_row(site_id: str, tags: str = "'p'", uri: str = URI_A) -> str:
    """SQL for one catalog row (defined here: the parametrize lists below use it)."""
    return f"SELECT '{site_id}' AS site_id, {tags} AS tags, '{uri}' AS uri"


#
# PUBLIC
#
class TestShape:
    """Catalog definitions."""

    def test_sql_source(self) -> None:
        spec = parse_catalogs({"k": {**CATALOG, "refresh": "1d", "required": True}}, "f.yaml")["k"]
        assert spec.name == "k"
        assert spec.columns == ["site_id", "tags"]
        assert spec.key == ["site_id"]
        assert spec.query.sql == CATALOG["sql"]
        assert spec.query.refresh == 86400.0
        assert spec.query.required is True
        assert spec.query.allow == [ALLOW]
        assert spec.query.source == "f.yaml"

    @pytest.mark.parametrize("source", [
        {"url": "https://example.org/rows.json"},
        {"remote": "core", "path": "rows"},
    ])
    def test_http_sources_refused(self, source: Dict[str, Any]) -> None:
        entry = {k: v for k, v in CATALOG.items() if k != "sql"}
        with pytest.raises(ValueError, match="catalog 'k': catalogs read only 'sql' sources"):
            parse_catalogs({"k": {**entry, **source}}, "f.yaml")

    @pytest.mark.parametrize("change", [
        {"columns": None},
        {"columns": []},
        {"columns": "site_id"},
        {"columns": ["a", "a"]},
        {"columns": ["uri"]},
        {"columns": ["a-b"]},
        {"key": []},
        {"key": ["other"]},
        {"key": ["site_id", "site_id"]},
    ])
    def test_invalid(self, change: Dict[str, Any]) -> None:
        entry = {**CATALOG, **change}
        entry = {k: v for k, v in entry.items() if v is not None}
        with pytest.raises(ValueError, match="catalog 'k'"):
            parse_catalogs({"k": entry}, "f.yaml")

    def test_key_optional(self) -> None:
        entry = {k: v for k, v in CATALOG.items() if k != "key"}
        assert parse_catalogs({"k": entry}, "f.yaml")["k"].key is None

    def test_lists_refused(self) -> None:
        with pytest.raises(ValueError, match=r"catalog 'k': unknown key\(s\) lists"):
            parse_catalogs({"k": {**CATALOG, "lists": ["tags"]}}, "f.yaml")

    @pytest.mark.parametrize("allow", [None, []])
    def test_needs_allow(self, allow: Any) -> None:
        entry = {k: v for k, v in CATALOG.items() if k != "allow"}
        if allow is not None:
            entry["allow"] = allow
        with pytest.raises(ValueError, match="catalog 'k'.*allow"):
            parse_catalogs({"k": entry}, "f.yaml")

    def test_sql_variables_refused(self) -> None:
        entry = {**CATALOG, "sql": "SELECT * FROM t WHERE id = {{id}}"}
        with pytest.raises(ValueError, match="catalog 'k': SQL can't use"):
            parse_catalogs({"k": entry}, "f.yaml")

    def test_unknown_key_refused(self) -> None:
        with pytest.raises(ValueError, match="catalog 'k': unknown key"):
            parse_catalogs({"k": {**CATALOG, "rows": "data"}}, "f.yaml")

    @pytest.mark.parametrize("raw", [["k"], {"bad-name": CATALOG}, {"k": "SELECT 1"}])
    def test_bad_mapping(self, raw: Any) -> None:
        with pytest.raises(ValueError):
            parse_catalogs(raw, "f.yaml")


class TestValueCheck:
    """The check every stored text value passes."""

    @pytest.mark.parametrize("value", ["a17", "a/b", "sha256:v1:ab", "é"])
    def test_accepted(self, value: str) -> None:
        assert is_match_value(value)

    @pytest.mark.parametrize("value", [
        "", "a 17", " a17", "a17\n", "a\tb", "a b", "a​b", "a\x85b", 5, None,
    ])
    def test_refused(self, value: Any) -> None:
        assert not is_match_value(value)


class TestNames:
    """Catalog names, where catalogs are read from, and ``settings.catalogs``."""

    def test_same_name_as_lookup(self) -> None:
        lookups = parse_lookups({"k": {"sql": "SELECT 1"}}, "remotes.yaml")
        catalogs = parse_catalogs({"k": CATALOG}, "databases.yaml")
        with pytest.raises(ValueError, match=r"'k' is defined as both a lookup \(remotes.yaml\) "
                                             r"and a catalog \(databases.yaml\)"):
            check_unique_names(lookups, catalogs)

    def test_names_that_differ_only_in_case(self) -> None:
        # Catalog files are named after the catalog, and a case-insensitive disk
        # (the macOS default) would see k.1.parquet and K.1.parquet as one file.
        with pytest.raises(ValueError, match=r"f.yaml: catalog 'foo': names must differ in "
                                             r"more than case \(see 'Foo'\)"):
            parse_catalogs({"Foo": CATALOG, "foo": CATALOG}, "f.yaml")

    def test_different_names(self) -> None:
        lookups = parse_lookups({"l": {"sql": "SELECT 1"}}, "a.yaml")
        check_unique_names(lookups, parse_catalogs({"k": CATALOG}, "b.yaml"))

    def test_catalogs_in_databases_config(self, tmp_path: Path) -> None:
        _write(tmp_path / "databases" / "config.yaml", {"catalogs": {"k": CATALOG}})
        specs = load_catalog_specs(str(tmp_path))
        assert list(specs) == ["k"]
        assert specs["k"].query.source.endswith("config.yaml")

    def test_catalogs_only_in_databases_config(
            self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        _write(tmp_path / "remotes" / "config.yaml", {"catalogs": {"k": CATALOG}})
        with caplog.at_level(logging.WARNING):
            assert load_catalog_specs(str(tmp_path)) == {}
        assert "not read; catalogs go in databases/config.yaml" in caplog.text

    def test_settings_directory(self, tmp_path: Path) -> None:
        assert parse_catalog_settings(None) is None
        assert parse_catalog_settings({}) is None
        assert parse_catalog_settings({"directory": str(tmp_path)}) == str(tmp_path)

    @pytest.mark.parametrize("raw", [
        "x", ["directory"], {"directory": ""}, {"directory": 5}, {"other": "x"},
    ])
    def test_settings_invalid(self, raw: Any) -> None:
        with pytest.raises(ValueError, match="settings.catalogs"):
            parse_catalog_settings(raw)


class TestRefresh:
    """A refresh writes, checks and publishes a catalog's rows."""

    def test_rows_kept(self, tmp_path: Path) -> None:
        store = _store(tmp_path, sql=(
            "SELECT 'x' AS other, site_id, tags, uri FROM (" + GOOD_SQL + ")"
        ))
        report = store.run()
        assert report == {"refreshed": ["k"], "failed": {}, "skipped": False}
        assert _stored(store, "k") == [
            {"site_id": "a17", "tags": "p0", "uri": URI_A},
            {"site_id": "b2", "tags": "p1", "uri": URI_B},
        ]
        result = store.results["k"]
        assert result.row_count == 2 and result.error is None
        assert result.fetched_at == result.attempted_at is not None

    def test_parquet_extension_in_any_case(self, tmp_path: Path) -> None:
        store = _store(tmp_path, sql=_one_row("a17", uri="s3://bucket/files/A.PARQUET"))
        assert store.run()["refreshed"] == ["k"]

    def test_reads_a_config_table(self, tmp_path: Path) -> None:
        source = tmp_path / "sites.parquet"
        duckdb.sql(f"COPY ({GOOD_SQL}) TO '{source}' (FORMAT parquet)")
        _write(tmp_path / "config" / "databases" / "config.yaml",
               {"database": {"sites": str(source)}})
        store = _store(tmp_path, sql="SELECT site_id, tags, uri FROM [[sites]]")
        assert store.run()["refreshed"] == ["k"]
        assert store.results["k"].row_count == 2

    def test_values_with_colon_and_slash(self, tmp_path: Path) -> None:
        store = _store(tmp_path, sql=_one_row("sha256:v1:ab/c"))
        store.run()
        assert _stored(store, "k")[0]["site_id"] == "sha256:v1:ab/c"

    def test_empty_result_commits(self, tmp_path: Path) -> None:
        store = _store(tmp_path, sql=GOOD_SQL + " WHERE false")
        assert store.run()["refreshed"] == ["k"]
        assert store.results["k"].row_count == 0
        assert _stored(store, "k") == []

    def test_query_with_order_limit_and_semicolon(self, tmp_path: Path) -> None:
        store = _store(tmp_path, sql=GOOD_SQL + " ORDER BY site_id LIMIT 1;  ")
        assert store.run()["refreshed"] == ["k"]
        assert store.results["k"].row_count == 1

    def test_query_with_trailing_comment(self, tmp_path: Path) -> None:
        store = _store(tmp_path, sql=GOOD_SQL + " -- latest only")
        assert store.run()["refreshed"] == ["k"]

    def test_query_with_semicolon_and_comment(self, tmp_path: Path) -> None:
        store = _store(tmp_path, sql=GOOD_SQL + "; -- latest only")
        assert store.run()["refreshed"] == ["k"]

    def test_one_file_per_catalog(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.run()
        store.run()
        assert _file_names(store) == ["k.2.parquet"]

    def test_rows_sorted_by_columns(self, tmp_path: Path) -> None:
        store = _store(tmp_path, key=None, sql=(
            _one_row("b", tags="'p0'") + " UNION ALL " + _one_row("a", tags="'p1'")
            + " UNION ALL " + _one_row("a", tags="'p0'", uri=URI_B)
        ))
        store.run()
        path = store.files.take("k")
        rows = duckdb.sql(f"SELECT site_id, tags FROM read_parquet('{path}')").fetchall()
        store.files.release(path)
        assert rows == [("a", "p0"), ("a", "p1"), ("b", "p0")]

    def test_bound_values(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _store(tmp_path, sql="unused")

        def query(*args: Any) -> Any:
            sql = "SELECT ? AS site_id, 'p' AS tags, ? AS uri"
            return sql, ["a17", URI_A], []

        monkeypatch.setattr(catalogs, "lookup_query", query)
        assert store.run()["refreshed"] == ["k"]
        assert _stored(store, "k") == [{"site_id": "a17", "tags": "p", "uri": URI_A}]

    def test_no_key_allows_repeated_rows(self, tmp_path: Path) -> None:
        store = _store(tmp_path, sql=_one_row("a17") + " UNION ALL " + _one_row("a17"),
                       key=None)
        assert store.run()["refreshed"] == ["k"]
        assert store.results["k"].row_count == 2

    def test_unknown_name(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="Unknown catalog"):
            _store(tmp_path).run(["nope"])


class TestRefused:
    """A refused refresh keeps the current file and deletes its new file."""

    @pytest.mark.parametrize("sql, message", [
        (_one_row("a 17"), r"catalog 'k': column 'site_id': 'a 17' must be visible text "
                           r"with no spaces"),
        (_one_row("a17", tags="'a b'"), r"catalog 'k': column 'tags': 'a b' must be visible"),
        ("SELECT NULL::VARCHAR AS site_id, 'p' AS tags, '" + URI_A + "' AS uri",
         r"catalog 'k': column 'site_id' must be text, got None$"),
        ("SELECT NULL AS site_id, 'p' AS tags, '" + URI_A + "' AS uri",
         r"catalog 'k': column 'site_id' must be text, got INTEGER \(CAST site_id to text "
         r"in the catalog's SQL\)"),
        ("SELECT DATE '2024-01-01' AS site_id, 'p' AS tags, '" + URI_A + "' AS uri",
         r"must be text, got DATE \(CAST"),
        ("SELECT uuid() AS site_id, 'p' AS tags, '" + URI_A + "' AS uri",
         r"must be text, got UUID \(CAST"),
        ("SELECT 'a'::ENUM('a', 'b') AS site_id, 'p' AS tags, '" + URI_A + "' AS uri",
         r"must be text, got ENUM"),
        ("SELECT 'a' AS site_id, ['p'] AS tags, '" + URI_A + "' AS uri",
         r"catalog 'k': column 'tags' must be text, got VARCHAR\[\] \(CAST"),
        ("SELECT ['a'] AS site_id, 'p' AS tags, '" + URI_A + "' AS uri",
         r"catalog 'k': column 'site_id' must be text, got VARCHAR\[\] \(CAST"),
        ("SELECT 'a' AS site_id, 'p' AS tags, 5 AS uri",
         r"catalog 'k': column 'uri' must be text, got INTEGER"),
        ("SELECT 'a' AS site_id, 'p' AS tags",
         r"catalog 'k' has no column 'uri'"),
        ("SELECT 'p' AS tags, '" + URI_A + "' AS uri",
         r"catalog 'k' has no column 'site_id'"),
        (_one_row("a17") + " UNION ALL " + _one_row("a17"),
         r"catalog 'k': two rows have the same key \(site_id='a17'\)"),
        (_one_row("a17", uri="s3://other/x.parquet"),
         r"catalog 'k', row \(site_id='a17'\): uri 's3://other/x.parquet' doesn't start "
         r"with an allowed prefix"),
        (_one_row("a17", uri="s3://bucket/files/*.parquet"),
         r"catalog 'k', row \(site_id='a17'\): uri 's3://bucket/files/\*.parquet' has glob "
         r"characters \(\*, \?, \[ or \{\); a row names one file"),
        (_one_row("a17", uri="s3://bucket/files/a?.parquet"), r"has glob characters"),
        (_one_row("a17", uri="s3://bucket/files/[ab].parquet"), r"has glob characters"),
        (_one_row("a17", uri="s3://bucket/files/{a,b}.parquet"), r"has glob characters"),
        (_one_row("a17", uri="s3://bucket/files/a.csv"),
         r"catalog 'k', row \(site_id='a17'\): uri 's3://bucket/files/a.csv' must name a "
         r"\.parquet file \(file-from tables read parquet\)"),
        (_one_row("a17", uri="s3://bucket/files/"), r"must name a \.parquet file"),
    ])
    def test_refused(self, tmp_path: Path, sql: str, message: str) -> None:
        store = _store(tmp_path)
        store.run()
        _set_sql(store, "k", sql)
        report = store.run()
        assert report["refreshed"] == []
        assert report["failed"]["k"]
        with pytest.raises(LookupFailure, match=message):
            raise LookupFailure(report["failed"]["k"])
        _assert_kept(store)

    def test_bad_uri_without_key(self, tmp_path: Path) -> None:
        store = _store(tmp_path, key=None)
        store.run()
        _set_sql(store, "k", _one_row("a17", uri="s3://bucket/files/../x"))
        report = store.run()
        assert report["failed"]["k"] == (
            "catalog 'k': uri 's3://bucket/files/../x' contains '..'"
        )
        _assert_kept(store)

    def test_check_rows_reads_to_the_end(self) -> None:
        spec = parse_catalogs({"k": CATALOG}, "f.yaml")["k"]

        def rows() -> Iterator[Dict[str, Any]]:
            for index in range(5):
                uri = URI_A if index < 4 else "s3://other/x.parquet"
                yield {"site_id": f"s{index}", "tags": "p", "uri": uri}

        with pytest.raises(LookupFailure, match="s3://other/x.parquet"):
            check_rows(spec, rows())

    def test_unexpected_error_keeps_file(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _store(tmp_path)
        store.run()

        def fail(*args: Any) -> None:
            raise RuntimeError("disk full")

        monkeypatch.setattr(catalog_files, "first_duplicate", fail)
        report = store.run()
        assert report["failed"] == {"k": "disk full"}
        assert store.results["k"].error == "disk full"
        _assert_kept(store)

    def test_refused_catalog_does_not_block_others(self, tmp_path: Path) -> None:
        bad = {**CATALOG, "sql": _one_row("a 17")}
        store = _store(tmp_path, extra={"bad": bad})
        report = store.run()
        assert report["refreshed"] == ["k"]
        assert list(report["failed"]) == ["bad"]


class TestSchedule:
    """When a catalog is due."""

    @pytest.mark.parametrize("refresh", [None, "1d"])
    def test_never_attempted_is_due(self, tmp_path: Path, refresh: Optional[str]) -> None:
        store = _store(tmp_path, refresh=refresh)
        assert store.due() == ["k"]
        assert store.seconds_until_due() == 0.0

    def test_never_loaded_retry(self, tmp_path: Path) -> None:
        store = _store(tmp_path, refresh="1d", sql=_one_row("a 17"))
        store.run()
        attempted = store.results["k"].attempted_at
        assert store.results["k"].row_count is None
        assert store.due(attempted + NEVER_LOADED_RETRY_SECONDS - 1) == []
        assert store.due(attempted + NEVER_LOADED_RETRY_SECONDS) == ["k"]
        assert store.seconds_until_due(attempted) == pytest.approx(NEVER_LOADED_RETRY_SECONDS)

    def test_never_loaded_retry_with_short_refresh(self, tmp_path: Path) -> None:
        store = _store(tmp_path, refresh="1m", sql=_one_row("a 17"))
        store.run()
        attempted = store.results["k"].attempted_at
        assert store.due(attempted + 60) == ["k"]

    def test_committed_waits_for_refresh(self, tmp_path: Path) -> None:
        store = _store(tmp_path, refresh="1d")
        store.run()
        fetched = store.results["k"].fetched_at
        assert store.due(fetched + NEVER_LOADED_RETRY_SECONDS) == []
        assert store.due(fetched + 86400) == ["k"]

    def test_committed_without_refresh_is_never_due(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.run()
        assert store.due(store.results["k"].fetched_at + 10 ** 9) == []
        assert store.seconds_until_due() is None


class TestBusy:
    """One refresh at a time per store."""

    def test_second_run_is_skipped(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store._refreshing = True
        assert store.run() == {"refreshed": [], "failed": {}, "skipped": True}
        assert store.results["k"].attempted_at is None


class TestStatus:
    """The status entries."""

    def test_status_entry(self, tmp_path: Path) -> None:
        store = _store(tmp_path, refresh="1d")
        store.run()
        entry = store.status()[0]
        assert list(entry) == STATUS_KEYS
        assert entry["name"] == "k" and entry["source"] == "f.yaml"
        assert entry["columns"] == ["site_id", "tags"]
        assert entry["key"] == ["site_id"] and entry["rows"] == 2 and entry["error"] is None
        assert entry["next_refresh"] == entry["fetched_at"] + 86400

    def test_status_without_key(self, tmp_path: Path) -> None:
        assert _store(tmp_path, key=None).status()[0]["key"] is None


class TestFilesOwnership:
    """When the store makes its catalog files directory."""

    def test_no_catalogs_opens_nothing(self, tmp_path: Path) -> None:
        store = CatalogStore({}, LookupContext(str(tmp_path / "config")), str(tmp_path))
        assert store.files is None
        assert list(tmp_path.glob("api_dock_catalogs_*")) == []

    def test_open_files_false(self, tmp_path: Path) -> None:
        specs = parse_catalogs({"k": CATALOG}, "f.yaml")
        store = CatalogStore(specs, LookupContext(str(tmp_path / "config")), str(tmp_path),
                             open_files=False)
        assert store.files is None
        assert list(tmp_path.glob("api_dock_catalogs_*")) == []
        assert store.due() == []
        assert store.seconds_until_due() is None

    def test_close_waits_for_a_running_refresh(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _store(tmp_path)
        writing, release = threading.Event(), threading.Event()
        original = catalogs._write_file

        def slow_write(*args: Any) -> None:
            writing.set()
            release.wait(5)
            original(*args)

        monkeypatch.setattr(catalogs, "_write_file", slow_write)
        reports: List[Dict[str, Any]] = []
        refresh = threading.Thread(target=lambda: reports.append(store.run()))
        refresh.start()
        assert writing.wait(5)
        closer = threading.Thread(target=store.close)
        closer.start()
        closer.join(0.2)
        assert closer.is_alive()
        release.set()
        refresh.join(5)
        closer.join(5)
        assert not closer.is_alive()
        assert reports[0]["refreshed"] == ["k"]
        assert store.files is None

    def test_after_close(self, tmp_path: Path) -> None:
        store = _store(tmp_path)
        store.close()
        store.close()
        assert store.files is None
        assert store.seconds_until_due() is None
        assert store.run()["failed"] == {"k": "the catalog files are closed"}

    def test_settings_apply_to_the_connection(self, tmp_path: Path) -> None:
        backend = DuckDBBackend({"threads": 1})
        store = _store(tmp_path, backend=backend)
        assert store.connection.execute("SELECT current_setting('threads')").fetchone()[0] == 1

    def test_failed_setting_makes_no_directory(self, tmp_path: Path) -> None:
        backend = DuckDBBackend({"no_such_setting": 1})
        with pytest.raises(ValueError, match="no_such_setting"):
            _store(tmp_path, backend=backend)
        assert list(tmp_path.glob("api_dock_catalogs_*")) == []


def test_refresh_writes_with_one_thread(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = DuckDBBackend({"threads": 4})
    store = _store(tmp_path, backend=backend)
    seen: List[int] = []
    original = catalog_files.write_sorted

    def record(relation: Any, columns: List[str], path: str) -> None:
        seen.append(relation.query("r", "SELECT current_setting('threads')").fetchone()[0])
        original(relation, columns, path)

    monkeypatch.setattr(catalog_files, "write_sorted", record)
    assert store.run()["refreshed"] == ["k"]
    assert seen == [1]
    # Request queries keep the configured threads.
    with backend.connection([]) as conn:
        assert conn.execute("SELECT current_setting('threads')").fetchone()[0] == 4


def test_sql_refresh_releases_slot_before_checks(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backend = DuckDBBackend({"max_concurrent_queries": 1})
    slots = MagicMock()
    backend._slots = slots
    store = _store(tmp_path, backend=backend)
    released_before_checks: List[bool] = []
    original = catalog_files.iter_rows

    def record(*args: Any) -> Iterator[Dict[str, Any]]:
        released_before_checks.append(slots.release.called)
        return original(*args)

    monkeypatch.setattr(catalog_files, "iter_rows", record)
    assert store.run()["refreshed"] == ["k"]
    assert released_before_checks == [True]
    slots.acquire.assert_called_once()
    slots.release.assert_called_once()


class TestReader:
    """A request's reader: file queries and their answers."""

    def test_one_file(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A), ("b", "x", URI_B)])
        assert _resolve(store, _table(params={"site_id": "site"}), site=["a"]).files == [URI_A]

    def test_list_of_values(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A), ("b", "x", URI_B)])
        resolved = _resolve(store, _table(params={"site_id": "site"}), site=["b", "a"])
        assert resolved.files == [URI_A, URI_B]

    def test_some_values_have_no_file(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        resolved = _resolve(store, _table(params={"site_id": "site"}), site=["a", "z"])
        assert resolved.files == [URI_A]

    def test_no_file(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        _assert_answer(store, _table(params={"site_id": "site"}), {"site": ["z"]},
                       404, "Not found")

    def test_missing_param(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        _assert_answer(store, _table(params={"site_id": "site"}), {},
                       400, "Required parameter 'site' is missing")

    def test_too_many_files(self, tmp_path: Path) -> None:
        rows = [("a", "x", URI_A), ("b", "x", URI_B), ("a", "y", URI_C)]
        store = _files_store(tmp_path, rows)
        table = _table(params={"site_id": "site", "model": "m"}, max_files=2)
        _assert_answer(store, table, {"site": ["a", "b"], "m": ["x", "y"]},
                       400, "Too many files: at most 2")

    def test_same_values_beyond_max_files_is_a_catalog_error(
            self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        rows = [("a", "x", URI_A), ("b", "x", URI_B), ("c", "x", URI_C)]
        store = _files_store(tmp_path, rows)
        with caplog.at_level(logging.WARNING):
            _assert_answer(store, _table(params={"model": "m"}, max_files=2), {"m": ["x"]},
                           500, "Catalog error")
        assert "model='x'" in caplog.text

    def test_too_many_values(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)], load=False)
        _assert_answer(store, _table(params={"site_id": "site"}, max_files=2),
                       {"site": ["a", "b", "c"]}, 400, "Too many values for 'site': at most 2")

    def test_default_max_files(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)], load=False)
        values = {"site": [f"s{index}" for index in range(51)]}
        _assert_answer(store, _table(params={"site_id": "site"}), values,
                       400, "Too many values for 'site': at most 50")

    def test_two_files_for_same_values(
            self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A), ("b", "x", URI_B)])
        with caplog.at_level(logging.WARNING):
            _assert_answer(store, _table(params={"model": "m"}), {"m": ["x"]},
                           500, "Catalog error")
        warning = caplog.text
        assert "'k'" in warning and "'t'" in warning and "model='x'" in warning

    def test_same_file_twice_is_one_file(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A), ("a", "x", URI_A)])
        assert _resolve(store, _table(params={"site_id": "site"}), site=["a"]).files == [URI_A]

    def test_values_only_matches_one_file(self, tmp_path: Path) -> None:
        one = _files_store(tmp_path / "one", [("a", "x", URI_A), ("b", "y", URI_B)])
        assert _resolve(one, _table(values={"model": "x"})).files == [URI_A]
        two = _files_store(tmp_path / "two", [("a", "x", URI_A), ("b", "x", URI_B)])
        _assert_answer(two, _table(values={"model": "x"}), {}, 500, "Catalog error")

    def test_not_committed(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)], load=False)
        with caplog.at_level(logging.WARNING):
            _assert_answer(store, _table(params={"site_id": "site"}), {"site": ["a"]},
                           503, "Database unavailable")
        assert "'k'" in caplog.text

    def test_no_files(self, tmp_path: Path) -> None:
        specs = parse_catalogs({"k": {**CATALOG, "columns": ["site_id"]}}, "f.yaml")
        store = CatalogStore(specs, LookupContext(str(tmp_path)), open_files=False)
        _assert_answer(store, _table(params={"site_id": "site"}), {"site": ["a"]},
                       503, "Database unavailable")

    def test_zero_rows(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [])
        _assert_answer(store, _table(params={"site_id": "site"}), {"site": ["a"]},
                       404, "Not found")

    def test_closed_store(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        store.close()
        _assert_answer(store, _table(params={"site_id": "site"}), {"site": ["a"]},
                       503, "Database unavailable")

    def test_reader_open_during_close(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        table = _table(params={"site_id": "site"})
        directory = Path(store.files.directory)
        with store.reader() as reader:
            assert reader.resolve(table, {"site": ["a"]}).files == [URI_A]
            store.close()
            assert [path.name for path in directory.iterdir()] == ["k.1.parquet"]
            # The request keeps reading the file it took: the connection stays open.
            assert reader.resolve(table, {"site": ["a"]}).files == [URI_A]
        assert list(directory.iterdir()) == []
        assert store.connection is None

    def test_close_closes_the_connection(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        connection = store.connection
        store.close()
        assert store.connection is None
        with pytest.raises(duckdb.ConnectionException):
            connection.execute("SELECT 1")
        store.close()

    def test_other_catalog_errors_are_not_503(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])

        def broken(*args: Any) -> List[Dict[str, Any]]:
            raise duckdb.CatalogException("Function with name x does not exist")

        monkeypatch.setattr(catalog_files, "find_files", broken)
        with pytest.raises(duckdb.CatalogException):
            _resolve(store, _table(params={"site_id": "site"}), site=["a"])

    def test_reader_sees_one_version(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        first, second = _table("t1", params={"site_id": "site"}), _table(
            "t2", params={"site_id": "site"})
        with store.reader() as reader:
            assert reader.resolve(first, {"site": ["a"]}).files == [URI_A]
            _set_rows(store, [("a", "x", URI_B)])
            assert store.run()["refreshed"] == ["k"]
            assert reader.resolve(second, {"site": ["a"]}).files == [URI_A]
        assert _resolve(store, second, site=["a"]).files == [URI_B]

    def test_old_file_deleted_when_the_request_ends(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        with store.reader() as reader:
            reader.resolve(_table(params={"site_id": "site"}), {"site": ["a"]})
            _set_rows(store, [("a", "x", URI_B)])
            assert store.run()["refreshed"] == ["k"]
            assert _file_names(store) == ["k.1.parquet", "k.2.parquet"]
        assert _file_names(store) == ["k.2.parquet"]

    def test_unread_catalog_is_not_held(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        with store.reader():
            assert store.run()["refreshed"] == ["k"]
            assert _file_names(store) == ["k.2.parquet"]

    def test_refresh_on_another_thread(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        first, second = _table("t1", params={"site_id": "site"}), _table(
            "t2", params={"site_id": "site"})
        reports: List[Dict[str, Any]] = []
        with store.reader() as reader:
            assert reader.resolve(first, {"site": ["a"]}).files == [URI_A]
            _set_rows(store, [("a", "x", URI_B)])
            thread = threading.Thread(target=lambda: reports.append(store.run()))
            thread.start()
            thread.join()
            assert reader.resolve(second, {"site": ["a"]}).files == [URI_A]
        assert reports[0]["refreshed"] == ["k"]

    def test_refresh_after_reader_closes(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        _resolve(store, _table(params={"site_id": "site"}), site=["a"])
        _set_rows(store, [("a", "x", URI_B)])
        assert store.run()["refreshed"] == ["k"]
        assert _resolve(store, _table(params={"site_id": "site"}), site=["a"]).files == [URI_B]

    def test_uri_stays_empty(self, tmp_path: Path) -> None:
        store = _files_store(tmp_path, [("a", "x", URI_A)])
        resolved = _resolve(store, _table(params={"site_id": "site"}), site=["a"])
        assert resolved.uri == ""
        assert resolved.uris == [URI_A]
        assert resolved.is_file_from


class TestServer:
    """Catalogs when the route mapper starts and closes."""

    def test_startup_runs_required_catalogs(self, tmp_path: Path) -> None:
        mapper = RouteMapper(_server(tmp_path, {"k": {**CATALOG, "sql": GOOD_SQL,
                                                      "required": True}}))
        assert mapper.catalogs.results["k"].row_count == 2
        assert mapper.catalog_specs["k"].query.required

    def test_startup_skips_optional_catalogs(self, tmp_path: Path) -> None:
        mapper = RouteMapper(_server(tmp_path, {"k": {**CATALOG, "sql": GOOD_SQL}}))
        assert mapper.catalogs.status()[0]["attempted_at"] is None
        assert mapper.catalogs.files is not None
        assert mapper.catalogs.due() == ["k"]

    def test_required_catalog_stops_startup(self, tmp_path: Path) -> None:
        config = _server(tmp_path, {"k": {**CATALOG, "sql": _one_row("a 17"), "required": True}})
        with pytest.raises(ValueError, match="Required catalog 'k' failed: catalog 'k': "
                                             "column 'site_id'"):
            RouteMapper(config)

    def test_config_error_before_catalog_runs(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        write = MagicMock()
        monkeypatch.setattr(catalogs, "_write_file", write)
        config = _server(tmp_path, {"k": {**CATALOG, "sql": GOOD_SQL, "required": True}},
                         routes=[{"route": "x", "sql": "SELECT * FROM [[no_such_table]]"}])
        with pytest.raises(ValueError, match="no_such_table"):
            RouteMapper(config)
        write.assert_not_called()

    def test_same_name_as_lookup_stops_startup(self, tmp_path: Path) -> None:
        config = _server(tmp_path, {"k": {**CATALOG, "sql": GOOD_SQL}},
                         lookups={"k": {"sql": "SELECT 1 AS n"}})
        with pytest.raises(ValueError, match="'k' is defined as both a lookup"):
            RouteMapper(config)

    def test_bad_directory_stops_startup(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing"
        config = _server(tmp_path, {"k": {**CATALOG, "sql": GOOD_SQL}}, directory=str(missing))
        with pytest.raises(ValueError, match=str(missing)):
            RouteMapper(config)
        assert not missing.exists()

    def test_bad_settings_stop_startup(self, tmp_path: Path) -> None:
        config = _server(tmp_path, {"k": {**CATALOG, "sql": GOOD_SQL}},
                         settings={"catalogs": {"folder": "x"}})
        with pytest.raises(ValueError, match="settings.catalogs: unknown key"):
            RouteMapper(config)

    def test_open_catalogs_false(self, tmp_path: Path) -> None:
        config = _server(tmp_path, {"k": {**CATALOG, "sql": GOOD_SQL, "required": True}})
        mapper = RouteMapper(config, open_catalogs=False)
        assert list(mapper.catalog_specs) == ["k"]
        assert mapper.catalogs.files is None
        assert mapper.catalogs.results["k"].attempted_at is None
        assert list((tmp_path / "catalogs").glob("api_dock_catalogs_*")) == []

    def test_no_catalogs(self, tmp_path: Path) -> None:
        mapper = RouteMapper(_server(tmp_path, {}))
        assert mapper.catalogs.files is None
        assert list((tmp_path / "catalogs").glob("api_dock_catalogs_*")) == []

    def test_describe_does_not_load_catalogs(
            self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        missing = tmp_path / "missing.parquet"
        _server(tmp_path, {"k": {**CATALOG, "required": True,
                                 "sql": f"SELECT * FROM read_parquet('{missing}')"}})
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(cli, ["describe"])
        assert result.exit_code == 0, result.output
        assert list((tmp_path / "catalogs").glob("api_dock_catalogs_*")) == []

    def test_aclose_closes_files(self, tmp_path: Path) -> None:
        mapper = RouteMapper(_server(tmp_path, {"k": {**CATALOG, "sql": GOOD_SQL}}))
        directory = Path(mapper.catalogs.files.directory)
        asyncio.run(mapper.aclose())
        assert mapper.catalogs.files is None
        # The closed files object is dropped, and dropping it deletes its directory.
        assert not directory.exists()
        asyncio.run(mapper.aclose())


#
# INTERNAL
#
def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))



def _store(tmp_path: Path, sql: str = GOOD_SQL, key: Optional[List[str]] = ["site_id"],
           refresh: Optional[str] = None, backend: Optional[DuckDBBackend] = None,
           extra: Optional[Dict[str, Any]] = None) -> CatalogStore:
    entry = {**CATALOG, "sql": sql}
    if key is None:
        del entry["key"]
    else:
        entry["key"] = key
    if refresh is not None:
        entry["refresh"] = refresh
    specs = parse_catalogs({"k": entry, **(extra or {})}, "f.yaml")
    context = LookupContext(str(tmp_path / "config"), backend=backend)
    return CatalogStore(specs, context, str(tmp_path))


def _set_sql(store: CatalogStore, name: str, sql: str) -> None:
    spec = store.specs[name]
    store.specs[name] = dataclasses.replace(
        spec, query=dataclasses.replace(spec.query, sql=sql)
    )


def _stored(store: CatalogStore, name: str) -> List[Dict[str, Any]]:
    """The rows of a catalog's current file, sorted by uri."""
    path = store.files.take(name)
    try:
        result = duckdb.execute(f"SELECT * FROM read_parquet('{path}') ORDER BY uri")
        columns = [description[0] for description in result.description]
        return [dict(zip(columns, row)) for row in result.fetchall()]
    finally:
        store.files.release(path)


def _file_names(store: CatalogStore) -> List[str]:
    """The names of the files in the store's process directory."""
    return sorted(path.name for path in Path(store.files.directory).iterdir())


def _assert_kept(store: CatalogStore) -> None:
    assert [row["site_id"] for row in _stored(store, "k")] == ["a17", "b2"]
    assert store.results["k"].row_count == 2
    assert store.results["k"].error
    assert _file_names(store) == ["k.1.parquet"]


def _server(root: Path, catalog_entries: Dict[str, Any], directory: Optional[str] = None,
            settings: Optional[Dict[str, Any]] = None, routes: Optional[List[Any]] = None,
            lookups: Optional[Dict[str, Any]] = None) -> str:
    """Write a config with one database and the given catalogs; return its path."""
    config_dir = root / "api_dock_config"
    (root / "catalogs").mkdir(exist_ok=True)
    _write(config_dir / "databases" / "config.yaml", {
        "catalogs": catalog_entries, "lookups": lookups or {},
    })
    _write(config_dir / "databases" / "db.yaml", {
        "name": "db", "routes": routes or [{"route": "one", "sql": "SELECT 1 AS n"}],
    })
    _write(config_dir / "config.yaml", {
        "name": "t", "databases": ["db"],
        "settings": settings or {"catalogs": {"directory": directory or str(root / "catalogs")}},
    })
    return str(config_dir / "config.yaml")


def _rows_sql(rows: List[Any]) -> str:
    """SQL for catalog rows: (site_id, model, uri)."""
    if not rows:
        return ("SELECT 'a' AS site_id, 'x' AS model, "
                "'s3://bucket/files/a.parquet' AS uri WHERE false")
    values = ", ".join(f"('{s}', '{m}', '{u}')" for s, m, u in rows)
    return f"SELECT * FROM (VALUES {values}) t(site_id, model, uri)"


def _files_store(root: Path, rows: List[Any], load: bool = True) -> CatalogStore:
    """A store with catalog 'k' (columns site_id and model; no key)."""
    root.mkdir(parents=True, exist_ok=True)
    entry = {"sql": _rows_sql(rows), "columns": ["site_id", "model"], "allow": [ALLOW]}
    store = CatalogStore(parse_catalogs({"k": entry}, "f.yaml"),
                         LookupContext(str(root / "config")), str(root))
    if load:
        assert store.run()["refreshed"] == ["k"]
    return store


def _set_rows(store: CatalogStore, rows: List[Any]) -> None:
    _set_sql(store, "k", _rows_sql(rows))


def _table(name: str = "t", values: Optional[Dict[str, str]] = None,
           params: Optional[Dict[str, str]] = None,
           max_files: Optional[int] = None) -> TableReference:
    spec = FileFromSpec("k", values or {}, params or {}, max_files)
    return TableReference(name=name, uri="", file_from=spec)


def _resolve(store: CatalogStore, table: TableReference, **values: List[str]) -> TableReference:
    with store.reader() as reader:
        return reader.resolve(table, values)


def _assert_answer(store: CatalogStore, table: TableReference, values: Dict[str, List[str]],
                   status: int, message: str) -> None:
    with pytest.raises(FileFromError) as caught:
        with store.reader() as reader:
            reader.resolve(table, values)
    assert (caught.value.status_code, caught.value.message) == (status, message)
