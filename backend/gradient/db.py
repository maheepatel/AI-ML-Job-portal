import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import String, create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from .config import DATA_DIR, settings
from .models import Base


def _normalise_url(url: str) -> str:
    """Accept provider URLs as pasted (Neon/Render give postgres:// or postgresql://)."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


DATABASE_URL = _normalise_url(settings.database_url)
_is_sqlite = DATABASE_URL.startswith("sqlite")
if _is_sqlite:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    Path(DATABASE_URL.split("sqlite:///", 1)[1]).parent.mkdir(parents=True, exist_ok=True)

if _is_sqlite:
    _connect_args: dict = {"check_same_thread": False, "timeout": 30}
else:
    # Pooled endpoints (PgBouncer, e.g. Neon "-pooler" hosts) break server-side prepared statements.
    _connect_args = {"prepare_threshold": None} if "-pooler" in DATABASE_URL else {}
    _connect_args["connect_timeout"] = 15

engine = create_engine(
    DATABASE_URL,
    connect_args=_connect_args,
    pool_pre_ping=True,
    # Serverless Postgres (Neon) drops idle connections when it suspends; recycle before that.
    pool_recycle=-1 if _is_sqlite else 240,
    pool_size=5,
)

if _is_sqlite:

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(conn, _record):
        # WAL lets the API keep reading while the worker writes a run.
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()


_DB_ADDRESS = re.compile(r"postgres(ql)?(\+\w+)?://\S+|\S*neon\.tech\S*|\b\d{1,3}(\.\d{1,3}){3}\b|\b[0-9a-f]{1,4}(:[0-9a-f]{0,4}){3,}", re.I)


def explain_db_error(exc: BaseException) -> str:
    """One public-safe line: what went wrong and what to do, with no database address in it."""
    msg = " ".join(_DB_ADDRESS.sub("[redacted]", str(exc)).split())[:400]
    low = msg.lower()
    if "quota" in low or "53000" in low or "exceeded the" in low:
        return f"Database suspended: the Neon plan's monthly allowance is used up (Neon console > Usage). It returns when the billing period resets or the plan is upgraded. [{msg}]"
    if "password authentication" in low:
        return f"Database login refused: the saved connection string is out of date. [{msg}]"
    return f"{type(exc).__name__}: {msg}"


def diagnose_db(exc: BaseException) -> str:
    """explain_db_error, but sees past "Network is unreachable": the driver tries every address and
    reports only the last failure, which on hosts without IPv6 hides the server's real answer."""
    if _is_sqlite or "unreachable" not in str(exc).lower():
        return explain_db_error(exc)
    import socket

    import psycopg

    url = engine.url
    try:
        ipv4 = socket.getaddrinfo(url.host, url.port or 5432, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
        psycopg.connect(engine.url.set(drivername="postgresql").render_as_string(hide_password=False),
                        hostaddr=ipv4, connect_timeout=15).close()
        return "Reachable over IPv4 only; the first attempt failed: " + explain_db_error(exc)
    except Exception as real:
        return explain_db_error(real)


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def _fit(value, limit: int | None):
    """Postgres rejects NUL bytes and over-long VARCHARs that SQLite silently stores."""
    if isinstance(value, str):
        if "\x00" in value:
            value = value.replace("\x00", "")
        if limit and len(value) > limit:
            value = value[:limit]
    return value


@event.listens_for(Session, "before_flush")
def _fit_strings(session: Session, _ctx, _instances) -> None:
    # One scraped value that doesn't fit used to abort the whole sweep on Neon only.
    for obj in list(session.new) + list(session.dirty):
        table = getattr(obj, "__table__", None)
        if table is None:
            continue
        for col in table.columns:
            if not isinstance(col.type, String):  # Text is a String subclass (no length, NULs still stripped)
                continue
            key = col.key
            cur = obj.__dict__.get(key)
            if isinstance(cur, str):
                fixed = _fit(cur, getattr(col.type, "length", None))
                if fixed is not cur:
                    setattr(obj, key, fixed)


def init_db() -> None:
    _seed_if_empty()
    Base.metadata.create_all(engine)
    _add_missing_columns()
    _relax_not_null()


# Columns that became optional after their table was first created on Postgres.
_NOW_NULLABLE = (("applications", "job_id"),)


def _relax_not_null() -> None:
    if _is_sqlite:
        _relax_not_null_sqlite()
        return
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, column in _NOW_NULLABLE:
            if not insp.has_table(table):
                continue
            col = next((c for c in insp.get_columns(table) if c["name"] == column), None)
            if col is not None and not col["nullable"]:
                conn.execute(text(f'ALTER TABLE {table} ALTER COLUMN "{column}" DROP NOT NULL'))


def _relax_not_null_sqlite() -> None:
    """SQLite can't drop NOT NULL in place: copy the table into its current model definition."""
    for table, column in _NOW_NULLABLE:
        with engine.connect() as conn:
            info = conn.exec_driver_sql(f"PRAGMA table_info({table})").fetchall()
        if not any(r[1] == column and r[3] for r in info):  # r[1]=name, r[3]=notnull
            continue
        cols = ", ".join(f'"{r[1]}"' for r in info if r[1] in Base.metadata.tables[table].c)
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
            conn.exec_driver_sql("PRAGMA legacy_alter_table=ON")  # keep other tables' foreign keys pointing at the name
            for (name,) in conn.exec_driver_sql(f"SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='{table}' AND sql IS NOT NULL").fetchall():
                conn.exec_driver_sql(f'DROP INDEX "{name}"')
            conn.exec_driver_sql(f"ALTER TABLE {table} RENAME TO {table}__old")
            Base.metadata.tables[table].create(conn)
            conn.exec_driver_sql(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {table}__old")
            conn.exec_driver_sql(f"DROP TABLE {table}__old")
            conn.exec_driver_sql("PRAGMA legacy_alter_table=OFF")
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _seed_if_empty() -> None:
    """On a fresh disk, start from the bundled snapshot instead of an empty site."""
    if not _is_sqlite or not settings.seed_db.exists():
        return
    target = Path(DATABASE_URL.split("sqlite:///", 1)[1])
    if target.exists() and target.stat().st_size > 0:
        return
    import sqlite3

    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.seed_db) as src, sqlite3.connect(target) as dst:
        src.backup(dst)


def _add_missing_columns() -> None:
    """Additive auto-migration: new nullable/defaulted model columns are added in place.
    Renames and drops still need a real migration (Alembic) once the schema settles."""
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            present = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name in present:
                    continue
                ddl = col.type.compile(dialect=engine.dialect)
                default = col.default.arg if col.default is not None and not callable(col.default.arg) else None
                clause = f" DEFAULT {default!r}" if isinstance(default, (int, float, str)) and not isinstance(default, bool) else ""
                if isinstance(default, bool):  # Postgres booleans reject 0/1; SQLite accepts both forms
                    clause = f" DEFAULT {'true' if default else 'false'}" if not _is_sqlite else f" DEFAULT {int(default)}"
                conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {ddl}{clause}'))
            for index in table.indexes:  # create_all only builds indexes with brand-new tables
                index.create(conn, checkfirst=True)


@contextmanager
def session_scope() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    """SQLite drops tzinfo on read; treat naive datetimes as UTC."""
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt
