"""

Catalogs for API Dock

A catalog is a local copy of an SQL query result. api_dock keeps it as a
parquet file on the server's disk, and refreshes it at startup, on its
``refresh`` timer, and when an admin asks. Each row names one file in its
``uri`` column. Catalogs are defined under ``catalogs:`` in
``databases/config.yaml``:

    catalogs:
      site_files:
        sql: SELECT site_id, model, uri FROM [[file_index]]
        columns: [site_id, model]
        key: [site_id, model]
        allow: ["s3://bucket/files/"]
        refresh: 1d

``columns`` are the columns a request can match on; they are stored with
``uri``. Every column holds text, and every ``uri`` names one parquet file.
``key`` (optional) names columns whose values must be unique; a file-from
table must match on every ``key`` column.

A refresh writes the query result, sorted by ``columns``, to a new parquet
file (on a backend connection, which holds one ``max_concurrent_queries``
slot). It checks every row of the new file on the store's in-memory
connection (no slot), then makes the new file the catalog's current file. A
refused or failed refresh deletes its new file and keeps the current one.

License: BSD 3-Clause

"""

#
# IMPORTS
#
import logging
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Dict, FrozenSet, Iterable, Iterator, List, Optional, Set, Tuple

from api_dock import catalog_files
from api_dock.catalog_files import CatalogFiles, Condition
from api_dock.database_backends import first_message_line
from api_dock.database_config import (
    DATABASE_SCHEMA_KEY,
    IDENTIFIER_PATTERN,
    TABLE_MAX_FILES_KEY,
    TABLE_PARAMS_KEY,
    TABLE_VALUES_KEY,
)
from api_dock.lookups import (
    ALLOW_KEY,
    LOOKUP_NAME_PATTERN,
    LookupContext,
    LookupFailure,
    LookupSpec,
    lookup_backend,
    lookup_query,
    next_refresh_time,
    parse_lookup_entry,
    REMOTE_KEY,
    SQL_KEY,
    uri_problem,
    URL_KEY,
)
from api_dock.sql_builder import route_tables, SELF_PARAM_PREFIX, VARIABLE_PATTERN
from api_dock.storage_auth import GLOB_CHARACTERS
from api_dock.types import FileFromSpec, TableReference


#
# CONSTANTS
#
CATALOGS_KEY: str = "catalogs"
COLUMNS_KEY: str = "columns"
UNIQUE_KEY: str = "key"
URI_COLUMN: str = "uri"
DIRECTORY_KEY: str = "directory"

# Request params that come from the database itself, not from the request.
DATABASE_PARAMS: FrozenSet[str] = frozenset(
    f"{SELF_PARAM_PREFIX}{name}" for name in ("schema", "name", "version")
)

# Keys that make a table something other than a file-from table.
OTHER_SOURCE_KEYS: Tuple[str, ...] = ("uri", "path", "table")

# Rows read from a new catalog file at a time during the row checks.
CHECK_BATCH_SIZE: int = 10_000

# A catalog that has never loaded is retried this soon after a failed attempt
# (or after its ``refresh``, if shorter): its routes answer 503 until it loads.
NEVER_LOADED_RETRY_SECONDS: float = 300.0

# The glob characters as text for messages: "*, ?, [ or {".
GLOB_CHARACTERS_TEXT: str = ", ".join(GLOB_CHARACTERS[:-1]) + " or " + GLOB_CHARACTERS[-1]

TEXT_TYPE: str = "VARCHAR"

# DuckDB threads for a catalog refresh, whatever ``settings.duckdb`` sets. The
# sorted write's peak memory grows with threads (1M rows on Linux: ~890 MB with
# 12 threads, ~220 MB with 1), and every worker process refreshes at about the
# same time, so the peaks add up. One thread is slower (0.32 s vs 0.12 s) but
# runs in the background and leaves the other cores to requests.
REFRESH_THREADS: int = 1

# A file-from table reads its files with read_parquet, so a row's ``uri`` must
# name a parquet file. Another format would pass every refresh check and then
# fail every request that reads it.
PARQUET_SUFFIX: str = ".parquet"

logger = logging.getLogger(__name__)


#
# PUBLIC
#
@dataclass(frozen=True)
class CatalogSpec:
    """A parsed catalog definition.

    Attributes:
        name: Catalog name.
        columns: Columns stored with ``uri`` (the columns requests match on).
        key: Columns whose values must be unique, or None when not set.
        query: The source part: ``sql``, ``refresh``, ``required``,
            ``allow`` and the defining file.
    """

    name: str
    columns: List[str]
    key: Optional[List[str]]
    query: LookupSpec


@dataclass
class CatalogResult:
    """The latest refresh state of one catalog.

    Attributes:
        row_count: Rows in the loaded table, or None until the first success
            (0 means it succeeded with no rows).
        fetched_at: Epoch seconds of the last success, or None.
        attempted_at: Epoch seconds of the last attempt, or None.
        error: Message from the last failed attempt (cleared on success).
    """

    row_count: Optional[int] = None
    fetched_at: Optional[float] = None
    attempted_at: Optional[float] = None
    error: Optional[str] = None


class FileFromError(Exception):
    """A request's file-from table can't be read; the request gets this answer.

    Attributes:
        status_code: HTTP status for the response.
        message: Error message for the response.
    """

    def __init__(self, status_code: int, message: str) -> None:
        """Keep the answer.

        Args:
            status_code: HTTP status for the response.
            message: Error message for the response.
        """
        super().__init__(message)
        self.status_code = status_code
        self.message = message


class CatalogReader:
    """One request's view of the catalogs.

    The first time the request reads a catalog, the reader takes the
    catalog's current file and keeps it until the request ends. So every
    file-from table of the request reads the same refresh of each catalog.
    The SQL builder resolves each table name once per request.
    """

    def __init__(self, specs: Dict[str, CatalogSpec], files: Optional[CatalogFiles],
                 cursor: Any) -> None:
        """Keep the specs, the files and the cursor.

        Args:
            specs: Catalog name -> spec.
            files: The store's files, or None when they are not open (every
                table then gives 503).
            cursor: A cursor on the store's in-memory connection, or None
                with no files.
        """
        self._specs = specs
        self._files = files
        self._cursor = cursor
        self._taken: Dict[str, str] = {}

    def resolve(self, reference: TableReference,
                request_values: Dict[str, List[str]]) -> TableReference:
        """Find the files a file-from table reads for this request.

        Args:
            reference: A file-from table.
            request_values: Param name -> the request's values (also ``self.*``).

        Returns:
            A copy of the table with ``files`` set (``uri`` stays "").

        Raises:
            FileFromError: 400 for a missing param or too many values or
                files, 404 when no file matches, 500 for two files with the
                same values (checked before too many files), 503 when the
                catalog has not loaded.
        """
        file_from = reference.file_from
        spec = self._specs[file_from.catalog]
        conditions = table_conditions(file_from, spec, request_values)
        path = self._take(spec.name)
        if path is None:
            logger.warning("Catalog '%s' has not loaded: table '%s' can't be read",
                           spec.name, reference.sql_name)
            raise FileFromError(503, "Database unavailable")
        columns = list(file_from.params)
        rows = catalog_files.find_files(
            self._cursor, path, conditions, columns, file_from.limit + 1
        )
        if not rows:
            raise FileFromError(404, "Not found")
        # A catalog fault comes before a client fault: one value can match many
        # files only when the table leaves out a column it should match on. The
        # check sees only the first max_files + 1 rows, so a request that asks
        # for too many files may get the 400 below before this 500.
        _check_one_file_per_values(spec.name, reference.sql_name, columns, rows)
        if len(rows) > file_from.limit:
            raise FileFromError(400, f"Too many files: at most {file_from.limit}")
        return replace(reference, files=sorted({row[URI_COLUMN] for row in rows}))

    def release(self) -> None:
        """Release every file this reader took (the request has ended)."""
        taken, self._taken = self._taken, {}
        for path in taken.values():
            self._files.release(path)

    def _take(self, name: str) -> Optional[str]:
        """The catalog file this request reads, taken on first use.

        Args:
            name: Catalog name.

        Returns:
            The path, or None if the catalog has not loaded or the files are
            closed.
        """
        if name not in self._taken and self._files is not None:
            path = self._files.take(name)
            if path is not None:
                self._taken[name] = path
        return self._taken.get(name)


class CatalogStore:
    """Catalog definitions, their files and their refresh state.

    Specs never change after the store is built. The store refreshes one
    thing at a time: a ``run`` asked for while one runs returns at once with
    ``skipped: true``.

    Attributes:
        specs: Catalog name -> spec.
        results: Catalog name -> latest refresh state.
        files: The catalog files, or None when no catalog is defined, they
            were not opened, or the store is closed.
        connection: The in-memory DuckDB connection that checks and reads
            catalog files (with the ``settings.duckdb`` statements), or None
            when the files were not opened or the store is closed and no
            request reads them.
    """

    def __init__(self, specs: Dict[str, CatalogSpec], context: LookupContext,
                 directory: Optional[str] = None, open_files: bool = True) -> None:
        """Build the store and open the catalog files if any catalog is defined.

        Args:
            specs: Catalog name -> spec.
            context: Run context (its backend runs the catalog queries).
            directory: ``settings.catalogs.directory``, or None.
            open_files: Whether to open the connection and make the process
                directory.

        Raises:
            ValueError: If a ``settings.duckdb`` statement fails or the
                process directory can't be made.
        """
        self.specs = dict(specs)
        self.context = context
        self.results: Dict[str, CatalogResult] = {name: CatalogResult() for name in specs}
        self.files: Optional[CatalogFiles] = None
        self.connection: Any = None
        if open_files and specs:
            self.connection = catalog_files.open_connection(lookup_backend(context).statements)
            self.files = CatalogFiles(directory)
        self._lock = threading.Lock()
        self._refresh_ended = threading.Condition(self._lock)
        self._refreshing = False
        # Readers each hold a cursor on ``connection``; closing the connection
        # breaks its cursors, so it closes when the last reader of a closed
        # store ends.
        self._open_readers = 0

    def due(self, now: Optional[float] = None) -> List[str]:
        """Catalogs that should refresh now.

        Args:
            now: Current epoch seconds (default: time.time()).

        Returns:
            Names of due catalogs (none when the files are not open).
        """
        now = time.time() if now is None else now
        return [name for name, when in self._next_runs().items()
                if when is not None and now >= when]

    def seconds_until_due(self, now: Optional[float] = None) -> Optional[float]:
        """Seconds until the next catalog is due.

        Args:
            now: Current epoch seconds (default: time.time()).

        Returns:
            Seconds (0 if one is due now), or None if none will come due.
        """
        now = time.time() if now is None else now
        times = [when for when in self._next_runs().values() if when is not None]
        return max(0.0, min(times) - now) if times else None

    def run(self, names: Optional[List[str]] = None) -> Dict[str, Any]:
        """Refresh catalogs. Each one that fails keeps its current file.

        Args:
            names: Catalogs to refresh (default: all).

        Returns:
            Report: ``{"refreshed": [...], "failed": {name: message}, "skipped": bool}``.

        Raises:
            ValueError: If a name isn't a defined catalog.
        """
        targets = list(self.specs) if names is None else list(names)
        unknown = [name for name in targets if name not in self.specs]
        if unknown:
            raise ValueError(f"Unknown catalog(s): {', '.join(unknown)}")
        report: Dict[str, Any] = {"refreshed": [], "failed": {}, "skipped": False}
        with self._lock:
            if self._refreshing:
                report["skipped"] = True
                return report
            self._refreshing = True
        try:
            for name in targets:
                self._refresh_one(name, report)
            return report
        finally:
            with self._lock:
                self._refreshing = False
                self._refresh_ended.notify_all()

    def close(self) -> None:
        """Wait for a running refresh to end, then close the catalog files.

        After this, refreshes fail and every new read of a catalog answers
        503. A file that a request still reads is deleted when the request
        ends, and the connection closes then too. Safe to call more than once.
        """
        with self._lock:
            self._refresh_ended.wait_for(lambda: not self._refreshing)
            files, self.files = self.files, None
            self._close_connection_if_unused()
        if files is not None:
            files.close()

    def status(self) -> List[Dict[str, Any]]:
        """Describe every catalog (for the status endpoint and CLI).

        Returns:
            One dict per catalog: name, source, columns, key, rows,
            fetched_at, attempted_at, next_refresh and error.
        """
        next_runs = self._next_runs()
        return [{
            "name": name,
            "source": spec.query.source,
            "columns": list(spec.columns),
            "key": None if spec.key is None else list(spec.key),
            "rows": self.results[name].row_count,
            "fetched_at": self.results[name].fetched_at,
            "attempted_at": self.results[name].attempted_at,
            "next_refresh": next_runs.get(name),
            "error": self.results[name].error,
        } for name, spec in self.specs.items()]

    @contextmanager
    def reader(self) -> Iterator[CatalogReader]:
        """A reader for one request.

        On exit the reader releases the files it took and its cursor closes.

        Yields:
            The reader (with no files, every table it resolves gives 503).
        """
        with self._lock:
            files = self.files
            if files is not None:
                cursor = self.connection.cursor()
                self._open_readers += 1
        if files is None:
            yield CatalogReader(self.specs, None, None)
            return
        reader = CatalogReader(self.specs, files, cursor)
        try:
            yield reader
        finally:
            reader.release()
            cursor.close()
            with self._lock:
                self._open_readers -= 1
                self._close_connection_if_unused()

    def _close_connection_if_unused(self) -> None:
        """Close the connection if the store is closed and no reader uses it (lock held)."""
        if self.files is None and self._open_readers == 0 and self.connection is not None:
            self.connection.close()
            self.connection = None

    def _refresh_one(self, name: str, report: Dict[str, Any]) -> None:
        """Refresh one catalog and record the outcome.

        Args:
            name: Catalog name.
            report: The run report (changed in place).
        """
        now = time.time()
        files = self.files
        try:
            if files is None:
                raise LookupFailure("the catalog files are closed")
            path = files.new_path(name)
            try:
                _write_file(self.specs[name], self.context, path)
                result = self._check_file(self.specs[name], path, now)
            except BaseException:
                files.discard(path)
                raise
            files.publish(name, path)
        except Exception as error:
            message = first_message_line(error)[:500]
            report["failed"][name] = message
            logger.warning("Catalog '%s' failed: %s", name, message)
            with self._lock:
                self.results[name].attempted_at = now
                self.results[name].error = message
            return
        with self._lock:
            self.results[name] = result
        report["refreshed"].append(name)

    def _check_file(self, spec: CatalogSpec, path: str, now: float) -> CatalogResult:
        """Check every row of a new catalog file, and its ``key``.

        Args:
            spec: The catalog.
            path: The new file.
            now: Epoch seconds the refresh started.

        Returns:
            The new result.

        Raises:
            LookupFailure: If a row is refused or two rows share a key.
        """
        cursor = self.connection.cursor()
        try:
            check_rows(spec, catalog_files.iter_rows(
                cursor, path, spec.columns + [URI_COLUMN], CHECK_BATCH_SIZE
            ))
            if spec.key:
                repeated = catalog_files.first_duplicate(cursor, path, spec.key)
                if repeated is not None:
                    raise LookupFailure(f"catalog '{spec.name}': two rows have the same key "
                                        f"({_row_label(spec.key, repeated)})")
            row_count = catalog_files.count_rows(cursor, path)
        finally:
            cursor.close()
        return CatalogResult(row_count=row_count, fetched_at=now, attempted_at=now)

    def _next_runs(self) -> Dict[str, Optional[float]]:
        """When each catalog is due next.

        Returns:
            Catalog name -> epoch seconds (0 if never attempted), or None if it
            will not come due. Empty when the files are not open.
        """
        if self.files is None:
            return {}
        return {name: _next_run(spec, self.results[name]) for name, spec in self.specs.items()}


def check_rows(spec: CatalogSpec, rows: Iterable[Dict[str, Any]]) -> None:
    """Check every row of a catalog: its values and its ``uri``.

    Args:
        spec: The catalog.
        rows: Rows with the catalog's columns and ``uri``; read once.

    Raises:
        LookupFailure: For the first refused value or ``uri``.
    """
    for row in rows:
        for column in spec.columns:
            _check_text(spec, column, row[column])
        _check_uri(spec, row)


def table_conditions(file_from: FileFromSpec, spec: CatalogSpec,
                     request_values: Dict[str, List[str]]) -> List[Condition]:
    """The conditions a catalog row must meet for a file-from table.

    Args:
        file_from: The table's settings.
        spec: Its catalog.
        request_values: Param name -> the request's values.

    Returns:
        One condition per ``values`` and ``params`` entry.

    Raises:
        FileFromError: 400 if a param is missing or has more than
            ``max_files`` values.
    """
    conditions = [Condition(column, [value]) for column, value in file_from.values.items()]
    for column, param in file_from.params.items():
        values = request_values.get(param) or []
        if not values:
            raise FileFromError(400, f"Required parameter '{param}' is missing")
        if len(values) > file_from.limit:
            raise FileFromError(
                400, f"Too many values for '{param}': at most {file_from.limit}"
            )
        conditions.append(Condition(column, list(values)))
    return conditions


def is_match_value(value: Any) -> bool:
    """Whether a value can be stored in a catalog and matched by a request.

    Values are only compared as bound parameters, so any visible character is
    safe. The space is the one printable character that is also whitespace, so
    this refuses all whitespace, control and zero-width characters.

    Args:
        value: A text value, or one item of a list value.

    Returns:
        True for a non-empty string of visible characters with no space.
    """
    return isinstance(value, str) and value != "" and value.isprintable() and " " not in value


def parse_catalogs(raw: Any, source: str) -> Dict[str, CatalogSpec]:
    """Parse and check a ``catalogs`` mapping.

    Args:
        raw: The ``catalogs`` value from ``databases/config.yaml`` (or None).
        source: The file it came from (for messages).

    Returns:
        Catalog name -> CatalogSpec.

    Raises:
        ValueError: If the mapping or an entry is invalid.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"'{CATALOGS_KEY}' in {source} must be a mapping of name -> catalog")
    specs: Dict[str, CatalogSpec] = {}
    for name, entry in raw.items():
        label = f"{source}: catalog '{name}'"
        if not isinstance(name, str) or not LOOKUP_NAME_PATTERN.match(name):
            raise ValueError(f"{label}: names must be letters, digits and underscores")
        _check_case(name, specs, label)
        if not isinstance(entry, dict):
            raise ValueError(f"{label} must be a mapping")
        specs[name] = _parse_catalog(name, entry, source, label)
    return specs


def load_catalog_specs(config_dir: Optional[str] = None) -> Dict[str, CatalogSpec]:
    """Read the catalogs from ``databases/config.yaml``.

    Args:
        config_dir: Base config directory. If None, uses default.

    Returns:
        Catalog name -> CatalogSpec.

    Raises:
        ValueError: If a catalog is invalid.
    """
    from api_dock.config import DEFAULT_CONFIG_DIR, load_static_remote_config
    from api_dock.database_config import (
        DATABASES_DIR,
        load_static_shared_config,
        SHARED_CONFIG_FILE,
    )

    config_dir = DEFAULT_CONFIG_DIR if config_dir is None else config_dir
    if CATALOGS_KEY in load_static_remote_config(config_dir):
        logger.warning("'%s' in remotes/config.yaml is not read; catalogs go in "
                       "databases/config.yaml", CATALOGS_KEY)
    shared_path = os.path.join(config_dir, DATABASES_DIR, SHARED_CONFIG_FILE)
    return parse_catalogs(load_static_shared_config(config_dir).get(CATALOGS_KEY), shared_path)


def parse_catalog_settings(raw: Any) -> Optional[str]:
    """Parse ``settings.catalogs``.

    Args:
        raw: The ``settings.catalogs`` mapping, or None.

    Returns:
        The ``directory`` for the catalog files, or None for the system
        temp directory.

    Raises:
        ValueError: If the value is not a mapping, has an unknown key, or its
            ``directory`` is not a non-empty string.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"settings.{CATALOGS_KEY} must be a mapping")
    unknown = sorted(str(key) for key in set(raw) - {DIRECTORY_KEY})
    if unknown:
        raise ValueError(f"settings.{CATALOGS_KEY}: unknown key(s) {', '.join(unknown)}")
    directory = raw.get(DIRECTORY_KEY)
    if directory is None:
        return None
    if not isinstance(directory, str) or not directory.strip():
        raise ValueError(f"settings.{CATALOGS_KEY}.{DIRECTORY_KEY} must be a non-empty path")
    return directory


def check_unique_names(lookup_specs: Dict[str, LookupSpec],
                       catalog_specs: Dict[str, CatalogSpec]) -> None:
    """Refuse a name used by both a lookup and a catalog.

    Args:
        lookup_specs: Lookup name -> spec.
        catalog_specs: Catalog name -> spec.

    Raises:
        ValueError: If a name is defined as both.
    """
    for name in sorted(set(lookup_specs) & set(catalog_specs)):
        raise ValueError(
            f"'{name}' is defined as both a lookup ({lookup_specs[name].source}) "
            f"and a catalog ({catalog_specs[name].query.source})"
        )


def check_file_from_route(route_config: Dict[str, Any], database_config: Dict[str, Any],
                          shared_config: Optional[Dict[str, Any]],
                          schema_groups: Optional[Dict[str, List[str]]],
                          catalog_specs: Dict[str, CatalogSpec], versioned: bool) -> None:
    """Check every file-from table a route can read (a startup check).

    Args:
        route_config: The route, merged with the top-level ``query_params``.
        database_config: The version database configuration.
        shared_config: The shared ``database`` mapping, or None.
        schema_groups: The shared ``schema_groups`` mapping, or None.
        catalog_specs: Catalog name -> spec.
        versioned: Whether the database is versioned.

    Raises:
        ValueError: If a table's settings are wrong, or the route does not
            supply a param the table needs.
    """
    supplied, with_default = _route_params(route_config)
    checked: Set[str] = set()
    for table in route_tables(route_config, database_config, shared_config, schema_groups):
        if not table.is_file_from or table.sql_name in checked:
            continue
        checked.add(table.sql_name)
        try:
            spec = _file_from_catalog(table, catalog_specs)
            _check_conditions(table.file_from, spec)
            _check_key_matched(table.file_from, spec)
            _check_params(table.file_from, database_config, versioned)
            _check_max_files(table.file_from)
            _check_supplied(table.file_from, supplied, with_default)
        except ValueError as error:
            raise ValueError(f"table '{table.sql_name}': {error}") from error


def file_from_label(file_from: FileFromSpec) -> str:
    """A file-from table as text, for ``api-dock describe``.

    Args:
        file_from: The table's settings.

    Returns:
        Text like ``<files from k where model=a, site_id=<site>>``: fixed
        values as text, params in angle brackets.
    """
    conditions = [f"{column}={value}" for column, value in file_from.values.items()]
    conditions += [f"{column}=<{param}>" for column, param in file_from.params.items()]
    return f"<files from {file_from.catalog} where {', '.join(conditions)}>"


def describe_files(reference: TableReference,
                   request_values: Dict[str, List[str]]) -> TableReference:
    """A stand-in for ``CatalogReader.resolve`` that reads no catalog (for describe).

    Args:
        reference: A file-from table.
        request_values: Ignored.

    Returns:
        The table with its label (see file_from_label) as its one file.
    """
    return replace(reference, files=[file_from_label(reference.file_from)])


#
# INTERNAL
#
def _route_params(route_config: Dict[str, Any]) -> Tuple[Set[str], Set[str]]:
    """The params a route supplies: its path variables and declared query params.

    Args:
        route_config: The route, merged with the top-level ``query_params``.

    Returns:
        (params the route supplies, declared query params that have a ``default``).
    """
    supplied = set(VARIABLE_PATTERN.findall(str(route_config.get("route") or "")))
    with_default: Set[str] = set()
    for item in route_config.get("query_params") or []:
        if isinstance(item, dict) and len(item) == 1:
            name, settings = next(iter(item.items()))
            supplied.add(name)
            if isinstance(settings, dict) and "default" in settings:
                with_default.add(name)
    return supplied, with_default


def _file_from_catalog(table: TableReference,
                       catalog_specs: Dict[str, CatalogSpec]) -> CatalogSpec:
    """The catalog a file-from table names.

    Args:
        table: A file-from table.
        catalog_specs: Catalog name -> spec.

    Returns:
        The catalog's spec.

    Raises:
        ValueError: If it names no catalog, or the table also has a ``uri``,
            ``path`` or ``table``.
    """
    catalog = table.file_from.catalog
    if not isinstance(catalog, str) or catalog not in catalog_specs:
        raise ValueError(f"file_from must name a catalog, got {catalog!r}")
    others = [key for key in OTHER_SOURCE_KEYS if key in table.metadata]
    if others:
        raise ValueError(f"file_from can't be used with {', '.join(repr(k) for k in others)}")
    return catalog_specs[catalog]


def _check_conditions(file_from: FileFromSpec, spec: CatalogSpec) -> None:
    """Check a file-from table's ``values`` and ``params`` columns.

    Args:
        file_from: The table's settings.
        spec: Its catalog.

    Raises:
        ValueError: If a setting is not a mapping, there is no condition, a
            column is unknown or named twice, or a fixed value fails the
            value check.
    """
    for key, value in ((TABLE_VALUES_KEY, file_from.values), (TABLE_PARAMS_KEY, file_from.params)):
        if not isinstance(value, dict):
            raise ValueError(f"'{key}' must be a mapping of column to value")
    if not file_from.values and not file_from.params:
        raise ValueError("needs at least one condition in 'values' or 'params'")
    for column in list(file_from.values) + list(file_from.params):
        if column not in spec.columns:
            raise ValueError(f"catalog '{spec.name}' has no column '{column}'")
    for column in file_from.values:
        if column in file_from.params:
            raise ValueError(f"column '{column}' is in both 'values' and 'params'")
        if not is_match_value(file_from.values[column]):
            raise ValueError(
                f"value for '{column}' must be text with no spaces, "
                f"got {file_from.values[column]!r}"
            )


def _check_key_matched(file_from: FileFromSpec, spec: CatalogSpec) -> None:
    """Refuse a file-from table that does not match on every ``key`` column.

    A table that matches the whole key reads at most one file per set of
    values. Without this check, a missing key column shows only on a request
    (as a 500).

    Args:
        file_from: The table's settings.
        spec: Its catalog.

    Raises:
        ValueError: If a ``key`` column is in neither ``values`` nor ``params``.
    """
    if spec.key is None:
        return
    missing = [column for column in spec.key
               if column not in file_from.values and column not in file_from.params]
    if missing:
        raise ValueError(
            f"catalog '{spec.name}' has key [{', '.join(spec.key)}]; the table must match "
            f"every key column in 'values' or 'params', and does not match "
            f"{', '.join(repr(column) for column in missing)}"
        )


def _check_params(file_from: FileFromSpec, database_config: Dict[str, Any],
                  versioned: bool) -> None:
    """Check the param names of a file-from table's ``params``.

    Args:
        file_from: The table's settings.
        database_config: The version database configuration (its ``schema``).
        versioned: Whether the database is versioned.

    Raises:
        ValueError: If a param is not a plain name or ``self.*``, or a
            ``self.*`` param has no value for this database.
    """
    for column, param in file_from.params.items():
        plain = isinstance(param, str) and IDENTIFIER_PATTERN.match(param)
        if not plain and param not in DATABASE_PARAMS:
            raise ValueError(
                f"param for '{column}' must be a param name or one of "
                f"{', '.join(sorted(DATABASE_PARAMS))}, got {param!r}"
            )
    params = set(file_from.params.values())
    if f"{SELF_PARAM_PREFIX}version" in params and not versioned:
        raise ValueError(f"{SELF_PARAM_PREFIX}version needs a versioned database")
    if f"{SELF_PARAM_PREFIX}schema" in params and not database_config.get(DATABASE_SCHEMA_KEY):
        raise ValueError(f"{SELF_PARAM_PREFIX}schema needs a database with a 'schema'")


def _check_max_files(file_from: FileFromSpec) -> None:
    """Check a file-from table's ``max_files``.

    Args:
        file_from: The table's settings.

    Raises:
        ValueError: If it is written and is not a positive integer, or the
            table has no ``params`` (a table with only ``values`` reads one file).
    """
    max_files = file_from.max_files
    if max_files is None:
        return
    if isinstance(max_files, bool) or not isinstance(max_files, int) or max_files < 1:
        raise ValueError(f"{TABLE_MAX_FILES_KEY} must be a positive integer, got {max_files!r}")
    if not file_from.params:
        raise ValueError(
            f"{TABLE_MAX_FILES_KEY} has no effect with no 'params' "
            "(a table with only 'values' reads one file)"
        )


def _check_supplied(file_from: FileFromSpec, supplied: Set[str], with_default: Set[str]) -> None:
    """Check that the route supplies every param of a file-from table.

    Args:
        file_from: The table's settings.
        supplied: The route's path variables and declared query params.
        with_default: Declared query params that have a ``default``.

    Raises:
        ValueError: If a param is not supplied, or has a default (a default
            does not supply a file-from value).
    """
    for column, param in file_from.params.items():
        if param in DATABASE_PARAMS:
            continue
        if param not in supplied:
            raise ValueError(
                f"the route does not supply param '{param}' (a path variable or a query param)"
            )
        if param in with_default:
            raise ValueError(
                f"param '{param}' has a default, but file-from tables read only values the "
                f"request sends; use 'values: {{{column}: ...}}' for a fixed value, "
                "or remove the default"
            )


def _check_one_file_per_values(catalog: str, table: str, columns: List[str],
                               rows: List[Dict[str, Any]]) -> None:
    """Refuse two different files for the same ``params`` values.

    With no ``params`` columns, any two different files are refused.

    Args:
        catalog: Catalog name (for the warning).
        table: Table name in SQL (for the warning).
        columns: The table's ``params`` columns.
        rows: Distinct (``uri``, columns) rows of the file query.

    Raises:
        FileFromError: 500 "Catalog error", after a warning that names the
            catalog, the table and the values.
    """
    files: Dict[Tuple[Any, ...], Set[str]] = {}
    for row in rows:
        values = tuple(row[column] for column in columns)
        files.setdefault(values, set()).add(row[URI_COLUMN])
        if len(files[values]) > 1:
            logger.warning(
                "Catalog '%s', table '%s': two files for the same values (%s): %s",
                catalog, table, _row_label(columns, values) or "no params",
                ", ".join(sorted(files[values])),
            )
            raise FileFromError(500, "Catalog error")


def _write_file(spec: CatalogSpec, context: LookupContext, path: str) -> None:
    """Run a catalog's SQL and write its columns and ``uri`` to a new file.

    The connection runs with REFRESH_THREADS threads. It is a new connection,
    so request queries keep their threads. The connection, and its query
    slot, are released when this returns.

    Args:
        spec: The catalog.
        context: Run context.
        path: The new file.

    Raises:
        LookupFailure: If a column is missing or has a refused type.
    """
    sql, values, tables = lookup_query(spec.query, context)
    with lookup_backend(context).connection(tables) as conn:
        conn.execute(f"SET threads = {REFRESH_THREADS}")
        relation = conn.sql(sql, params=values)
        _check_types(spec, catalog_files.column_types(relation))
        catalog_files.write_sorted(relation, spec.columns + [URI_COLUMN], path)


def _check_types(spec: CatalogSpec, types: Dict[str, str]) -> None:
    """Refuse a missing column or a column whose type is not stored.

    Args:
        spec: The catalog.
        types: Column name -> DuckDB type name of the query result.

    Raises:
        LookupFailure: If a column is missing or has another type.
    """
    for column in spec.columns + [URI_COLUMN]:
        if column not in types:
            raise LookupFailure(f"catalog '{spec.name}' has no column '{column}'")
        if types[column] != TEXT_TYPE:
            raise LookupFailure(
                f"catalog '{spec.name}': column '{column}' must be text, got {types[column]} "
                f"(CAST {column} to text in the catalog's SQL)"
            )


def _check_text(spec: CatalogSpec, column: str, value: Any) -> None:
    """Refuse a text value that requests could not match.

    Args:
        spec: The catalog.
        column: Column name.
        value: The value.

    Raises:
        LookupFailure: If it is not text, or fails is_match_value.
    """
    if not isinstance(value, str):
        raise LookupFailure(f"catalog '{spec.name}': column '{column}' must be text, got {value!r}")
    if not is_match_value(value):
        raise LookupFailure(f"catalog '{spec.name}': column '{column}': {value!r} must be "
                            "visible text with no spaces")


def _check_uri(spec: CatalogSpec, row: Dict[str, Any]) -> None:
    """Refuse an unsafe ``uri`` or one outside the catalog's ``allow`` prefixes.

    Args:
        spec: The catalog.
        row: The row.

    Raises:
        LookupFailure: If the ``uri`` is refused.
    """
    uri = row[URI_COLUMN]
    problem = _uri_problem(uri, spec.query.allow)
    if problem is None:
        return
    where = f"catalog '{spec.name}'"
    if spec.key:
        where += f", row ({_row_label(spec.key, tuple(row[c] for c in spec.key))})"
    raise LookupFailure(f"{where}: uri {uri!r} {problem}")


def _uri_problem(uri: Any, allow: List[str]) -> Optional[str]:
    """What makes a catalog row's ``uri`` unsafe, if anything.

    Args:
        uri: The ``uri`` value.
        allow: The catalog's allowed prefixes.

    Returns:
        The problem, or None if the ``uri`` is safe and names a parquet file.
    """
    if not isinstance(uri, str):
        return "must be text"
    if any(char in uri for char in GLOB_CHARACTERS):
        return f"has glob characters ({GLOB_CHARACTERS_TEXT}); a row names one file"
    problem = uri_problem(uri, allow)
    if problem is None and not uri.lower().endswith(PARQUET_SUFFIX):
        problem = f"must name a {PARQUET_SUFFIX} file (file-from tables read parquet)"
    return problem


def _check_case(name: str, specs: Dict[str, CatalogSpec], label: str) -> None:
    """Refuse a name that differs from an earlier catalog's only in case.

    Catalog files are named after the catalog, and a case-insensitive disk
    (the macOS default) would see ``k.1.parquet`` and ``K.1.parquet`` as one file.

    Args:
        name: The new catalog's name.
        specs: The catalogs parsed so far.
        label: Where the new catalog is defined, for messages.

    Raises:
        ValueError: If the names differ only in case.
    """
    for other in specs:
        if other.lower() == name.lower():
            raise ValueError(f"{label}: names must differ in more than case (see '{other}')")


def _row_label(columns: List[str], values: Iterable[Any]) -> str:
    """A row's key values for messages.

    Args:
        columns: Key columns.
        values: Their values, in order.

    Returns:
        Text like "site_id='a17', model='m'".
    """
    return ", ".join(f"{column}={value!r}" for column, value in zip(columns, values))


def _next_run(spec: CatalogSpec, result: CatalogResult) -> Optional[float]:
    """When a catalog is due next.

    Args:
        spec: The catalog.
        result: Its refresh state.

    Returns:
        Epoch seconds (0 if never attempted), or None if it will not come due.
    """
    if result.attempted_at is None:
        return 0.0
    when = next_refresh_time(spec.query.refresh, result.fetched_at, result.attempted_at)
    if result.row_count is None:
        retry = result.attempted_at + NEVER_LOADED_RETRY_SECONDS
        when = retry if when is None else min(when, retry)
    return when


def _parse_catalog(name: str, entry: Dict[str, Any], source: str, label: str) -> CatalogSpec:
    """Parse one catalog entry.

    Args:
        name: Catalog name.
        entry: Its mapping.
        source: The file that defines it.
        label: Prefix for messages.

    Returns:
        The CatalogSpec.

    Raises:
        ValueError: If the entry is invalid.
    """
    if URL_KEY in entry or REMOTE_KEY in entry:
        raise ValueError(f"{label}: catalogs read only '{SQL_KEY}' sources")
    if SQL_KEY not in entry:
        raise ValueError(f"{label} needs '{SQL_KEY}'")
    rest = {k: v for k, v in entry.items() if k not in (COLUMNS_KEY, UNIQUE_KEY)}
    if not rest.get(ALLOW_KEY):
        raise ValueError(f"{label}: '{ALLOW_KEY}' must list at least one URI prefix")
    columns = _names(entry.get(COLUMNS_KEY), COLUMNS_KEY, label)
    if not columns:
        raise ValueError(f"{label}: '{COLUMNS_KEY}' must list at least one column")
    if URI_COLUMN in columns:
        raise ValueError(f"{label}: '{COLUMNS_KEY}' can't name '{URI_COLUMN}' (it is always kept)")
    key = None
    if UNIQUE_KEY in entry:
        key = _names(entry[UNIQUE_KEY], UNIQUE_KEY, label)
        if not key:
            raise ValueError(f"{label}: '{UNIQUE_KEY}' must list at least one column")
        _check_subset(key, columns, UNIQUE_KEY, label)
    return CatalogSpec(name=name, columns=columns, key=key,
                       query=parse_lookup_entry(name, rest, source, label))


def _names(value: Any, what: str, label: str) -> List[str]:
    """Check a list of column names.

    Args:
        value: The configured value.
        what: Its key (for messages).
        label: Prefix for messages.

    Returns:
        The names.

    Raises:
        ValueError: If it is not a list of plain names, or a name repeats.
    """
    if not isinstance(value, list) or not all(
            isinstance(item, str) and IDENTIFIER_PATTERN.match(item) for item in value):
        raise ValueError(f"{label}: '{what}' must be a list of column names")
    if len(set(value)) != len(value):
        raise ValueError(f"{label}: '{what}' names a column twice")
    return list(value)


def _check_subset(names: List[str], columns: List[str], what: str, label: str) -> None:
    """Refuse names that are not in ``columns``.

    Args:
        names: Names to check.
        columns: The catalog's columns.
        what: The key that lists the names (for messages).
        label: Prefix for messages.

    Raises:
        ValueError: If a name is not one of the columns.
    """
    missing = [name for name in names if name not in columns]
    if missing:
        raise ValueError(f"{label}: '{what}' names {', '.join(missing)}, not in '{COLUMNS_KEY}'")
