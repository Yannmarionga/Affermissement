import os
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from passlib.context import CryptContext
from sqlalchemy.orm import Session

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


@app.post("/api/login")
def login(credentials: schemas.LoginRequest, db: Session = Depends(database.get_db)):
    user = (
        db.query(models.UserDB)
        .filter(models.UserDB.username == credentials.username.strip().upper())
        .first()
    )
    if not user or not pwd_context.verify(credentials.password.strip(), user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identifiant ou mot de passe incorrect",
        )
    return {"status": "success", "user_role": user.username}


@app.get("/api/blocs")
def lister_blocs(db: Session = Depends(database.get_db)):
    if hasattr(models, "BlocDB"):
        rows = db.query(models.BlocDB).all()
        return [
            {
                "id": r.id,
                "nom_bloc": r.nom_bloc,
                "identifiant_bloc": r.identifiant_bloc,
                "code_acces": r.code_acces,
            }
            for r in rows
        ]
    return []


@app.get("/api/visites/{bloc}")
def lister_visites(bloc: str, db: Session = Depends(database.get_db)):
    if bloc.upper() == "ALL":
        return db.query(models.VisiteDB).all()
    return db.query(models.VisiteDB).filter(models.VisiteDB.bloc == bloc.strip().upper()).all()


@app.get("/api/paiements/{bloc}")
def lister_paiements(bloc: str, db: Session = Depends(database.get_db)):
    if bloc.upper() == "ALL":
        return db.query(models.PaiementDB).all()
    return db.query(models.PaiementDB).filter(models.PaiementDB.bloc == bloc.strip().upper()).all()
