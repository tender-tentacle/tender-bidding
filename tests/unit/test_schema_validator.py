from unittest.mock import MagicMock, patch

import pytest
from core.database import Base
from core.schema_validator import sync_and_verify_schema_integrity, verify_schema_integrity
from models.bid import Bid
from sqlalchemy import Column, Integer, String, create_engine, text
from sqlalchemy.orm import declarative_base


def test_bid_country_has_server_default_and_not_null():
    """Verify Bid.country has explicit server_default, python default, and nullable=False."""
    col = Bid.__table__.c.country
    assert col.nullable is False
    assert col.server_default is not None
    assert str(col.server_default.arg) == "'GER'"
    assert col.default is not None
    assert col.default.arg == "GER"


def test_sqlite_schema_auto_heal_missing_column_on_non_empty_table():
    """Verify SQLite auto-heals missing non-nullable columns with DEFAULT on non-empty tables."""
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE bid ("
                "id VARCHAR(128) PRIMARY KEY, "
                "source_ref VARCHAR(255) UNIQUE, "
                "title VARCHAR(1000)"
                ")"
            )
        )
        conn.execute(
            text(
                "INSERT INTO bid (id, source_ref, title) "
                "VALUES ('b1', 'ref1', 'Test Bid')"
            )
        )

    with engine.connect() as conn:
        sync_and_verify_schema_integrity(conn, Base)

    with engine.connect() as conn:
        row = conn.execute(text("SELECT id, country FROM bid WHERE id = 'b1'")).mappings().one()
        assert row["id"] == "b1"
        assert row["country"] == "GER"


def test_mssql_alter_table_ddl_generation():
    """Verify MSSQL DDL generation includes DEFAULT definition for non-nullable columns."""
    executed_statements = []

    mock_conn = MagicMock()
    mock_conn.dialect.name = "mssql"

    # Use a minimal test Base
    TestBase = declarative_base()

    class ExampleTable(TestBase):
        __tablename__ = "example"
        id = Column(Integer, primary_key=True)
        code = Column(String(10), server_default=text("'DEFAULT_CODE'"), nullable=False)
        flag = Column(Integer, default=1, nullable=False)
        note = Column(String(100), nullable=False)  # no default, should fallback to ''
        num = Column(Integer, nullable=False)  # no default, should fallback to 0
        optional_str = Column(String(50), nullable=True)

    def capture_execute(stmt, *args, **kwargs):
        sql = str(stmt)
        executed_statements.append(sql)
        return MagicMock()

    mock_conn.execute.side_effect = capture_execute

    with patch("core.schema_validator.inspect") as mock_inspect:
        inspector = MagicMock()
        mock_inspect.return_value = inspector
        inspector.has_table.return_value = True
        # Simulate table exists with only 'id'
        inspector.get_columns.side_effect = [
            [{"name": "id"}],  # First pass: only 'id' present
            [
                {"name": "id"},
                {"name": "code"},
                {"name": "flag"},
                {"name": "note"},
                {"name": "num"},
                {"name": "optional_str"},
            ],  # Verification pass
        ]

        sync_and_verify_schema_integrity(mock_conn, TestBase)

    alter_stmts = [s for s in executed_statements if "ALTER TABLE" in s]
    assert len(alter_stmts) == 5

    assert "ALTER TABLE [example] ADD [code] VARCHAR(10) DEFAULT 'DEFAULT_CODE' NOT NULL" in alter_stmts
    assert "ALTER TABLE [example] ADD [flag] INT DEFAULT 1 NOT NULL" in alter_stmts
    assert "ALTER TABLE [example] ADD [note] VARCHAR(100) DEFAULT '' NOT NULL" in alter_stmts
    assert "ALTER TABLE [example] ADD [num] INT DEFAULT 0 NOT NULL" in alter_stmts
    assert "ALTER TABLE [example] ADD [optional_str] VARCHAR(50)" in alter_stmts
    assert "NOT NULL" not in [s for s in alter_stmts if "[optional_str]" in s][0]


def test_verify_schema_integrity_drift_detected_raises():
    """Verify RuntimeError is raised when missing column cannot be auto-added."""
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE bid (id VARCHAR(128) PRIMARY KEY)"))

    with engine.connect() as conn:
        original_execute = conn.execute

        def fail_on_alter(statement, *args, **kwargs):
            if "ALTER TABLE" in str(statement):
                raise RuntimeError("Simulated ALTER TABLE failure")
            return original_execute(statement, *args, **kwargs)

        with patch.object(conn, "execute", side_effect=fail_on_alter):
            with pytest.raises(RuntimeError, match="Database schema drift detected"):
                verify_schema_integrity(conn, Base)
