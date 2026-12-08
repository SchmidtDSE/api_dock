"""

Tests for keyed lookups: the key, the row checks and the key index

A keyed lookup has a ``key:``. Its rows are checked when they are fetched
(at startup and at each refresh), and each row's ``uri`` is indexed by its key
values. Covers the ``key:`` shape, the row checks (key values must be plain
text, and unique), what a failed run keeps, ``set_rows``, and the status of
a keyed lookup. The ``uri`` checks are in test_keyed_lookup_requests.py.

License: BSD 3-Clause

"""
#
# IMPORTS
#
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import pytest
import yaml

from api_dock.lookups import LookupContext, LookupStore, parse_lookups
from api_dock.route_mapper import RouteMapper


#
# CONSTANTS
#
SITE_KEY: List[Dict[str, str]] = [{"column": "site_id", "param": "site_id"}]
SITE_AND_DAY_KEY: List[Dict[str, str]] = [
    {"column": "site_id", "param": "site_id"},
    {"column": "day", "param": "day"},
]
ALLOW: List[str] = ["s3://example-bucket/runs/"]
# (site, uri) rows of the index file.
SITES: List[Tuple[str, str]] = [
    ("a17", "s3://example-bucket/runs/a17.parquet"),
    ("b02", "s3://example-bucket/runs/b02.parquet"),
]
URI_X: str = "s3://example-bucket/runs/x.parquet"
URI_Y: str = "s3://example-bucket/runs/y.parquet"


#
# PUBLIC
#
class TestKeyShape:
    """The ``key:`` of a lookup."""

    @pytest.mark.parametrize("source", [
        {"sql": "SELECT 1"},
        {"url": "https://example.org/sites.json"},
        {"remote": "core", "path": "sites"},
    ])
    def test_every_source(self, source: Dict[str, Any]) -> None:
        spec = parse_lookups({"k": {**source, "key": SITE_AND_DAY_KEY, "allow": ALLOW}},
                             "test.yaml")["k"]
        assert spec.key == [("site_id", "site_id"), ("day", "day")]

    def test_no_key(self) -> None:
        assert parse_lookups({"k": {"sql": "SELECT 1"}}, "test.yaml")["k"].key == []

    def test_column_and_param_can_differ(self) -> None:
        key = [{"column": "site_id", "param": "site"}]
        assert parse_lookups({"k": {"sql": "SELECT 1", "key": key, "allow": ALLOW}},
                             "t")["k"].key == [
            ("site_id", "site")
        ]

    @pytest.mark.parametrize("param", ["self.schema", "self.name", "self.version"])
    def test_param_from_the_database(self, param: str) -> None:
        key = [{"column": "model", "param": param}, {"column": "site_id", "param": "site_id"}]
        assert parse_lookups({"k": {"sql": "SELECT 1", "key": key, "allow": ALLOW}},
                             "t")["k"].key == [
            ("model", param), ("site_id", "site_id")
        ]

    @pytest.mark.parametrize("key, message", [
        ("site_id", "'key' must be a non-empty list"),
        ([], "'key' must be a non-empty list"),
        (None, "'key' must be a non-empty list"),
        (["site_id"], r"key item 'site_id' must be a mapping with exactly 'column' and 'param'"),
        ([{"column": "site_id"}], "must be a mapping with exactly 'column' and 'param'"),
        ([{"column": "a", "param": "a", "other": "x"}], "exactly 'column' and 'param'"),
        ([{"column": "", "param": "a"}], "'column' must be letters, digits and underscores"),
        ([{"column": "site-id", "param": "a"}], "'column' must be letters, digits and underscores"),
        ([{"column": "a", "param": "1a"}], "'param' must be letters, digits and underscores"),
        ([{"column": "a", "param": 3}], "'param' must be letters, digits and underscores"),
        ([{"column": "a", "param": "self.other"}],
         "'param' must be letters, digits and underscores, or one of self.name, self.schema, "
         "self.version"),
        ([{"column": "a", "param": "self."}], "'param' must be letters, digits and underscores"),
        ([{"column": "a", "param": "cookies.a"}],
         "'param' must be letters, digits and underscores"),
        ([{"column": "self.schema", "param": "a"}],
         "'column' must be letters, digits and underscores"),
        ([{"column": "a", "param": "a"}, {"column": "a", "param": "b"}], "repeats column 'a'"),
        ([{"column": "a", "param": "p"}, {"column": "b", "param": "p"}], "repeats param 'p'"),
    ])
    def test_invalid(self, key: Any, message: str) -> None:
        with pytest.raises(ValueError, match=message) as error:
            parse_lookups({"k": {"sql": "SELECT 1", "key": key}}, "test.yaml")
        assert "test.yaml: lookup 'k'" in str(error.value)

    @pytest.mark.parametrize("allow", [None, []])
    def test_needs_allow(self, allow: Any) -> None:
        entry = {"sql": "SELECT 1", "key": SITE_KEY}
        if allow is not None:
            entry["allow"] = allow
        with pytest.raises(ValueError, match="lookup 'k'.*needs an 'allow' list"):
            parse_lookups({"k": entry}, "test.yaml")

    def test_sql_variables_still_refused(self) -> None:
        with pytest.raises(ValueError, match="can't use"):
            parse_lookups({"k": {"sql": "SELECT {{site_id}}", "key": SITE_KEY, "allow": ALLOW}},
                          "test.yaml")


class TestRowChecks:
    """Key values are checked, and indexed, each time the rows are fetched."""

    def test_index(self, tmp_path: Path) -> None:
        store = _store(tmp_path, _values_sql([("a17", URI_X), ("A17", URI_Y)]))
        report = store.run()
        assert report["refreshed"] == ["k"] and report["rejected"] is None
        assert store.results["k"].index == {("a17",): URI_X, ("A17",): URI_Y}

    def test_composite_index(self, tmp_path: Path) -> None:
        sql = (f"SELECT * FROM (VALUES ('a17', 'd1', '{URI_X}'), ('a17', 'd2', '{URI_Y}')) "
               "t(site_id, day, uri)")
        store = _store(tmp_path, sql, key=SITE_AND_DAY_KEY)
        store.run()
        assert store.results["k"].index[("a17", "d2")] == URI_Y

    def test_lookup_without_key_has_no_index(self, tmp_path: Path) -> None:
        store = _store(tmp_path, _values_sql([("a17", "x"), ("a17", "y")]), key=None)
        assert store.run()["rejected"] is None
        assert store.results["k"].index is None and len(store.rows("k")) == 2

    @pytest.mark.parametrize("sql, message", [
        ("SELECT 'x' AS uri", "row 0 has no key column 'site_id'"),
        ("SELECT 17 AS site_id", r"must be text, got 17 \(CAST site_id to text"),
        ("SELECT NULL::VARCHAR AS site_id", "must be text, got None"),
        ("SELECT ' a17' AS site_id", "' a17' must be letters, digits"),
        ("SELECT 'a17 ' AS site_id", "'a17 ' must be letters, digits"),
        ("SELECT 'a17' || chr(10) AS site_id", r"'a17\\n' must be letters, digits"),
        ("SELECT 'a/17' AS site_id", "'a/17' must be letters, digits"),
        ("SELECT '' AS site_id", "'' must be letters, digits"),
        (f"SELECT * FROM (VALUES ('a17', '{URI_X}'), ('b02', '{URI_X}'), ('a17', '{URI_Y}')) "
         "t(site_id, uri)", r"rows 0 and 2 have the same key \(site_id='a17'\)"),
    ])
    def test_refused(self, tmp_path: Path, sql: str, message: str) -> None:
        store = _store(tmp_path, sql)
        report = store.run()
        assert report["refreshed"] == [] and report["rejected"] is None
        assert "lookup 'k'" in report["failed"]["k"]
        assert re.search(message, report["failed"]["k"]), report["failed"]["k"]
        assert store.rows("k") is None and store.results["k"].index is None
        assert store.status()[0]["error"] == report["failed"]["k"]

    def test_number_from_http_lookup(self, tmp_path: Path, http_server: Any) -> None:
        http_server.body = [{"site_id": 17, "uri": URI_X}]
        store = LookupStore(str(tmp_path))
        store.configure(parse_lookups(
            {"k": {"url": http_server.url, "key": SITE_KEY, "allow": ALLOW}}, "test"
        ), LookupContext(str(tmp_path)))
        report = store.run()
        assert "must be text, got 17" in report["failed"]["k"]
        assert "CAST" not in report["failed"]["k"]

    def test_refused_lookup_does_not_block_others(self, tmp_path: Path) -> None:
        store = LookupStore(str(tmp_path))
        store.configure(parse_lookups({
            "k": {"sql": "SELECT 17 AS site_id", "key": SITE_KEY, "allow": ALLOW},
            "plain": {"sql": "SELECT 1 AS n"},
        }, "test"), LookupContext(str(tmp_path)))
        report = store.run()
        assert report["refreshed"] == ["plain"] and report["rejected"] is None
        assert "lookup 'k'" in report["failed"]["k"]
        assert store.rows("plain") == [{"n": 1}] and store.rows("k") is None


class TestSetRows:
    """set_rows can't skip the row checks of a keyed lookup."""

    def test_keyed_lookup_refused(self, tmp_path: Path) -> None:
        store = _store(tmp_path, _values_sql(SITES))
        store.run()
        with pytest.raises(ValueError, match="keyed lookup 'k'"):
            store.set_rows("k", [{"site_id": "zz9", "uri": URI_X}])
        assert [row["site_id"] for row in store.rows("k")] == ["a17", "b02"]
        assert set(store.results["k"].index) == {("a17",), ("b02",)}

    def test_lookup_without_key_allowed(self, tmp_path: Path) -> None:
        store = _store(tmp_path, "SELECT 1 AS n", key=None)
        store.set_rows("k", [{"n": 2}])
        assert store.rows("k") == [{"n": 2}]


class TestStatus:
    """The status of a keyed lookup shows its key columns."""

    def test_key_shown_for_keyed_lookup_only(self, tmp_path: Path) -> None:
        store = LookupStore(str(tmp_path))
        store.configure(parse_lookups({
            "k": {"sql": f"SELECT 'a' AS site_id, 'd' AS day, '{URI_X}' AS uri",
                  "key": SITE_AND_DAY_KEY, "allow": ALLOW},
            "plain": {"sql": "SELECT 1 AS n"},
        }, "test"), LookupContext(str(tmp_path)))
        store.run()
        status = {s["name"]: s for s in store.status()}
        assert status["k"]["key"] == ["site_id", "day"]
        assert "key" not in status["plain"]


class TestServer:
    """Keyed lookups in a running config: startup and refresh."""

    def test_startup(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path, SITES)
        assert set(mapper.lookups.results["site_files"].index) == {("a17",), ("b02",)}

    def test_refused_rows_stop_startup(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match=r"site_files.*same key \(site_id='a17'\)"):
            _mapper(tmp_path, SITES + [("a17", "s3://example-bucket/runs/other.parquet")])

    def test_refused_rows_start_without_rows_when_not_required(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path, [("a 17", "s3://example-bucket/runs/a17.parquet")],
                         required=False)
        assert mapper.lookups.rows("site_files") is None
        assert "'a 17' must be letters" in mapper.lookups.status()[0]["error"]

    def test_refresh_keeps_previous_rows(self, tmp_path: Path, caplog: Any) -> None:
        mapper = _mapper(tmp_path, SITES)
        _index(tmp_path, SITES + [("a17", "s3://example-bucket/runs/other.parquet")])
        with caplog.at_level("WARNING"):
            report = mapper.refresh_lookups()
        assert report["refreshed"] == [] and "same key" in report["failed"]["site_files"]
        result = mapper.lookups.results["site_files"]
        assert [row["site_id"] for row in result.rows] == ["a17", "b02"]
        assert result.index[("a17",)] == SITES[0][1]
        assert "same key" in mapper.lookups.status()[0]["error"]
        assert "site_files" in caplog.text and "site_id='a17'" in caplog.text

    def test_refresh_replaces_rows_and_index(self, tmp_path: Path) -> None:
        mapper = _mapper(tmp_path, SITES)
        _index(tmp_path, SITES[1:] + [("c33", "s3://example-bucket/runs/c33.parquet")])
        assert mapper.refresh_lookups()["refreshed"] == ["site_files"]
        assert set(mapper.lookups.results["site_files"].index) == {("b02",), ("c33",)}


#
# INTERNAL
#
def _values_sql(rows: List[Tuple[str, str]]) -> str:
    values = ", ".join(f"('{site}', '{uri}')" for site, uri in rows)
    return f"SELECT * FROM (VALUES {values}) t(site_id, uri)"


def _store(root: Path, sql: str,
           key: Optional[List[Dict[str, str]]] = SITE_KEY) -> LookupStore:
    entry: Dict[str, Any] = {"sql": sql}
    if key is not None:
        entry["key"] = key
        entry["allow"] = ALLOW
    store = LookupStore(str(root))
    store.configure(parse_lookups({"k": entry}, "test"), LookupContext(str(root)))
    return store


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def _index(root: Path, rows: List[Tuple[str, str]]) -> None:
    values = ", ".join(f"('{site}', '{uri}')" for site, uri in rows)
    duckdb.sql(f"COPY (SELECT * FROM (VALUES {values}) t(site, uri)) "
               f"TO '{root / 'site_index.parquet'}' (FORMAT parquet)")


def _mapper(root: Path, rows: List[Tuple[str, str]], required: bool = True) -> RouteMapper:
    _index(root, rows)
    _write(root / "databases" / "config.yaml", {
        "lookups": {"site_files": {
            "sql": "SELECT site AS site_id, uri FROM [[site_index]] ORDER BY site",
            "key": SITE_KEY,
            "allow": ["s3://example-bucket/runs/"],
            "required": required,
        }},
        "database": {"site_index": str(root / "site_index.parquet")},
    })
    _write(root / "config.yaml", {"name": "test"})
    return RouteMapper(str(root / "config.yaml"))
