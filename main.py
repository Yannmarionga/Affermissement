import hashlib
import hmac
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, create_engine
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
# Configuration PawaPay
# ---------------------------------------------------------------------------
PAWAPAY_TOKEN = (
    os.getenv("PAWAPAY_API_KEY") or os.getenv("PAWAPAY_API_TOKEN") or ""
).strip()
PAWAPAY_BASE_URL = os.getenv(
    "PAWAPAY_BASE_URL", "https://api.sandbox.pawapay.io"
).rstrip("/")
PAWAPAY_CALLBACK_URL = os.getenv(
    "PAWAPAY_CALLBACK_URL",
    "https://affermissement-production.up.railway.app/api/webhooks/pawapay",
).strip()

print(
    "PAWAPAY_BASE_URL=",
    PAWAPAY_BASE_URL,
    "TOKEN_LEN=",
    len(PAWAPAY_TOKEN),
    "PREFIX=",
    PAWAPAY_TOKEN[:8],
    flush=True,
)

OPERATEUR_TO_CORRESPONDENT = {
    "Airtel Money": "AIRTEL_COD",
    "Orange Money": "ORANGE_COD",
    "M-Pesa": "VODACOM_MPESA_COD",
    "AfriMoney": "AFRICELL_COD",
}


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


class PaiementDB(Base):
    __tablename__ = "paiements"

    id = Column(Integer, primary_key=True, index=True)
    bloc = Column(String(64), nullable=False, index=True)
    nom_bloc = Column(String(160), nullable=True)
    nom_payeur = Column(String(160), nullable=False)
    type_contribution = Column(String(120), nullable=False)
    mois = Column(String(200), nullable=False)
    montant = Column(String(64), nullable=False)
    devise = Column(String(16), default="CDF", nullable=False)
    operateur = Column(String(64), nullable=False)
    telephone = Column(String(40), nullable=False)
    telephone_recepteur = Column(String(40), nullable=True)
    code_confirmation = Column(String(120), nullable=True)
    pawapay_deposit_id = Column(String(64), unique=True, nullable=True, index=True)
    statut = Column(String(40), default="EN_ATTENTE", nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


# ---------------------------------------------------------------------------
# Helpers Auth, Codes fixes & PawaPay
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


def _normaliser_telephone_rdc(tel: str) -> str:
    digits = "".join(ch for ch in tel if ch.isdigit())
    if digits.startswith("243"):
        return digits
    if digits.startswith("0"):
        return "243" + digits[1:]
    return digits


def _extraire_montant_numerique(montant_str: str) -> str:
    netto = (
        montant_str.upper()
        .replace("CDF", "")
        .replace("USD", "")
        .replace(",", ".")
        .strip()
    )
    return netto.split()[0] if netto else "0"


def _paiement_to_dict(p: PaiementDB) -> dict:
    return {
        "id": p.id,
        "bloc": p.bloc,
        "nom_bloc": p.nom_bloc,
        "nom_payeur": p.nom_payeur,
        "type_contribution": p.type_contribution,
        "mois": p.mois,
        "montant": p.montant,
        "devise": p.devise,
        "operateur": p.operateur,
        "telephone": p.telephone,
        "telephone_recepteur": p.telephone_recepteur,
        "code_confirmation": p.code_confirmation,
        "pawapay_deposit_id": p.pawapay_deposit_id,
        "deposit_id": p.pawapay_deposit_id,
        "statut": p.statut,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


# ---------------------------------------------------------------------------
# Initialisation contrôlée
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
# Schémas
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


class PaiementCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    bloc: str = Field(..., min_length=1)
    nom_bloc: Optional[str] = None
    nom_payeur: str = Field(..., min_length=1)
    type_contribution: str = Field(..., min_length=1)
    mois: str = Field(..., min_length=1)
    montant: str = Field(..., min_length=1)
    code_confirmation: Optional[str] = None
    telephone: str = Field(..., min_length=1)
    telephone_recepteur: Optional[str] = None
    operateur: str = Field(..., min_length=1)
    devise: str = "CDF"


# ---------------------------------------------------------------------------
# Routes Santé, Blocs & Auth
# ---------------------------------------------------------------------------
@app.get("/")
def health():
    return {
        "status": "ok",
        "message": "Serveur Affermissement actif",
        "pawapay_configured": bool(PAWAPAY_TOKEN),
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


# ---------------------------------------------------------------------------
# Routes Paiements, Statut & Webhook PawaPay
# ---------------------------------------------------------------------------
@app.get("/api/paiements/{bloc}")
def lister_paiements(bloc: str, db: Session = Depends(get_db)):
    cible = bloc.strip().upper()
    query = db.query(PaiementDB)
    if cible != "ALL":
        query = query.filter(PaiementDB.bloc == cible)
    paiements = query.order_by(PaiementDB.id.desc()).all()
    return [_paiement_to_dict(p) for p in paiements]


@app.get("/api/paiements/statut/{deposit_id}")
async def statut_paiement(deposit_id: str, db: Session = Depends(get_db)):
    paiement = (
        db.query(PaiementDB)
        .filter(PaiementDB.pawapay_deposit_id == deposit_id)
        .first()
    )
    if not paiement:
        raise HTTPException(status_code=404, detail="Transaction introuvable")

    if PAWAPAY_TOKEN and paiement.statut.upper() in (
        "EN_ATTENTE",
        "PENDING",
        "ÉCHEC",
        "ÉCHOUÉ",
    ):
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                res = await client.get(
                    f"{PAWAPAY_BASE_URL}/v2/deposits/{deposit_id}",
                    headers={"Authorization": f"Bearer {PAWAPAY_TOKEN}"},
                )
            if res.status_code == 200:
                body = res.json()
                data = body.get("data") if isinstance(body, dict) else None
                raw_status = (
                    (data.get("status") if isinstance(data, dict) else body.get("status"))
                    or ""
                ).upper()
                if raw_status in ("COMPLETED", "ACCEPTED"):
                    paiement.statut = "Validé"
                    db.commit()
                    db.refresh(paiement)
                elif raw_status in ("FAILED", "REJECTED"):
                    paiement.statut = "Échoué"
                    db.commit()
                    db.refresh(paiement)
        except httpx.HTTPError:
            pass

    return _paiement_to_dict(paiement)


@app.post("/api/paiements", status_code=201)
async def creer_paiement(payload: PaiementCreate, db: Session = Depends(get_db)):
    correspondent = OPERATEUR_TO_CORRESPONDENT.get(payload.operateur.strip())
    if not correspondent:
        raise HTTPException(
            status_code=400, detail="Opérateur Mobile Money non supporté"
        )

    deposit_id = str(uuid.uuid4())
    bloc_clean = payload.bloc.strip().upper()
    msisdn = _normaliser_telephone_rdc(payload.telephone)
    amount = _extraire_montant_numerique(payload.montant)

    paiement = PaiementDB(
        bloc=bloc_clean,
        nom_bloc=(payload.nom_bloc or "").strip() or None,
        nom_payeur=payload.nom_payeur.strip(),
        type_contribution=payload.type_contribution.strip(),
        mois=payload.mois.strip(),
        montant=payload.montant.strip(),
        devise=payload.devise.strip().upper() or "CDF",
        operateur=payload.operateur.strip(),
        telephone=payload.telephone.strip(),
        telephone_recepteur=(payload.telephone_recepteur or "").strip() or None,
        code_confirmation=payload.code_confirmation or f"PAWAPAY-{deposit_id[:8]}",
        pawapay_deposit_id=deposit_id,
        statut="EN_ATTENTE",
    )
    db.add(paiement)
    db.commit()
    db.refresh(paiement)

    if PAWAPAY_TOKEN:
        pawapay_body = {
            "depositId": deposit_id,
            "amount": amount,
            "currency": paiement.devise,
            "correspondent": correspondent,
            "payer": {
                "type": "MSISDN",
                "address": {"value": msisdn},
            },
            "customerTimestamp": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "statementDescription": paiement.type_contribution[:22],
            "metadata": [
                {"bloc": bloc_clean},
                {"nom_payeur": paiement.nom_payeur},
                *(
                    [{"telephone_recepteur": paiement.telephone_recepteur}]
                    if paiement.telephone_recepteur
                    else []
                ),
            ],
        }
        if PAWAPAY_CALLBACK_URL:
            pawapay_body["callbackUrl"] = PAWAPAY_CALLBACK_URL

        headers = {
            "Authorization": f"Bearer {PAWAPAY_TOKEN}",
            "Content-Type": "application/json",
        }
        print(
            "PAWAPAY_REQ_DEBUG=",
            list(headers.keys()),
            "LEN=",
            len(PAWAPAY_TOKEN),
            "PREFIX=",
            headers["Authorization"][:17],
            flush=True,
        )

        try:
            async with httpx.AsyncClient(timeout=20) as client:
                res = await client.post(
                    f"{PAWAPAY_BASE_URL}/v2/deposits",
                    headers=headers,
                    json=pawapay_body,
                )
        except httpx.HTTPError as exc:
            paiement.statut = "ÉCHEC"
            db.commit()
            raise HTTPException(
                status_code=502,
                detail=f"Erreur réseau PawaPay : {exc}",
            )

        if res.status_code not in (200, 201, 202):
            paiement.statut = "ÉCHEC"
            db.commit()
            raise HTTPException(
                status_code=502,
                detail=f"Erreur PawaPay ({res.status_code}) : {res.text}",
            )

    return _paiement_to_dict(paiement)


@app.patch("/api/paiements/{paiement_id}/statut")
def mettre_a_jour_statut_paiement(
    paiement_id: int,
    statut: str,
    reference: Optional[str] = None,
    db: Session = Depends(get_db),
):
    paiement = db.query(PaiementDB).filter(PaiementDB.id == paiement_id).first()
    if not paiement:
        raise HTTPException(status_code=404, detail="Paiement introuvable")
    paiement.statut = statut.strip()
    if reference:
        paiement.code_confirmation = reference.strip()
    db.commit()
    db.refresh(paiement)
    return _paiement_to_dict(paiement)


@app.post("/api/webhooks/pawapay")
async def webhook_pawapay(request: Request, db: Session = Depends(get_db)):
    data = await request.json()
    deposit_id = data.get("depositId")
    status = (data.get("status") or "").strip().upper()

    if not deposit_id:
        raise HTTPException(status_code=400, detail="depositId manquant")

    paiement = (
        db.query(PaiementDB)
        .filter(PaiementDB.pawapay_deposit_id == deposit_id)
        .first()
    )
    if not paiement:
        return {"status": "ignored", "depositId": deposit_id}

    if status in ("COMPLETED", "ACCEPTED"):
        paiement.statut = "Validé"
    elif status in ("FAILED", "REJECTED"):
        paiement.statut = "Échoué"
    else:
        paiement.statut = status or "EN_ATTENTE"

    db.commit()
    return {"status": "ok", "depositId": deposit_id, "statut": paiement.statut}
