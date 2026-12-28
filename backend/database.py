"""
Database bootstrap for the Shongkho backend.

Reads the connection URL from backend/.env (TIDB_DATABASE_URL) and exposes:
  - get_engine() / SessionLocal : SQLAlchemy engine + session factory
  - get_db()                    : FastAPI dependency (one session per request)
  - init_db()                   : creates missing tables + light migrations

TESTING NOTE:
  The URL is read lazily (inside get_engine) rather than at import time so
  the test suite can point the app at a throwaway SQLite database before
  the first request — no production credentials are needed for tests.
"""
import os
import time

from dotenv import load_dotenv
from sqlalchemy import create_engine, event, exc, inspect, text
from sqlalchemy.orm import sessionmaker

import models

# Absolute path of this file's folder — .env lives next to it.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# 1. Load backend/.env if present. The explicit path keeps behaviour
#    identical no matter which directory uvicorn/pytest was launched from.
load_dotenv(os.path.join(BASE_DIR, ".env"))

# 2. Module-level cache so repeated imports share one engine.
_engine = None
_SessionLocal = None


def get_database_url() -> str:
    """
    Return the configured database URL.

    Resolution order:
      1. SQLALCHEMY_DATABASE_URL / TIDB_DATABASE_URL from the environment
         (this is how the test suite injects its SQLite URL).
      2. TIDB_DATABASE_URL from backend/.env (normal production path).

    Raises a clear error when neither is set, instead of failing later
    with a confusing "could not connect" message.
    """
    url = os.getenv("SQLALCHEMY_DATABASE_URL") or os.getenv("TIDB_DATABASE_URL")
    if not url:
        raise ValueError(
            "No database URL configured. Set TIDB_DATABASE_URL in backend/.env "
            "(or SQLALCHEMY_DATABASE_URL in the environment)."
        )

    # A RELATIVE SQLite path (e.g. sqlite:///./Shongkho_test.db) is resolved
    # against the process's CURRENT WORKING DIRECTORY. That made the app's
    # database depend on where uvicorn was launched from (project root vs
    # backend/): accounts seeded from one directory "vanished" when the
    # server started from the other. Anchor every relative sqlite path to
    # backend/ (this file's folder) so one .env always means one database.
    if url.startswith("sqlite:///"):
        path_part = url[len("sqlite:///"):].split("?")[0]  # drop query params
        is_memory = path_part in ("", ":memory:")          # never rewrite these
        if not is_memory and not os.path.isabs(path_part):
            absolute = os.path.normpath(os.path.join(BASE_DIR, path_part))
            # THREE slashes: "sqlite:///<path>". SQLAlchemy needs exactly three
            # for a Windows drive path ("sqlite://F:/x" would parse 'F:' as a
            # host with an empty port and crash with int('')). On POSIX the
            # leading "/" of an absolute path makes it four — also correct.
            url = "sqlite:///" + absolute.replace(os.sep, "/")
    return url


def get_engine():
    """
    Create (once) and return the SQLAlchemy engine.

    pool_recycle and the idle check (_check_idle_connections) matter for
    cloud databases (TiDB), which drop idle connections silently.

    MySQL/TiDB URLs get mandatory TLS (TiDB Cloud only accepts secure
    connections, verified against the system CA bundle — certifi when
    available) and utf8mb4 so Bangla text and emoji survive end to end.
    """
    global _engine
    if _engine is None:
        url = get_database_url()
        connect_args = {}
        pool_args = {}
        if url.startswith("mysql"):
            ssl_options = {"ssl_verify_cert": True, "ssl_verify_identity": True}
            try:
                import certifi

                ssl_options["ca"] = certifi.where()
            except ImportError:  # fall back to the system trust store
                pass
            connect_args = {"charset": "utf8mb4", "ssl": ssl_options}
            # A page sends up to 6 requests at once. With the default pool
            # of 5, the extra connection was opened (about 7 round trips
            # with TLS) and thrown away again on every page.
            pool_args = {"pool_size": 10}
        _engine = create_engine(
            url,
            pool_recycle=3600,
            connect_args=connect_args,
            **pool_args,
        )
        _check_idle_connections(_engine)
    return _engine


# Shorter than any idle timeout on the way to TiDB Cloud.
IDLE_CHECK_SECONDS = 30


def _check_idle_connections(engine):
    """
    Ping a pooled connection only after it sat idle for a while.

    pool_pre_ping asks before EVERY request, which costs each one a full
    round trip. A connection used seconds ago is still open. Wall-clock
    time, so a paused serverless instance counts as idle when it resumes.
    """
    @event.listens_for(engine, "checkin")
    def _remember(dbapi_connection, record):
        record.info["last_used"] = time.time()

    @event.listens_for(engine, "checkout")
    def _ping_if_idle(dbapi_connection, record, proxy):
        last_used = record.info.get("last_used")
        if last_used is None or time.time() - last_used < IDLE_CHECK_SECONDS:
            return
        try:
            alive = engine.dialect.do_ping(dbapi_connection)
        except Exception:  # noqa: BLE001 - any failure means "reconnect"
            alive = False
        if not alive:
            # The pool drops its stale connections and retries with a new one.
            raise exc.InvalidatePoolError()


def get_session_factory():
    """Create (once) and return the session factory bound to our engine."""
    global _SessionLocal
    if _SessionLocal is None:
        _SessionLocal = sessionmaker(
            autocommit=False,
            autoflush=False,
            bind=get_engine(),
        )
    return _SessionLocal


def get_db():
    """
    FastAPI dependency: one session per request, always closed.

    The test suite overrides this dependency with its own in-memory
    SQLite session (see backend/tests/conftest.py).
    """
    db = get_session_factory()()
    try:
        yield db
    finally:
        db.close()


def init_db():
    """Create any missing tables and run lightweight column migrations."""
    engine = get_engine()
    import models_staff  # noqa: F401  — registers its tables on Base
    if _schema_is_current(engine):
        return
    models.Base.metadata.create_all(bind=engine)
    _ensure_columns(engine)
    _ensure_indexes(engine)
    print("Database tables created successfully!")


def _schema_is_current(engine) -> bool:
    """
    True when every model table, column and index already exists.

    The checks in init_db ask about one table at a time: over 80 round
    trips, all before the first request is answered. A serverless host
    repeats that on every cold start, so read the schema in ONE query and
    go table by table only when something is really missing.
    """
    if engine.dialect.name != "mysql":
        return False  # SQLite is a local file: the full check is instant
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT table_name, '' AS index_name, column_name, 0 AS pos"
                " FROM information_schema.columns"
                " WHERE table_schema = DATABASE()"
                " UNION ALL"
                " SELECT table_name, index_name, column_name, seq_in_index"
                " FROM information_schema.statistics"
                " WHERE table_schema = DATABASE()"
            )).all()
    except Exception as exc_:  # noqa: BLE001 - fall back to the full check
        print(f"[startup] quick schema check failed: {exc_}")
        return False
    return not _missing_from_schema(rows)


def _missing_from_schema(rows) -> list:
    """Names the models need but `rows` (table, index, column, pos) lack."""
    columns, indexes = set(), {}
    for table, index, column, pos in rows:
        if not index:
            columns.add((table.lower(), column.lower()))
        elif column:  # NULL for expression indexes
            indexes.setdefault((table.lower(), index.lower()), []).append(
                (int(pos), column.lower()))
    # As in _ensure_indexes: the same index may exist under another name.
    indexed = {(table, tuple(column for _, column in sorted(parts)))
               for (table, _), parts in indexes.items()}

    missing = []
    for table in models.Base.metadata.sorted_tables:
        name = table.name.lower()
        missing += [f"{name}.{c.name}" for c in table.columns
                    if (name, c.name.lower()) not in columns]
        missing += [
            ix.name for ix in table.indexes
            if ix.name and (name, ix.name.lower()) not in indexes
            and (name, tuple(c.name.lower() for c in ix.columns)) not in indexed
        ]
    return missing


def _ensure_columns(engine):
    """
    Lightweight migration: adds columns introduced after the first release
    (e.g. product pictures) to databases created earlier. The live schema
    is checked first, so a normal boot runs no DDL at all.
    """
    migrations = [
        # (table, column, DDL)
        ("products", "photo", "ALTER TABLE products ADD COLUMN photo VARCHAR(550)"),
        # Protik language mode (docs/PROTIK_BANGLA_PLAN.md §1).
        ("owners", "assistant_language",
         "ALTER TABLE owners ADD COLUMN assistant_language VARCHAR(5) "
         "DEFAULT 'auto'"),
    ]
    inspector = inspect(engine)
    migrations = [
        m for m in migrations
        if m[1] not in {c["name"] for c in inspector.get_columns(m[0])}
    ]
    if not migrations:
        return
    with engine.connect() as conn:
        for table, column, ddl in migrations:
            try:
                conn.execute(text(ddl))
                conn.commit()
                print(f"[migration] added column {table}.{column}")
            except Exception as exc:  # noqa: BLE001 - migration is best-effort
                conn.rollback()
                msg = str(exc).lower()
                if "duplicate" in msg or "already exists" in msg:
                    continue  # column already there — expected from 2nd run on
                print(f"[migration] skipped {table}.{column}: {exc}")


def _ensure_indexes(engine):
    """
    Create model indexes missing from databases created earlier.

    create_all() only adds indexes together with a NEW table, so existing
    stores were scanning the whole sales table on every read. Best-effort:
    an index that cannot be built never blocks startup.
    """
    inspector = inspect(engine)
    for table in models.Base.metadata.sorted_tables:
        wanted = [ix for ix in table.indexes if ix.name]
        if not wanted:
            continue
        # Compare by columns too: the same index may exist under another name.
        have = inspector.get_indexes(table.name)
        names = {ix["name"] for ix in have}
        columns = {tuple(ix["column_names"]) for ix in have}
        columns.add(tuple(
            inspector.get_pk_constraint(table.name)["constrained_columns"]))
        for index in wanted:
            if index.name in names or tuple(
                    c.name for c in index.columns) in columns:
                continue
            try:
                index.create(bind=engine)
                print(f"[migration] added index {index.name}")
            except Exception as exc:  # noqa: BLE001 - best-effort
                print(f"[migration] skipped index {index.name}: {exc}")
