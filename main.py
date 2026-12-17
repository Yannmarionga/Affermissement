import os
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fastapi import FastAPI
from passlib.context import CryptContext

import database
import models
import schemas

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
INIT_ERROR = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global INIT_ERROR
    try:
        models.Base.metadata.create_all(bind=database.engine)
        with database.SessionLocal() as db:
            user = (
                db.query(models.UserDB)
                .filter(models.UserDB.username == "VILLE3")
                .first()
            )
            if not user:
                db.add(
                    models.UserDB(
                        username="VILLE3",
                        password_hash=pwd_context.hash("VILLE2026"),
                        role="VILLE3",
                    )
                )
                db.commit()
    except Exception:
        INIT_ERROR = traceback.format_exc()
    yield


app = FastAPI(title="Affermissement Test", lifespan=lifespan)


@app.get("/")
def root():
    return {
        "status": "ok" if not INIT_ERROR else "init_error",
        "init_error": INIT_ERROR,
        "timestamp": datetime.now(timezone.utc),
    }
