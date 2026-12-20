from sqlalchemy import text


def test_schema_is_private(isolated_db):
    conn, schema = isolated_db
    assert conn.scalar(text("SELECT current_schema()")) == schema
    assert "public" not in conn.scalar(text("SHOW search_path"))
    assert not conn.scalar(text("SELECT has_schema_privilege('public', 'CREATE')"))
    conn.exec_driver_sql(f'CREATE TABLE "{schema}".probe (id integer)')
    conn.exec_driver_sql(f'INSERT INTO "{schema}".probe VALUES (1)')
    assert conn.exec_driver_sql(f'SELECT id FROM "{schema}".probe').scalar_one() == 1


def test_vector_installed(isolated_db):
    conn, _ = isolated_db
    assert conn.scalar(
        text("SELECT extversion FROM pg_catalog.pg_extension WHERE extname='vector'")
    )
