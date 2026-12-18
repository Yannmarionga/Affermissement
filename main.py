import hashlib
import hmac
import os
from datetime import datetime, timezone
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import Boolean, Column, Integer, String, Text, create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# ---------------------------------------------------------------------------
# Configuration DB (repli SQLite /tmp/ sur Vercel si DATABASE_URL absente)
# ---------------------------------------------------------------------------
RAW_DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
IS_VERCEL = bool(os.getenv("VERCEL"))

if RAW_DATABASE_URL:
    DATABASE_URL = (
        RAW_DATABASE_URL.replace("postgres://", "postgresql://", 1)
        if RAW_DATABASE_URL.startswith("postgres://")
        else RAW_DATABASE_URL
    )
    connect_args = {}
else:
    db_path = "/tmp/affermissement.db" if IS_VERCEL else "./affermissement.db"
    DATABASE_URL = f"sqlite:///{db_path}"
    connect_args = {"check_same_thread": False}

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

AUTH_CODE_SECRET = os.getenv("AUTH_CODE_SECRET", "dev-secret-change-me")
SEED_DEFAULT_BLOCS = os.getenv("SEED_DEFAULT_BLOCS", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
SEED_MARKER_PATH = (
    "/tmp/.affermissement_blocs_seeded"
    if IS_VERCEL
    else "./.affermissement_blocs_seeded"
)

DEFAULT_BLOCS = [
    "QUARTIER MISSION",
    "KADEL",
    "SHITURU",
    "PANDA",
    "KIKULA",
]


# ---------------------------------------------------------------------------
# Modèles SQLAlchemy
# ---------------------------------------------------------------------------
class BlocDB(Base):
    __tablename__ = "blocs"

    id = Column(Integer, primary_key=True, index=True)
    nom_bloc = Column(String(120), unique=True, nullable=False, index=True)
    identifiant_bloc = Column(String(64), unique=True, nullable=False, index=True)
    code_acces = Column(String(32), nullable=False)
    actif = Column(Boolean, default=True, nullable=False)


class UserDB(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(64), unique=True, nullable=False, index=True)
    role = Column(String(32), default="bloc", nullable=False)
    password_hash = Column(String(256), nullable=False)


class AppStateDB(Base):
    __tablename__ = "app_state"

    key = Column(String(64), primary_key=True)
    value = Column(Text, nullable=False)


# ---------------------------------------------------------------------------
# Helpers Auth & Codes fixes
# ---------------------------------------------------------------------------
def _hash_password(raw: str) -> str:
    return hashlib.sha256(f"{AUTH_CODE_SECRET}:{raw}".encode("utf-8")).hexdigest()


def _generer_identifiant_bloc(nom_bloc: str, index_fallback: int) -> str:
    clean = "".join(ch for ch in nom_bloc.upper() if ch.isalnum())
    prefix = (clean[:4] or "BLOC").ljust(4, "X")
    digest = hashlib.sha256(nom_bloc.strip().upper().encode("utf-8")).hexdigest()[:3].upper()
    return f"{prefix}_{digest}" if digest else f"{prefix}_BLC{index_fallback:03d}"


def _generer_code_acces_fixe(nom_bloc: str) -> str:
    normalise = " ".join(nom_bloc.strip().upper().split())
    mac = (
        hmac.new(
            AUTH_CODE_SECRET.encode("utf-8"),
            normalise.encode("utf-8"),
            hashlib.sha256,
        )
        .hexdigest()[:4]
        .upper()
    )
    return f"BLK-{mac}"


def _marquer_initialisation_terminee(db: Session) -> None:
    etat = db.query(AppStateDB).filter(AppStateDB.key == "blocs_initialized").first()
    if not etat:
        db.add(AppStateDB(key="blocs_initialized", value="1"))
        db.commit()
    try:
        with open(SEED_MARKER_PATH, "w", encoding="utf-8") as f:
            f.write("1")
    except OSError:
        pass


def _deja_initialise(db: Session) -> bool:
    if db.query(AppStateDB).filter(AppStateDB.key == "blocs_initialized").first():
        return True
    return os.path.exists(SEED_MARKER_PATH)


def _assurer_user_bloc(db: Session, bloc: BlocDB) -> None:
    user = db.query(UserDB).filter(UserDB.username == bloc.identifiant_bloc).first()
    expected_hash = _hash_password(bloc.code_acces)
    if not user:
        db.add(
            UserDB(
                username=bloc.identifiant_bloc,
                role="bloc",
                password_hash=expected_hash,
            )
        )
        db.commit()
    elif user.password_hash != expected_hash:
        user.password_hash = expected_hash
        db.commit()


def _creer_ou_recuperer_bloc(db: Session, nom_bloc: str) -> BlocDB:
    nom_clean = " ".join(nom_bloc.strip().upper().split())
    if not nom_clean:
        raise HTTPException(status_code=400, detail="nom_bloc requis")

    existant = db.query(BlocDB).filter(BlocDB.nom_bloc == nom_clean).first()
    if existant:
        existant.code_acces = _generer_code_acces_fixe(nom_clean)
        existant.actif = True
        db.commit()
        db.refresh(existant)
        _assurer_user_bloc(db, existant)
        _marquer_initialisation_terminee(db)
        return existant

    count = db.query(BlocDB).count() + 1
    identifiant = _generer_identifiant_bloc(nom_clean, count)
    while db.query(BlocDB).filter(BlocDB.identifiant_bloc == identifiant).first():
        count += 1
        identifiant = f"{identifiant}_{count}"

    bloc = BlocDB(
        nom_bloc=nom_clean,
        identifiant_bloc=identifiant,
        code_acces=_generer_code_acces_fixe(nom_clean),
        actif=True,
    )
    db.add(bloc)
    db.commit()
    db.refresh(bloc)
    _assurer_user_bloc(db, bloc)
    _marquer_initialisation_terminee(db)
    return bloc


# ---------------------------------------------------------------------------
# Initialisation contrôlée (jamais de réinsertion silencieuse après suppression)
# ---------------------------------------------------------------------------
STARTUP_INIT_ERROR: Optional[str] = None

app = FastAPI(title="Serveur Affermissement")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup() -> None:
    global STARTUP_INIT_ERROR
    try:
        Base.metadata.create_all(bind=engine)
        db = SessionLocal()
        try:
            if (
                SEED_DEFAULT_BLOCS
                and not _deja_initialise(db)
                and db.query(BlocDB).count() == 0
            ):
                for nom in DEFAULT_BLOCS:
                    _creer_ou_recuperer_bloc(db, nom)
            _marquer_initialisation_terminee(db)
        finally:
            db.close()
        STARTUP_INIT_ERROR = None
    except Exception as exc:
        STARTUP_INIT_ERROR = str(exc)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Schémas & Routes
# ---------------------------------------------------------------------------
class BlocCreate(BaseModel):
    nom_bloc: str


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    identifiant: Optional[str] = None
    code_acces: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None

    @model_validator(mode="after")
    def _normaliser_champs(self):
        if not self.identifiant and self.username:
            self.identifiant = self.username
        if not self.code_acces and self.password:
            self.code_acces = self.password
        if not self.identifiant or not self.code_acces:
            raise ValueError("identifiant/code_acces (ou username/password) requis")
        return self


@app.get("/")
def health():
    return {
        "status": "ok",
        "message": "Serveur Affermissement actif",
        "pawapay_configured": bool(os.getenv("PAWAPAY_API_KEY")),
        "seed_default_blocs": SEED_DEFAULT_BLOCS,
        "startup_init_error": STARTUP_INIT_ERROR,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/blocs")
def lister_blocs(db: Session = Depends(get_db)):
    blocs = (
        db.query(BlocDB)
        .filter(BlocDB.actif.is_(True))
        .order_by(BlocDB.id.asc())
        .all()
    )
    return [
        {
            "id": b.id,
            "nom_bloc": b.nom_bloc,
            "identifiant_bloc": b.identifiant_bloc,
            "code_acces": b.code_acces,
        }
        for b in blocs
    ]


@app.post("/api/blocs")
def creer_bloc(payload: BlocCreate, db: Session = Depends(get_db)):
    bloc = _creer_ou_recuperer_bloc(db, payload.nom_bloc)
    return {
        "id": bloc.id,
        "nom_bloc": bloc.nom_bloc,
        "identifiant_bloc": bloc.identifiant_bloc,
        "code_acces": bloc.code_acces,
    }


@app.delete("/api/blocs/{bloc_id}")
def supprimer_bloc(bloc_id: int, db: Session = Depends(get_db)):
    bloc = db.query(BlocDB).filter(BlocDB.id == bloc_id).first()
    if not bloc:
        raise HTTPException(status_code=404, detail="Bloc introuvable")

    db.delete(bloc)
    db.commit()
    _marquer_initialisation_terminee(db)
    return {"deleted": True, "id": bloc_id}


@app.post("/api/blocs/reset-empty")
def vider_blocs_definitivement(db: Session = Depends(get_db)):
    db.query(BlocDB).delete()
    db.commit()
    _marquer_initialisation_terminee(db)
    return {"cleared": True}


@app.post("/api/login")
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    ident = (payload.identifiant or "").strip().upper()
    code = (payload.code_acces or "").strip().upper()

    bloc = (
        db.query(BlocDB)
        .filter(BlocDB.identifiant_bloc == ident, BlocDB.actif.is_(True))
        .first()
    )
    if not bloc:
        raise HTTPException(status_code=401, detail="Identifiant ou code incorrect")

    expected_code = _generer_code_acces_fixe(bloc.nom_bloc)
    if code != expected_code:
        raise HTTPException(status_code=401, detail="Identifiant ou code incorrect")

    _assurer_user_bloc(db, bloc)
    return {
        "status": "ok",
        "user_role": "bloc",
        "message": "Connexion réussie",
        "bloc_id": bloc.id,
        "nom_bloc": bloc.nom_bloc,
        "identifiant_bloc": bloc.identifiant_bloc,
    }
