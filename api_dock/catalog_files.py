"""

Catalog Files for API Dock

Each catalog refresh writes one parquet file in this process's directory. A
file never changes after it is written. ``CatalogFiles`` owns the directory
and the files: it names new files, makes a file the current file of its
catalog, and counts the requests that read each file. A file is deleted when
it is no longer current and no request reads it. Nothing else creates or
deletes these files.

The statement helpers write, check and search one catalog file. None of them
knows about catalog specs or their messages.

License: BSD 3-Clause

"""

#
# IMPORTS
#
import os
import shutil
import tempfile
import threading
import weakref
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

from api_dock.database_backends import first_message_line


#
# CONSTANTS
#
PROCESS_DIRECTORY_PREFIX: str = "api_dock_catalogs_"

# Rows per parquet row group. The rows are sorted, so a file query skips the
# row groups that can't match; smaller groups skip more. On 1M sorted rows,
# a 50-value query took 2.2 ms with 20,000 and 3.8 ms with DuckDB's default
# (122,880). DuckDB rounds this up to a multiple of 2,048.
ROW_GROUP_SIZE: int = 20_000


#
# PUBLIC
#
@dataclass
class Condition:
    """One condition of a file query.

    Attributes:
        column: The catalog column.
        values: The row matches if its value is one of these.
    """

    column: str
    values: List[str]


class CatalogFiles:
    """The parquet files that hold this process's catalogs.

    All state changes happen under one lock, so a request that takes a file
    and a refresh that publishes one never see half a change.

    Attributes:
        directory: The process directory (one per owner, also when two
            processes share ``settings.catalogs.directory``).
    """

    def __init__(self, directory: Optional[str]) -> None:
        """Create the process directory.

        The directory is deleted when this object is garbage collected or the
        interpreter exits.

        Args:
            directory: Parent of the process directory, or None for the system
                temp directory.

        Raises:
            ValueError: If the directory can't be created.
        """
        try:
            self.directory: str = tempfile.mkdtemp(prefix=PROCESS_DIRECTORY_PREFIX, dir=directory)
        except OSError as error:
            where = directory or tempfile.gettempdir()
            raise ValueError(
                f"Catalog files in {where} can't be created: {first_message_line(error)}"
            ) from error
        weakref.finalize(self, shutil.rmtree, self.directory, True)
        self._lock = threading.Lock()
        self._numbers: Dict[str, int] = {}
        self._current: Dict[str, str] = {}
        self._readers: Dict[str, int] = {}
        self._closed = False

    def new_path(self, name: str) -> str:
        """A path for a catalog's next file: ``<name>.<n>.parquet``.

        Args:
            name: Catalog name.

        Returns:
            A path in the process directory that no other file uses.
        """
        with self._lock:
            number = self._numbers.get(name, 0) + 1
            self._numbers[name] = number
        return os.path.join(self.directory, f"{name}.{number}.parquet")

    def publish(self, name: str, path: str) -> None:
        """Make a written file the catalog's current file.

        The previous current file is deleted now if no request reads it, or
        else when its last reader releases it.

        Args:
            name: Catalog name.
            path: A complete file from ``new_path``.
        """
        with self._lock:
            previous = self._current.get(name)
            self._current[name] = path
            if previous is not None:
                self._delete_if_unused(previous)

    def discard(self, path: str) -> None:
        """Delete a new file that will not be published (a failed refresh).

        Args:
            path: A file from ``new_path``; it may not exist.
        """
        _remove(path)

    def take(self, name: str) -> Optional[str]:
        """The catalog's current file, counted as read until ``release``.

        Args:
            name: Catalog name.

        Returns:
            The path, or None if the catalog has no file yet or this object
            is closed.
        """
        with self._lock:
            if self._closed:
                return None
            path = self._current.get(name)
            if path is not None:
                self._readers[path] = self._readers.get(path, 0) + 1
            return path

    def release(self, path: str) -> None:
        """End one read of a file from ``take``.

        Args:
            path: The file.
        """
        with self._lock:
            self._readers[path] -= 1
            if self._readers[path] == 0:
                del self._readers[path]
                self._delete_if_unused(path)

    def close(self) -> None:
        """Stop new reads and delete every file no request reads.

        A file a request still reads is deleted when it is released. Safe to
        call more than once.
        """
        with self._lock:
            self._closed = True
            paths = list(self._current.values())
            self._current.clear()
            for path in paths:
                self._delete_if_unused(path)

    def _delete_if_unused(self, path: str) -> None:
        """Delete a file that is not current and has no reader (lock held).

        Args:
            path: The file.
        """
        if path not in self._readers and path not in self._current.values():
            _remove(path)


def open_connection(statements: List[str]) -> Any:
    """Open the in-memory DuckDB connection that reads catalog files.

    It reads only local files, so it needs no storage credentials.

    Args:
        statements: ``settings.duckdb`` statements.

    Returns:
        The connection.

    Raises:
        ValueError: If a statement fails.
    """
    import duckdb

    conn = duckdb.connect()
    try:
        for statement in statements:
            conn.execute(statement)
    except Exception as error:
        conn.close()
        raise ValueError(
            f"Catalog connection can't be opened: {first_message_line(error)}"
        ) from error
    return conn


def column_types(relation: Any) -> Dict[str, str]:
    """The columns of a query result and their DuckDB type names.

    Args:
        relation: A DuckDB relation.

    Returns:
        Column name -> type name (e.g. "VARCHAR", "INTEGER").
    """
    return {name: str(kind) for name, kind in zip(relation.columns, relation.types)}


def write_sorted(relation: Any, columns: List[str], path: str) -> None:
    """Write some columns of a query result to a parquet file, sorted by them.

    Args:
        relation: A DuckDB relation.
        columns: The columns to keep and sort by, in order.
        path: The parquet file to write.
    """
    names = _column_list(columns)
    relation.select(names).order(names).write_parquet(path, row_group_size=ROW_GROUP_SIZE)


def iter_rows(cursor: Any, path: str, columns: List[str],
              batch_size: int) -> Iterator[Dict[str, Any]]:
    """Read a catalog file's rows, one batch at a time.

    Args:
        cursor: A DuckDB cursor.
        path: The parquet file.
        columns: The columns to read.
        batch_size: Rows read from DuckDB at a time.

    Yields:
        One dict per row.
    """
    cursor.execute(f"SELECT {_column_list(columns)} FROM {_read(path)}")
    while True:
        batch = cursor.fetchmany(batch_size)
        if not batch:
            return
        for row in batch:
            yield dict(zip(columns, row))


def first_duplicate(cursor: Any, path: str, key: List[str]) -> Optional[Tuple[Any, ...]]:
    """The first key values that two rows of a catalog file share.

    Args:
        cursor: A DuckDB cursor.
        path: The parquet file.
        key: The key columns.

    Returns:
        The repeated key values, or None if every row's key is unique.
    """
    row = cursor.execute(
        f"SELECT {_column_list(key)} FROM {_read(path)} GROUP BY ALL HAVING count(*) > 1 LIMIT 1"
    ).fetchone()
    return None if row is None else tuple(row)


def count_rows(cursor: Any, path: str) -> int:
    """The number of rows in a catalog file.

    Args:
        cursor: A DuckDB cursor.
        path: The parquet file.

    Returns:
        The row count.
    """
    return cursor.execute(f"SELECT count(*) FROM {_read(path)}").fetchone()[0]


def find_files(cursor: Any, path: str, conditions: List[Condition], columns: List[str],
               limit: int) -> List[Dict[str, Any]]:
    """The distinct files (and some column values) of the rows that match.

    Every value is bound, not written into the SQL.

    Args:
        cursor: A DuckDB cursor.
        path: The catalog file.
        conditions: Every one must hold for a row to match.
        columns: Columns to return with ``uri``.
        limit: The most rows to return.

    Returns:
        One dict per distinct (``uri``, columns), sorted by ``uri``.
    """
    names = ["uri"] + list(columns)
    where = " AND ".join(_condition_sql(condition) for condition in conditions)
    values = [value for condition in conditions for value in condition.values]
    result = cursor.execute(
        f"SELECT DISTINCT {_column_list(names)} FROM {_read(path)} "
        f"WHERE {where} ORDER BY {_quoted('uri')} LIMIT {int(limit)}",
        values,
    )
    return [dict(zip(names, row)) for row in result.fetchall()]


#
# INTERNAL
#
def _remove(path: str) -> None:
    """Delete a file if it exists.

    Args:
        path: The file.
    """
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def _condition_sql(condition: Condition) -> str:
    """SQL for one condition, with a ``?`` for each value.

    Args:
        condition: The condition.

    Returns:
        SQL text for a WHERE clause.
    """
    column = _quoted(condition.column)
    if len(condition.values) == 1:
        return f"{column} = ?"
    return f"{column} IN ({', '.join('?' for _ in condition.values)})"


def _quoted(name: str) -> str:
    """An SQL identifier in double quotes.

    Args:
        name: A column name.

    Returns:
        The quoted identifier.
    """
    return '"' + name.replace('"', '""') + '"'


def _column_list(columns: List[str]) -> str:
    """Quoted column names, separated by commas.

    Args:
        columns: Column names.

    Returns:
        SQL text for a select list.
    """
    return ", ".join(_quoted(column) for column in columns)


def _read(path: str) -> str:
    """SQL that reads a parquet file: ``read_parquet('<path>')``.

    api_dock makes catalog file paths itself, so writing one into SQL is safe.

    Args:
        path: A file path.

    Returns:
        The table function call, with each ``'`` in the path doubled.
    """
    return "read_parquet('" + path.replace("'", "''") + "')"
