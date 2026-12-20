from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, DeclarativeBase

from app.core.config import settings


class Base(DeclarativeBase):
    pass


# Для SQLite нужно check_same_thread=False
connect_args = {}
db_url = settings.DATABASE_URL

if db_url.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
elif db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)

# Postgres далеко от сервера (каждый запрос ~150 мс туда-обратно), а простаивающие
# соединения база/сеть рвут без предупреждения. Поэтому соединения в пуле
# пересоздаются раньше, чем их успеют оборвать.
_pg_pool_kwargs: dict = {}
if not db_url.startswith("sqlite"):
    _pg_pool_kwargs = {
        "pool_recycle": 280,   # сек: старше — переподключаемся заранее
        "pool_size": 10,
        "max_overflow": 10,
        "pool_timeout": 30,
    }

engine = create_engine(
    db_url,
    echo=False,
    connect_args=connect_args,
    **_pg_pool_kwargs,
)

# Отдельный пул для фоновых воркеров (рассылки, очередь уведомлений).
# Они часами опрашивают базу, и для них важнее надёжность, чем 150 мс:
# pool_pre_ping проверяет соединение перед выдачей и молча заменяет мёртвое.
if db_url.startswith("sqlite"):
    worker_engine = engine
else:
    worker_engine = create_engine(
        db_url,
        echo=False,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_recycle=280,
        pool_size=2,
        max_overflow=2,
    )

if db_url.startswith("sqlite"):
    # WAL: фоновый воркер рассылок пишет параллельно с запросами без "database is locked"
    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
WorkerSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=worker_engine)


def safe_close(db) -> None:
    """Закрывает сессию; если соединение уже оборвано — выбрасывает его из пула, не падая."""
    try:
        db.close()
    except Exception:
        try:
            db.invalidate()
        except Exception:
            pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
