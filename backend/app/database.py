from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import DATABASE_URL

# hide_parameters keeps bound values (e.g. a waitlist email) out of the text of SQLAlchemy errors,
# so default tracebacks and log lines do not include them. It does NOT remove them from the
# exception object (`exc.params` still holds them in memory), from database server logs, or
# from tools that read exception attributes, such as error trackers. Do not log `exc.params`.
ENGINE_OPTIONS = {"pool_pre_ping": True, "hide_parameters": True}
engine = create_engine(DATABASE_URL, **ENGINE_OPTIONS)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request. Routes commit explicitly."""
    with SessionLocal() as session:
        yield session
