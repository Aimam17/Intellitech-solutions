"""Database engine and session handling. SQLite for local runs, PostgreSQL in production."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from recruitops.config import get_settings


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal: sessionmaker | None = None


def get_engine(url: str | None = None):
    global _engine, _SessionLocal
    if _engine is None or url is not None:
        url = url or get_settings().database_url
        kwargs = {"future": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
        _engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):

            @event.listens_for(_engine, "connect")
            def _fk_on(dbapi_conn, _):  # enforce foreign keys in SQLite
                dbapi_conn.execute("PRAGMA foreign_keys=ON")

        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


def init_db(url: str | None = None) -> None:
    from recruitops import models  # noqa: F401  (registers tables)

    engine = get_engine(url)
    Base.metadata.create_all(engine)
    if engine.dialect.name == "postgresql":
        with engine.begin() as conn:
            apply_rls(conn)


# ---------------------------------------------------------------------------------------- row-level security
# PostgreSQL row security is a second lock between agencies, under the tenant_id checks in the code. Inside a
# request, portal session or job that belongs to one agency, the app binds the transaction to that agency
# (bind_tenant) and the database then hides and refuses every other agency's rows. Platform work that spans agencies
# (the scheduler's loops, platform admin pages, webhooks before the agency is known) runs unbound.
# Superusers and BYPASSRLS roles skip row security: production connects as an ordinary role.
def rls_tables() -> list[tuple[str, bool]]:
    """(table, tenant_id nullable) for every table with a tenant_id column."""
    from recruitops import models  # noqa: F401

    return [(t.name, bool(t.c.tenant_id.nullable)) for t in Base.metadata.sorted_tables if "tenant_id" in t.c]


def rls_policy(nullable: bool) -> str:
    unbound = "coalesce(current_setting('app.tenant_id', true), '') = ''"
    expr = f"({unbound} OR tenant_id = current_setting('app.tenant_id', true)"
    return expr + (" OR tenant_id IS NULL)" if nullable else ")")


def apply_rls(conn, tables: list[tuple[str, bool]] | None = None) -> None:
    for name, nullable in tables or rls_tables():
        policy = rls_policy(nullable)
        conn.execute(text(f'ALTER TABLE "{name}" ENABLE ROW LEVEL SECURITY'))
        conn.execute(text(f'ALTER TABLE "{name}" FORCE ROW LEVEL SECURITY'))
        conn.execute(text(f'DROP POLICY IF EXISTS tenant_isolation ON "{name}"'))
        conn.execute(text(f'CREATE POLICY tenant_isolation ON "{name}" USING {policy} WITH CHECK {policy}'))


def bind_tenant(session: Session, tenant_id: str | None) -> None:
    """Bind this transaction to one agency (PostgreSQL); a no-op on SQLite. Lasts until commit or rollback."""
    if tenant_id and session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": tenant_id})


@contextmanager
def session_scope() -> Iterator[Session]:
    get_engine()
    assert _SessionLocal is not None
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency."""
    with session_scope() as s:
        yield s
