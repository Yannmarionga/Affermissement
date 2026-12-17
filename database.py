import os
from sqlalchemy import create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

raw_url = (os.getenv("DATABASE_URL") or "").strip()

if raw_url:
    DATABASE_URL = (
        raw_url.replace("postgres://", "postgresql://", 1)
        if raw_url.startswith("postgres://")
        else raw_url
    )
elif os.getenv("VERCEL") or os.path.exists("/tmp"):
    DATABASE_URL = "sqlite:////tmp/affermissement_serveur.db"
else:
    DATABASE_URL = "sqlite:///./affermissement_serveur.db"

connect_args = (
    {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
)

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
