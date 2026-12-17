
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import text

import database
import models


INIT_ERROR = None


# Initialisation de l'application
@asynccontextmanager
async def lifespan(app: FastAPI):
    global INIT_ERROR

    try:
        models.Base.metadata.create_all(bind=database.engine)
        INIT_ERROR = None

    except Exception:
        INIT_ERROR = traceback.format_exc()
        print("DATABASE INITIALIZATION ERROR:")
        print(INIT_ERROR)

    yield


app = FastAPI(
    title="Affermissement",
    version="1.0.0",
    lifespan=lifespan
)


# Configuration CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Route principale
@app.get("/")
def root():
    return {
        "status": "ok" if INIT_ERROR is None else "init_error",
        "init_error": INIT_ERROR,
        "timestamp": datetime.now(timezone.utc).isoformat()
    }


# Vérification du serveur
@app.get("/ping")
def ping():
    return {
        "pong": True,
        "message": "API Affermissement fonctionne correctement"
    }


# Vérification de la connexion à la base de données
@app.get("/test-db")
def test_db(db: Session = Depends(database.get_db)):
    try:
        db.execute(text("SELECT 1"))

        count = db.query(models.UserDB).count()

        return {
            "status": "ok",
            "database": "connected",
            "users_count": count
        }

    except Exception as e:
        print("DATABASE TEST ERROR:", str(e))

        raise HTTPException(
            status_code=500,
            detail=f"Erreur de connexion à la base de données : {str(e)}"
        )
