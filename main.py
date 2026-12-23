import asyncio
import hashlib
import hmac
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, create_engine, text
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# ---------------------------------------------------------------------------
# Configuration DB (PostgreSQL via DATABASE_URL ; repli SQLite local si absent)
# ---------------------------------------------------------------------------
RAW_DATABASE_URL = os.getenv("DATABASE_URL", "").strip()

if RAW_DATABASE_URL:
    DATABASE_URL = (
        RAW_DATABASE_URL.replace("postgres://", "postgresql://", 1)
        if RAW_DATABASE_URL.startswith("postgres://")
        else RAW_DATABASE_URL
    )
    connect_args = {}
else:
    DATABASE_URL = "sqlite:///./affermissement.db"
    connect_args = {"check_same_thread": False}

engine = create_engine(
    DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

AUTH_CODE_SECRET = os.getenv("AUTH_CODE_SECRET", "dev-secret-change-me")
SEED_MARKER_PATH = "./.affermissement_blocs_seeded"

# ---------------------------------------------------------------------------
# Configuration PawaPay (Production) & Reversement Automatique
# ---------------------------------------------------------------------------
PAWAPAY_TOKEN = (
    os.getenv("PAWAPAY_API_KEY") or os.getenv("PAWAPAY_API_TOKEN") or ""
).strip()
PAWAPAY_BASE_URL = os.getenv(
    "PAWAPAY_BASE_URL", "https://api.pawapay.io"
).rstrip("/")
PAWAPAY_CALLBACK_URL = os.getenv(
    "PAWAPAY_CALLBACK_URL",
    "https://affermissement-production.up.railway.app/api/webhooks/pawapay",
).strip()

AUTO_PAYOUT_ENABLED = os.getenv("AUTO_PAYOUT_ENABLED", "true").lower() == "true"
AUTO_PAYOUT_MIN_CDF = Decimal(os.getenv("AUTO_PAYOUT_MIN_CDF", "1000"))
AUTO_PAYOUT_FEE_BUFFER_CDF = Decimal(os.getenv("AUTO_PAYOUT_FEE_BUFFER_CDF", "0"))
AUTO_PAYOUT_LOCK = asyncio.Lock()

OPERATEUR_TO_CORRESPONDENT = {
    "Airtel Money": "AIRTEL_COD",
    "AIRTEL_COD": "AIRTEL_COD",
    "Orange Money": "ORANGE_COD",
    "ORANGE_COD": "ORANGE_COD",
    "M-Pesa": "VODACOM_MPESA_COD",
    "VODACOM_MPESA_COD": "VODACOM_MPESA_COD",
    "AfriMoney": "AFRICELL_COD",
    "AFRICELL_COD": "AFRICELL_COD",
}

CORRIDORS_EN_INCIDENT = {"VODACOM_MPESA_COD"}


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
    payout_id = Column(String(64), nullable=True, index=True)
    statut = Column(String(40), default="EN_ATTENTE", nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


class ReversementDB(Base):
    __tablename__ = "reversements"

    id = Column(Integer, primary_key=True, index=True)
    payout_id = Column(String(64), unique=True, nullable=False, index=True)
    reference_paiement_id = Column(Integer, unique=True, nullable=True, index=True)
    bloc = Column(String(64), nullable=True, index=True)
    telephone_recepteur = Column(String(40), nullable=False)
    operateur = Column(String(64), nullable=False)
    correspondent = Column(String(64), nullable=False)
    montant = Column(String(64), nullable=False)
    devise = Column(String(16), default="CDF", nullable=False)
    statut = Column(String(40), default="SOUMIS", nullable=False)
    pawapay_raw_status = Column(String(64), nullable=True)
    failure_reason = Column(Text, nullable=True)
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


def _mapper_statut_payout(raw_status: Optional[str]) -> str:
    s = (raw_status or "").strip().upper()
    if s in ("COMPLETED", "ACCEPTED", "SUCCESS", "SUCCEEDED"):
        return "Validé"
    if s in ("FAILED", "REJECTED", "CANCELLED", "EXPIRED"):
        return "Échoué"
    return "EN_ATTENTE"


def _calculer_montant_net_payout(montant_depose: str) -> Decimal:
    montant = Decimal(_extraire_montant_numerique(montant_depose))
    return (montant - AUTO_PAYOUT_FEE_BUFFER_CDF).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )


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
        "payout_id": p.payout_id,
        "statut": p.statut,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _assurer_colonnes_reversement() -> None:
    if DATABASE_URL.startswith("sqlite"):
        with engine.begin() as conn:
            cols = [row[1] for row in conn.execute(text("PRAGMA table_info(paiements)"))]
            if "payout_id" not in cols:
                conn.execute(text("ALTER TABLE paiements ADD COLUMN payout_id VARCHAR(64)"))
    else:
        with engine.begin() as conn:
            conn.execute(
                text("ALTER TABLE paiements ADD COLUMN IF NOT EXISTS payout_id VARCHAR(64)")
            )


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
        _assurer_colonnes_reversement()
        db = SessionLocal()
        try:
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


class PayoutCreate(BaseModel):
    montant: str = Field(..., min_length=1)
    telephone_recepteur: str = Field(..., min_length=8)
    operateur: str = Field(..., min_length=1)
    devise: str = "CDF"
    bloc: Optional[str] = None
    reference_paiement_id: Optional[int] = None
    forcer_vodacom: bool = False


class PayoutResponse(BaseModel):
    payout_id: str
    statut: str
    montant: str
    devise: str
    telephone_recepteur: str
    operateur: str
    correspondent: str
    pawapay_raw_status: Optional[str] = None
    failure_reason: Optional[str] = None


# ---------------------------------------------------------------------------
# Routes Santé, Blocs & Auth
# ---------------------------------------------------------------------------
@app.get("/")
def health():
    return {
        "status": "ok",
        "message": "Serveur Affermissement actif",
        "pawapay_configured": bool(PAWAPAY_TOKEN),
        "pawapay_base_url": PAWAPAY_BASE_URL,
        "auto_payout_enabled": AUTO_PAYOUT_ENABLED,
        "auto_payout_min_cdf": str(AUTO_PAYOUT_MIN_CDF),
        "database_configured": bool(RAW_DATABASE_URL),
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
# Module Reversement Automatique PawaPay v2
# ---------------------------------------------------------------------------
def _enregistrer_reversement_fallback(
    db: Session,
    payload: PayoutCreate,
    payout_id: str,
    telephone: str,
    operateur_clean: str,
    correspondent: str,
    montant: str,
    devise: str,
    raw_status: str,
    failure_reason: str,
    statut_fallback: str = "Échoué",
) -> PayoutResponse:
    existant = (
        db.query(ReversementDB)
        .filter(ReversementDB.payout_id == payout_id)
        .first()
    )
    if existant:
        existant.statut = statut_fallback
        existant.pawapay_raw_status = raw_status
        existant.failure_reason = failure_reason
        db.commit()
        db.refresh(existant)
        row = existant
    else:
        row = ReversementDB(
            payout_id=payout_id,
            reference_paiement_id=payload.reference_paiement_id,
            bloc=payload.bloc,
            telephone_recepteur=telephone,
            operateur=operateur_clean,
            correspondent=correspondent,
            montant=montant,
            devise=devise,
            statut=statut_fallback,
            pawapay_raw_status=raw_status,
            failure_reason=failure_reason,
        )
        db.add(row)
        db.commit()
        db.refresh(row)

    return PayoutResponse(
        payout_id=row.payout_id,
        statut=row.statut,
        montant=row.montant,
        devise=row.devise,
        telephone_recepteur=row.telephone_recepteur,
        operateur=row.operateur,
        correspondent=row.correspondent,
        pawapay_raw_status=row.pawapay_raw_status,
        failure_reason=row.failure_reason,
    )


async def _executer_payout(
    payload: PayoutCreate,
    db: Session,
    raise_on_error: bool = True,
) -> PayoutResponse:
    operateur_clean = payload.operateur.strip()
    correspondent = OPERATEUR_TO_CORRESPONDENT.get(operateur_clean)
    if not correspondent:
        raise HTTPException(
            status_code=400, detail=f"Opérateur non supporté: {operateur_clean}"
        )

    if correspondent in CORRIDORS_EN_INCIDENT and not payload.forcer_vodacom:
        raise HTTPException(
            status_code=409,
            detail="Incident Vodacom RDC en cours sur PawaPay.",
        )

    if payload.reference_paiement_id is not None:
        existant = (
            db.query(ReversementDB)
            .filter(ReversementDB.reference_paiement_id == payload.reference_paiement_id)
            .first()
        )
        if existant:
            return PayoutResponse(
                payout_id=existant.payout_id,
                statut=existant.statut,
                montant=existant.montant,
                devise=existant.devise,
                telephone_recepteur=existant.telephone_recepteur,
                operateur=existant.operateur,
                correspondent=existant.correspondent,
                pawapay_raw_status=existant.pawapay_raw_status,
                failure_reason=existant.failure_reason,
            )

    montant = _extraire_montant_numerique(payload.montant)
    devise = (payload.devise or "CDF").strip().upper()
    telephone = _normaliser_telephone_rdc(payload.telephone_recepteur)
    payout_id = str(uuid.uuid4())

    if not PAWAPAY_TOKEN:
        if raise_on_error:
            raise HTTPException(status_code=500, detail="PAWAPAY_API_KEY manquante")
        return _enregistrer_reversement_fallback(
            db=db,
            payload=payload,
            payout_id=payout_id,
            telephone=telephone,
            operateur_clean=operateur_clean,
            correspondent=correspondent,
            montant=montant,
            devise=devise,
            raw_status="MISSING_TOKEN",
            failure_reason="PAWAPAY_API_KEY manquante",
            statut_fallback="EN_ATTENTE_ACTIVATION",
        )

    body = {
        "payoutId": payout_id,
        "amount": montant,
        "currency": devise,
        "recipient": {
            "type": "MMO",
            "accountDetails": {
                "phoneNumber": telephone,
                "provider": correspondent,
            },
        },
        "metadata": [
            {"source": "affermissement_auto_payout"},
            {"bloc": payload.bloc or ""},
            {"reference_paiement_id": str(payload.reference_paiement_id or "")},
        ],
    }
    headers = {
        "Authorization": f"Bearer {PAWAPAY_TOKEN}",
        "Content-Type": "application/json",
    }
    if PAWAPAY_CALLBACK_URL:
        headers["X-Callback-URL"] = PAWAPAY_CALLBACK_URL

    try:
        async with httpx.AsyncClient(timeout=25) as client:
            res = await client.post(
                f"{PAWAPAY_BASE_URL}/v2/payouts", headers=headers, json=body
            )
    except httpx.HTTPError as exc:
        err_msg = f"Erreur réseau PawaPay Payout: {exc}"
        print("PAWAPAY_PAYOUT_NET_ERR=", err_msg, flush=True)
        if raise_on_error:
            raise HTTPException(status_code=502, detail=err_msg)
        return _enregistrer_reversement_fallback(
            db=db,
            payload=payload,
            payout_id=payout_id,
            telephone=telephone,
            operateur_clean=operateur_clean,
            correspondent=correspondent,
            montant=montant,
            devise=devise,
            raw_status="NETWORK_ERROR",
            failure_reason=err_msg[:1000],
            statut_fallback="EN_ATTENTE_ACTIVATION",
        )

    if res.status_code not in (200, 201, 202):
        err_text = res.text[:1000]
        print("PAWAPAY_PAYOUT_ERR=", res.status_code, err_text, flush=True)
        if raise_on_error:
            raise HTTPException(
                status_code=502,
                detail=f"Erreur PawaPay Payout ({res.status_code}): {res.text}",
            )
        statut_fallback = (
            "EN_ATTENTE_ACTIVATION"
            if res.status_code == 403 and "PAYOUTS_NOT_ALLOWED" in err_text
            else "Échoué"
        )
        return _enregistrer_reversement_fallback(
            db=db,
            payload=payload,
            payout_id=payout_id,
            telephone=telephone,
            operateur_clean=operateur_clean,
            correspondent=correspondent,
            montant=montant,
            devise=devise,
            raw_status=f"HTTP_{res.status_code}",
            failure_reason=err_text,
            statut_fallback=statut_fallback,
        )

    data = res.json() if res.content else {}
    raw_status = data.get("status") or "ACCEPTED"
    statut = _mapper_statut_payout(raw_status)
    failure_reason = (
        data.get("failureReason", {}).get("failureMessage")
        if isinstance(data.get("failureReason"), dict)
        else None
    )

    row = ReversementDB(
        payout_id=payout_id,
        reference_paiement_id=payload.reference_paiement_id,
        bloc=payload.bloc,
        telephone_recepteur=telephone,
        operateur=operateur_clean,
        correspondent=correspondent,
        montant=montant,
        devise=devise,
        statut=statut,
        pawapay_raw_status=raw_status,
        failure_reason=failure_reason,
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    return PayoutResponse(
        payout_id=row.payout_id,
        statut=row.statut,
        montant=row.montant,
        devise=row.devise,
        telephone_recepteur=row.telephone_recepteur,
        operateur=row.operateur,
        correspondent=row.correspondent,
        pawapay_raw_status=row.pawapay_raw_status,
        failure_reason=row.failure_reason,
    )


async def _declencher_payout_automatique_si_eligible(
    db: Session,
    paiement: PaiementDB,
) -> Optional[str]:
    if not AUTO_PAYOUT_ENABLED:
        return None
    if paiement.payout_id:
        return paiement.payout_id

    existant = (
        db.query(ReversementDB)
        .filter(ReversementDB.reference_paiement_id == paiement.id)
        .first()
    )
    if existant:
        paiement.payout_id = existant.payout_id
        db.commit()
        return existant.payout_id

    if (paiement.devise or "CDF").strip().upper() != "CDF":
        return None
    if not paiement.telephone_recepteur:
        return None

    correspondent = OPERATEUR_TO_CORRESPONDENT.get((paiement.operateur or "").strip())
    if not correspondent or correspondent in CORRIDORS_EN_INCIDENT:
        return None

    montant_net = _calculer_montant_net_payout(str(paiement.montant))
    if montant_net <= 0 or montant_net < AUTO_PAYOUT_MIN_CDF:
        return None

    async with AUTO_PAYOUT_LOCK:
        db.refresh(paiement)
        if paiement.payout_id:
            return paiement.payout_id

        try:
            res = await _executer_payout(
                PayoutCreate(
                    montant=str(montant_net),
                    telephone_recepteur=paiement.telephone_recepteur,
                    operateur=correspondent,
                    devise=paiement.devise or "CDF",
                    bloc=paiement.bloc,
                    reference_paiement_id=paiement.id,
                    forcer_vodacom=False,
                ),
                db,
                raise_on_error=False,
            )
            paiement.payout_id = res.payout_id
            db.commit()
            return res.payout_id
        except Exception as exc:
            print("AUTO_PAYOUT_ERR=", exc, flush=True)
            return None


def _appliquer_webhook_payout(db: Session, payload: dict) -> None:
    payout_id = payload.get("payoutId") or payload.get("id")
    if not payout_id:
        return
    row = db.query(ReversementDB).filter(ReversementDB.payout_id == payout_id).first()
    if not row:
        return
    raw_status = payload.get("status")
    if raw_status:
        row.pawapay_raw_status = raw_status
        nouveau_statut = _mapper_statut_payout(raw_status)
        if not (row.statut == "Validé" and nouveau_statut == "Échoué"):
            row.statut = nouveau_statut
    if isinstance(payload.get("failureReason"), dict):
        row.failure_reason = payload["failureReason"].get("failureMessage")
    db.commit()


@app.post("/api/payouts", response_model=PayoutResponse, status_code=status.HTTP_201_CREATED)
async def creer_payout(payload: PayoutCreate, db: Session = Depends(get_db)):
    return await _executer_payout(payload, db, raise_on_error=True)


@app.get("/api/payouts/{payout_id}", response_model=PayoutResponse)
async def consulter_payout(payout_id: str, db: Session = Depends(get_db)):
    row = db.query(ReversementDB).filter(ReversementDB.payout_id == payout_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Reversement introuvable")
    return PayoutResponse(
        payout_id=row.payout_id,
        statut=row.statut,
        montant=row.montant,
        devise=row.devise,
        telephone_recepteur=row.telephone_recepteur,
        operateur=row.operateur,
        correspondent=row.correspondent,
        pawapay_raw_status=row.pawapay_raw_status,
        failure_reason=row.failure_reason,
    )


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
                ancien_statut = paiement.statut
                if raw_status in ("COMPLETED", "ACCEPTED"):
                    paiement.statut = "Validé"
                    db.commit()
                    db.refresh(paiement)
                    if ancien_statut != "Validé":
                        await _declencher_payout_automatique_si_eligible(db, paiement)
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
        metadata_items = [
            {"bloc": bloc_clean},
            {"nom_payeur": paiement.nom_payeur},
            {"type_contribution": paiement.type_contribution[:22]},
        ]
        if paiement.telephone_recepteur:
            metadata_items.append(
                {"telephone_recepteur": paiement.telephone_recepteur}
            )

        pawapay_body = {
            "depositId": deposit_id,
            "amount": amount,
            "currency": paiement.devise,
            "payer": {
                "type": "MMO",
                "accountDetails": {
                    "phoneNumber": msisdn,
                    "provider": correspondent,
                },
            },
            "metadata": metadata_items,
        }

        headers = {
            "Authorization": f"Bearer {PAWAPAY_TOKEN}",
            "Content-Type": "application/json",
        }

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
            print("PAWAPAY_ERR_BODY=", res.status_code, res.text, flush=True)
            paiement.statut = "ÉCHEC"
            db.commit()
            raise HTTPException(
                status_code=502,
                detail=f"Erreur PawaPay ({res.status_code}) : {res.text}",
            )

    return _paiement_to_dict(paiement)


@app.patch("/api/paiements/{paiement_id}/statut")
async def mettre_a_jour_statut_paiement(
    paiement_id: int,
    statut: str,
    reference: Optional[str] = None,
    db: Session = Depends(get_db),
):
    paiement = db.query(PaiementDB).filter(PaiementDB.id == paiement_id).first()
    if not paiement:
        raise HTTPException(status_code=404, detail="Paiement introuvable")
    ancien_statut = paiement.statut
    paiement.statut = statut.strip()
    if reference:
        paiement.code_confirmation = reference.strip()
    db.commit()
    db.refresh(paiement)
    if ancien_statut != "Validé" and paiement.statut == "Validé":
        await _declencher_payout_automatique_si_eligible(db, paiement)
    return _paiement_to_dict(paiement)


@app.post("/api/webhooks/pawapay")
async def webhook_pawapay(request: Request, db: Session = Depends(get_db)):
    try:
        data = await request.json()
    except Exception:
        return {"status": "ignored", "reason": "invalid_json"}

    print("PAWAPAY_WEBHOOK_BODY=", data, flush=True)

    payload = (
        data.get("data")
        if isinstance(data, dict) and isinstance(data.get("data"), dict)
        else (data if isinstance(data, dict) else {})
    )
    checkout_id = payload.get("checkoutId") or (
        data.get("checkoutId") if isinstance(data, dict) else None
    )
    refund_id = payload.get("refundId") or (
        data.get("refundId") if isinstance(data, dict) else None
    )
    payout_id = payload.get("payoutId") or (
        data.get("payoutId") if isinstance(data, dict) else None
    )
    deposit_id = payload.get("depositId") or (
        data.get("depositId") if isinstance(data, dict) else None
    )
    status_val = (
        payload.get("status")
        or (data.get("status") if isinstance(data, dict) else None)
        or ""
    ).strip().upper()

    if payout_id and not deposit_id:
        _appliquer_webhook_payout(db, payload)
        return {
            "status": "received_payout",
            "payoutId": payout_id,
            "rawStatus": status_val,
        }

    if checkout_id and not deposit_id:
        return {
            "status": "received_checkout",
            "checkoutId": checkout_id,
            "rawStatus": status_val,
        }

    if refund_id and not deposit_id:
        return {
            "status": "received_refund",
            "refundId": refund_id,
            "rawStatus": status_val,
        }

    if not deposit_id:
        return {"status": "ignored", "reason": "missing_deposit_id"}

    paiement = (
        db.query(PaiementDB)
        .filter(PaiementDB.pawapay_deposit_id == deposit_id)
        .first()
    )
    if not paiement:
        return {"status": "ignored", "depositId": deposit_id}

    ancien_statut = paiement.statut
    if status_val in ("COMPLETED", "ACCEPTED"):
        paiement.statut = "Validé"
    elif status_val in ("FAILED", "REJECTED"):
        paiement.statut = "Échoué"
    elif status_val:
        paiement.statut = status_val

    db.commit()
    db.refresh(paiement)

    auto_payout_id = None
    if ancien_statut != "Validé" and paiement.statut == "Validé":
        auto_payout_id = await _declencher_payout_automatique_si_eligible(db, paiement)

    return {
        "status": "ok",
        "depositId": deposit_id,
        "statut": paiement.statut,
        "payout_id": auto_payout_id,
    }
