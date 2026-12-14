"""

Tests for storage credentials: quoting in DuckDB secret SQL and the GCS service account

Values from table definitions (S3 region, GCS keys and endpoint, HTTP headers)
are written into ``CREATE SECRET`` statements as quoted literals, so a quote
in a value can't break the statement. The GCS service account is process-wide
in DuckDB, so a second, different one is ignored with a warning.

License: BSD 3-Clause

"""
#
# IMPORTS
#
from typing import Any, Dict, List, Optional

import duckdb
import pytest

from api_dock import storage_auth
from api_dock.storage_auth import (
    _s3_secret_sql,
    _setup_gcs_auth,
    _setup_http_support,
    _sql_string,
    GOOGLE_CREDENTIALS_ENV,
    setup_table_storage_authentication,
)
from api_dock.types import FileFromSpec, TableReference


#
# PUBLIC
#
class TestQuoting:
    """Values are written as escaped string literals."""

    @pytest.mark.parametrize("value, literal", [
        ("plain", "'plain'"), ("it's", "'it''s'"), ("a'); DROP x; --", "'a''); DROP x; --'"),
        (42, "'42'"),
    ])
    def test_sql_string(self, value: Any, literal: str) -> None:
        assert _sql_string(value) == literal

    def test_http_headers_with_quotes(self) -> None:
        conn = duckdb.connect()
        metadata = {"bearer_token": "tok'en", "auth_headers": {"X-Note": "it's fine"},
                    "cookies": {"s": "a'b"}}
        assert _setup_http_support(conn, metadata)
        secrets = conn.execute("SELECT name, type FROM duckdb_secrets()").fetchall()
        assert ("http_auth", "http") in secrets

    def test_gcs_keys_with_quotes(self) -> None:
        conn = duckdb.connect()
        assert _setup_gcs_auth(conn, {"key_id": "k'1", "secret": "s'2",
                                      "endpoint": "storage.example.org"})
        assert conn.execute("SELECT type FROM duckdb_secrets()").fetchall() == [("gcs",)]

    def test_s3_region_with_quote(self) -> None:
        sql = _s3_secret_sql([f"REGION {_sql_string('us-west-2')}"], "s1", "s3://b/x'y")
        assert "REGION 'us-west-2'" in sql and "SCOPE 's3://b/x''y'" in sql


class TestGcsServiceAccount:
    """The service account is set once per process."""

    def test_set_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(GOOGLE_CREDENTIALS_ENV, raising=False)
        _setup_gcs_auth(duckdb.connect(), {"service_account": "/keys/a.json", "public": True})
        assert storage_auth.os.environ[GOOGLE_CREDENTIALS_ENV] == "/keys/a.json"

    def test_different_one_ignored_with_warning(
            self, monkeypatch: pytest.MonkeyPatch, caplog: Any) -> None:
        monkeypatch.setenv(GOOGLE_CREDENTIALS_ENV, "/keys/a.json")
        with caplog.at_level("WARNING"):
            _setup_gcs_auth(duckdb.connect(), {"service_account": "/keys/b.json", "public": True})
        assert storage_auth.os.environ[GOOGLE_CREDENTIALS_ENV] == "/keys/a.json"
        assert "/keys/b.json ignored" in caplog.text


class TestFileFromTables:
    """A file-from table's files get one scoped secret per bucket."""

    def test_files_in_two_buckets(self) -> None:
        conn = _Recorder()
        # The default secret takes the last table's settings.
        setup_table_storage_authentication(conn, [
            _files_table(["s3://b1/x/1.parquet", "s3://b2/y/2.parquet", "s3://b1/x/3.parquet"]),
            TableReference("d", "s3://main/d.parquet", {"region": "us-west-2"}),
        ])
        scopes = [s for s in conn.secrets() if "SCOPE" in s]
        assert len(scopes) == 2
        assert "SCOPE 's3://b1/'" in scopes[0] and "SCOPE 's3://b2/'" in scopes[1]

    def test_files_in_one_bucket_share_a_secret(self) -> None:
        conn = _Recorder()
        setup_table_storage_authentication(conn, [
            _files_table([f"s3://b1/x/{i}.parquet" for i in range(3)]),
            TableReference("d", "s3://main/d.parquet", {"region": "us-west-2"}),
        ])
        scopes = [s for s in conn.secrets() if "SCOPE" in s]
        assert len(scopes) == 1 and "SCOPE 's3://b1/'" in scopes[0]

    def test_other_settings_in_the_same_bucket(self) -> None:
        # A bucket-wide secret for the public files would also cover the private file.
        conn = _Recorder()
        setup_table_storage_authentication(conn, [
            _files_table(["s3://b1/x/1.parquet", "s3://b1/x/2.parquet"], {"public": True}),
            TableReference("d", "s3://b1/private/d.parquet", {"public": False}),
        ])
        scopes = _scopes(conn)
        assert scopes == ["s3://b1/x/1.parquet", "s3://b1/x/2.parquet"]

    def test_two_file_from_tables_in_one_bucket(self) -> None:
        conn = _Recorder()
        setup_table_storage_authentication(conn, [
            _files_table(["s3://b1/x/1.parquet"], {"region": "eu-west-1"}),
            _files_table(["s3://b1/y/2.parquet"], {"region": "ap-south-1"}, name="u"),
            TableReference("d", "s3://main/d.parquet", {"region": "us-west-2"}),
        ])
        assert _scopes(conn) == ["s3://b1/x/1.parquet", "s3://b1/y/2.parquet"]

    def test_same_settings_in_the_same_bucket(self) -> None:
        conn = _Recorder()
        setup_table_storage_authentication(conn, [
            _files_table(["s3://b1/x/1.parquet"], {"region": "eu-west-1"}),
            TableReference("e", "s3://b1/y/e.parquet", {"region": "eu-west-1"}),
            TableReference("d", "s3://main/d.parquet", {"region": "us-west-2"}),
        ])
        assert _scopes(conn) == ["s3://b1/", "s3://b1/y/e.parquet"]

    def test_default_settings_need_no_scope(self) -> None:
        conn = _Recorder()
        table = _files_table(["s3://b1/1.parquet", "s3://b2/2.parquet"])
        setup_table_storage_authentication(conn, [table])
        assert [s for s in conn.secrets() if "SCOPE" in s] == []


#
# INTERNAL
#
class _Recorder:
    """A DuckDB connection stand-in that records the SQL it is given."""

    def __init__(self) -> None:
        self.statements: List[str] = []

    def execute(self, sql: str) -> "_Recorder":
        self.statements.append(" ".join(sql.split()))
        return self

    def secrets(self) -> List[str]:
        return [s for s in self.statements if s.startswith("CREATE OR REPLACE SECRET")]


def _files_table(files: List[str], metadata: Optional[Dict[str, Any]] = None,
                 name: str = "t") -> TableReference:
    spec = FileFromSpec("k", {}, {"site_id": "site"})
    if metadata is None:
        metadata = {"region": "eu-west-1", "public": False}
    return TableReference(name, "", metadata, file_from=spec, files=files)


def _scopes(conn: _Recorder) -> List[str]:
    """The scope of each scoped secret, in order."""
    return [s.split("SCOPE '")[1].split("'")[0] for s in conn.secrets() if "SCOPE" in s]
