from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from app.config import settings
from app.database_url import normalize_database_url

database_url = normalize_database_url(settings.database_url)
engine = create_engine(database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


@event.listens_for(Session, "before_flush")
def _task_state_guard(session, flush_context, instances):
    """Task.status / Task.journey_state change only through app.task_lifecycle (imported lazily: it imports the models)."""
    from app.task_lifecycle import guard_before_flush
    guard_before_flush(session, flush_context, instances)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
