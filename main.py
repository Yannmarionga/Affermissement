import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

import database
import models

INIT_ERROR = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global INIT_ERROR
    try:
        models.Base.metadata.create_all(bind=database.engine)
    except Exception:
        INIT_ERROR = traceback.format_exc()
    yield


app = FastAPI(title="Affermissement", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def root():
    return {
        "status": "ok" if not INIT_ERROR else "init_error",
        "init_error": INIT_ERROR,
        "timestamp": datetime.now(timezone.utc),
    }


@app.get("/test-sessionlocal")
def test_sessionlocal():
    db = database.SessionLocal()
    try:
        count = db.query(models.UserDB).count()
        return {"status": "ok", "users_count": count}
    finally:
        db.close()
