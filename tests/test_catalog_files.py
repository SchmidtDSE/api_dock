"""

Tests for catalog files

``CatalogFiles`` owns one process directory and the parquet files in it: one
file per catalog refresh. These tests cover file names, publish, take and
release, when an old file is deleted, close, and cleanup; and the statements
that write, check and search one catalog file.

License: BSD 3-Clause

"""
#
# IMPORTS
#
import gc
from pathlib import Path
from typing import Any, Iterator

import duckdb
import pytest

from api_dock.catalog_files import (
    CatalogFiles,
    column_types,
    Condition,
    count_rows,
    find_files,
    first_duplicate,
    iter_rows,
    open_connection,
    ROW_GROUP_SIZE,
    write_sorted,
)


#
# PUBLIC
#
class TestDirectory:
    """The process directory."""

    def test_one_directory_per_owner(self, tmp_path: Path) -> None:
        first, second = CatalogFiles(str(tmp_path)), CatalogFiles(str(tmp_path))
        assert first.directory != second.directory
        folders = sorted(str(folder) for folder in tmp_path.glob("api_dock_catalogs_*"))
        assert folders == sorted([first.directory, second.directory])

    def test_missing_directory_fails(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing"
        with pytest.raises(ValueError, match=str(missing)):
            CatalogFiles(str(missing))

    def test_finalize_removes_directory(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        _write(files.new_path("k"))
        folder = Path(files.directory)
        del files
        gc.collect()
        assert not folder.exists()


class TestNames:
    """New file names."""

    def test_numbers_go_up_per_catalog(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        names = [Path(files.new_path(name)).name for name in ("k", "k", "other", "k")]
        assert names == ["k.1.parquet", "k.2.parquet", "other.1.parquet", "k.3.parquet"]
        assert all(Path(files.new_path("k")).parent == Path(files.directory) for _ in range(2))


class TestPublishAndTake:
    """The current file of a catalog."""

    def test_take_before_publish(self, tmp_path: Path) -> None:
        assert CatalogFiles(str(tmp_path)).take("k") is None

    def test_publish_makes_current(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        path = _write(files.new_path("k"))
        files.publish("k", path)
        assert files.take("k") == path
        assert files.take("other") is None

    def test_old_file_without_readers_is_deleted(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        old = _publish(files, "k")
        new = _publish(files, "k")
        assert not Path(old).exists() and Path(new).exists()
        assert files.take("k") == new

    def test_old_file_is_deleted_when_last_reader_releases(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        old = _publish(files, "k")
        assert files.take("k") == old and files.take("k") == old
        _publish(files, "k")
        files.release(old)
        assert Path(old).exists()
        files.release(old)
        assert not Path(old).exists()

    def test_current_file_stays_after_release(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        path = _publish(files, "k")
        files.release(files.take("k"))
        assert Path(path).exists() and files.take("k") == path

    def test_discard(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        current = _publish(files, "k")
        new = _write(files.new_path("k"))
        files.discard(new)
        files.discard(files.new_path("k"))
        assert not Path(new).exists()
        assert files.take("k") == current


class TestClose:
    """After close."""

    def test_take_returns_none(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        _publish(files, "k")
        files.close()
        files.close()
        assert files.take("k") is None

    def test_files_deleted_when_released(self, tmp_path: Path) -> None:
        files = CatalogFiles(str(tmp_path))
        held = _publish(files, "k")
        free = _publish(files, "other")
        assert files.take("k") == held
        files.close()
        assert Path(held).exists() and not Path(free).exists()
        files.release(held)
        assert not Path(held).exists()


class TestConnection:
    """The in-memory connection that reads catalog files."""

    def test_settings_apply(self) -> None:
        conn = open_connection(["SET threads = 1"])
        assert conn.execute("SELECT current_setting('threads')").fetchone()[0] == 1

    def test_failed_statement(self) -> None:
        with pytest.raises(ValueError, match="no_such_setting"):
            open_connection(["SET no_such_setting = 1"])


class TestHelpers:
    """Statements that write and check a catalog file."""

    def test_column_types(self) -> None:
        relation = duckdb.connect().sql("SELECT 'a' AS s, ['x'] AS l, 1 AS n, NULL AS z")
        assert column_types(relation) == {
            "s": "VARCHAR", "l": "VARCHAR[]", "n": "INTEGER", "z": "INTEGER",
        }

    def test_write_sorted_keeps_columns_and_sorts(self, tmp_path: Path) -> None:
        conn = duckdb.connect()
        path = str(tmp_path / "k.parquet")
        relation = conn.sql("SELECT * FROM (VALUES (1, 'b', 'x', 'u1'), (2, 'a', 'y', 'u2'), "
                            "(3, 'a', 'x', 'u3')) t(other, s, c, uri)")
        write_sorted(relation, ["s", "c", "uri"], path)
        result = conn.execute(f"SELECT * FROM read_parquet('{path}')")
        assert [d[0] for d in result.description] == ["s", "c", "uri"]
        assert result.fetchall() == [("a", "x", "u3"), ("a", "y", "u2"), ("b", "x", "u1")]

    def test_write_sorted_row_groups(self, tmp_path: Path) -> None:
        conn = duckdb.connect()
        path = str(tmp_path / "k.parquet")
        rows = 2 * ROW_GROUP_SIZE + 5_000
        write_sorted(conn.sql(f"SELECT i::VARCHAR AS s FROM range({rows}) t(i)"), ["s"], path)
        groups = conn.execute(
            f"SELECT count(DISTINCT row_group_id) FROM parquet_metadata('{path}')"
        ).fetchone()[0]
        # DuckDB rounds the size up to a multiple of 2,048 rows (20,480).
        assert groups == 3

    def test_iter_rows_batches(self, tmp_path: Path) -> None:
        conn = duckdb.connect()
        path = str(tmp_path / "k.parquet")
        write_sorted(conn.sql("SELECT i::VARCHAR AS s, 'u' AS uri FROM range(5) t(i)"),
                     ["s", "uri"], path)
        assert list(iter_rows(conn.cursor(), path, ["s"], 2)) == [{"s": str(i)} for i in range(5)]

    def test_first_duplicate(self, tmp_path: Path) -> None:
        conn = duckdb.connect()
        unique, repeated = str(tmp_path / "u.parquet"), str(tmp_path / "r.parquet")
        write_sorted(conn.sql("SELECT * FROM (VALUES ('a', 'x'), ('a', 'y')) t(s, c)"),
                     ["s", "c"], unique)
        write_sorted(conn.sql("SELECT * FROM (VALUES ('a', 'x'), ('b', 'y'), ('a', 'x')) "
                              "t(s, c)"), ["s", "c"], repeated)
        assert first_duplicate(conn, unique, ["s", "c"]) is None
        assert first_duplicate(conn, repeated, ["s", "c"]) == ("a", "x")
        assert first_duplicate(conn, repeated, ["s"]) == ("a",)

    def test_count_rows(self, tmp_path: Path) -> None:
        conn = duckdb.connect()
        path = str(tmp_path / "k.parquet")
        write_sorted(conn.sql("SELECT 'a' AS s FROM range(3)"), ["s"], path)
        assert count_rows(conn, path) == 3

    def test_path_quoted(self, tmp_path: Path) -> None:
        folder = tmp_path / "it's"
        folder.mkdir()
        conn = duckdb.connect()
        path = str(folder / "k.parquet")
        write_sorted(conn.sql("SELECT 'a' AS s, 'u' AS uri"), ["s", "uri"], path)
        assert list(iter_rows(conn, path, ["s"], 10)) == [{"s": "a"}]
        assert first_duplicate(conn, path, ["s"]) is None
        assert count_rows(conn, path) == 1
        assert find_files(conn, path, [Condition("s", ["a"])], [], 10) == [{"uri": "u"}]


class TestFindFiles:
    """The file query on a catalog file."""

    def test_one_value(self, files: Any) -> None:
        rows = find_files(*files, [Condition("site", ["a"])], ["site"], 10)
        assert rows == [{"uri": "u/a1", "site": "a"}]

    def test_several_values(self, files: Any) -> None:
        rows = find_files(*files, [Condition("site", ["a", "b"])], ["site"], 10)
        assert [row["uri"] for row in rows] == ["u/a1", "u/b1"]

    def test_two_conditions(self, files: Any) -> None:
        conditions = [Condition("site", ["a", "b"]), Condition("tag", ["p0"])]
        assert [row["uri"] for row in find_files(*files, conditions, [], 10)] == ["u/a1"]

    def test_no_match(self, files: Any) -> None:
        assert find_files(*files, [Condition("site", ["z"])], ["site"], 10) == []

    def test_limit(self, files: Any) -> None:
        rows = find_files(*files, [Condition("site", ["a", "b"])], [], 1)
        assert rows == [{"uri": "u/a1"}]

    def test_repeated_rows_are_one(self, files: Any) -> None:
        rows = find_files(*files, [Condition("site", ["c"])], ["site"], 10)
        assert rows == [{"uri": "u/c1", "site": "c"}]

    def test_values_are_bound(self, files: Any) -> None:
        rows = find_files(*files, [Condition("site", ["it's"])], ["site"], 10)
        assert rows == [{"uri": "u/q1", "site": "it's"}]
        assert find_files(*files, [Condition("site", ["' OR '1'='1"])], [], 10) == []


#
# INTERNAL
#
@pytest.fixture
def files(tmp_path: Path) -> Iterator[Any]:
    """A cursor and a catalog file with columns site, tag and uri."""
    conn = duckdb.connect()
    path = str(tmp_path / "k.parquet")
    write_sorted(conn.sql(
        "SELECT * FROM (VALUES ('a', 'p0', 'u/a1'), ('b', 'p1', 'u/b1'), "
        "('c', 'p0', 'u/c1'), ('c', 'p0', 'u/c1'), ('it''s', 'p0', 'u/q1')) t(site, tag, uri)"
    ), ["site", "tag", "uri"], path)
    yield conn.cursor(), path


def _write(path: str) -> str:
    """Write a stand-in file at a path from ``new_path``.

    Args:
        path: The path.

    Returns:
        The path.
    """
    Path(path).write_text("rows")
    return path


def _publish(files: CatalogFiles, name: str) -> str:
    """Write and publish a new file for a catalog.

    Args:
        files: The owner.
        name: Catalog name.

    Returns:
        The published path.
    """
    path = _write(files.new_path(name))
    files.publish(name, path)
    return path
