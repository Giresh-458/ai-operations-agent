from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm import declarative_base
from app.config import settings

# Adjust the database URL for psycopg2 if it's not already using it.
# e.g., postgresql:// -> postgresql+psycopg2://
db_url = settings.DATABASE_URL
if db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)

engine_options = {
    "echo": False,
    # Validate pooled connections before use so a database restart or an idle
    # connection dropped by a proxy does not surface as a request failure.
    "pool_pre_ping": True,
    # Keep bound values (emails, ticket text) out of exception messages and logs.
    "hide_parameters": True,
}
if db_url.startswith("postgresql"):
    engine_options["pool_size"] = settings.DB_POOL_SIZE
    engine_options["max_overflow"] = settings.DB_MAX_OVERFLOW

engine = create_engine(db_url, **engine_options)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
