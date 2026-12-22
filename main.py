import asyncio
import os
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Integer, String, Text, create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# ---------------------------------------------------------------------------
# Configuration (Railway / Environnement)
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./affermissement.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

PAWAPAY_BASE_URL = os.getenv("PAWAPAY_BASE_URL", "https://api.pawapay.io").rstrip("/")
PAWAPAY_TOKEN = os.getenv("PAWAPAY_API_KEY", "").strip()
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "").strip()
PUBLIC_WEBHOOK_URL = os.getenv("PUBLIC_WEBHOOK_URL", "").strip()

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
    "Vodacom": "VODACOM_MPESA_COD",
    "VODACOM_MPESA_COD": "VODACOM_MPESA_COD",
}

CORRIDORS_EN_INCIDENT = {"VODACOM_MPESA_COD"}

# ---------------------------------------------------------------------------
# Base de données (SQLAlchemy)
# ---------------------------------------------------------------------------
connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class PaiementDB(Base):
    __tablename__ = "paiements"

    id = Column(Integer, primary_key=True, index=True)
    pawapay_deposit_id = Column(String(64), unique=True, index=True, nullable=True)
    nom_payeur = Column(String(120), nullable=True)
    type_contribution = Column(String(120), nullable=True)
    bloc = Column(String(120), nullable=True, index=True)
    telephone_payeur = Column(String(24), nullable=True)
    telephone_recepteur = Column(String(24), nullable=True)
    operateur = Column(String(50), nullable=True)
    operateur_recepteur = Column(String(50), nullable=True)
    montant = Column(String(32), nullable=False)
    devise = Column(String(10), nullable=False, default="CDF")
    statut = Column(String(32), nullable=False, default="EN_ATTENTE")
    payout_id = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class ReversementDB(Base):
    __tablename__ = "reversements"

    id = Column(Integer, primary_key=True, index=True)
    payout_id = Column(String(64), unique=True, index=True, nullable=False)
    reference_paiement_id = Column(Integer, unique=True, nullable=True, index=True)
    bloc = Column(String(120), nullable=True, index=True)
    telephone_recepteur = Column(String(24), nullable=False)
    operateur = Column(String(50), nullable=False)
    correspondent = Column(String(50), nullable=False)
    montant = Column(String(32), nullable=False)
    devise = Column(String(10), nullable=False, default="CDF")
    statut = Column(String(32), nullable=False, default="SOUMIS")
    pawapay_raw_status = Column(String(64), nullable=True)
    failure_reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ---------------------------------------------------------------------------
# Helpers métier RDC
# ---------------------------------------------------------------------------
def extraire_montant_numerique(montant_raw: str) -> str:
    cleaned = str(montant_raw).replace(",", ".").strip()
    match = re.search(r"\d+(?:\.\d{1,2})?", cleaned)
    if not match:
        raise HTTPException(status_code=400, detail="Montant invalide")
    val = Decimal(match.group(0))
    if val <= 0:
        raise HTTPException(status_code=400, detail="Le montant doit être supérieur à 0")
    return f"{val:.2f}" if "." in match.group(0) else str(int(val))


def normaliser_telephone_rdc(telephone: str) -> str:
    digits = re.sub(r"\D", "", telephone or "")
    if digits.startswith("243") and len(digits) == 12:
        return digits
    if digits.startswith("0") and len(digits) == 10:
        return "243" + digits[1:]
    if len(digits) == 9:
        return "243" + digits
    raise HTTPException(status_code=400, detail="Numéro RDC invalide (attendu: 08x/09x/081... ou 243...)")


def verifier_admin_key(x_admin_key: Optional[str] = Header(default=None)):
    if ADMIN_API_KEY and x_admin_key != ADMIN_API_KEY:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Clé admin invalide")


def mapper_statut_deposit(raw_status: Optional[str]) -> str:
    s = (raw_status or "").upper()
    if s in {"COMPLETED", "ACCEPTED", "SUCCESS", "SUCCEEDED"}:
        return "Validé"
    if s in {"FAILED", "REJECTED", "CANCELLED", "EXPIRED"}:
        return "Échoué"
    return "EN_ATTENTE"


def mapper_statut_payout(raw_status: Optional[str]) -> str:
    s = (raw_status or "").upper()
    if s in {"COMPLETED", "ACCEPTED", "SUCCESS", "SUCCEEDED"}:
        return "Validé"
    if s in {"FAILED", "REJECTED", "CANCELLED", "EXPIRED"}:
        return "Échoué"
    return "EN_ATTENTE"


def calculer_montant_net_payout(montant_depose: str) -> Decimal:
    montant = Decimal(extraire_montant_numerique(montant_depose))
    return (montant - AUTO_PAYOUT_FEE_BUFFER_CDF).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


# ---------------------------------------------------------------------------
# Schémas Pydantic
# ---------------------------------------------------------------------------
class PaiementCreate(BaseModel):
    nom_payeur: Optional[str] = None
    type_contribution: Optional[str] = None
    bloc: Optional[str] = None
    operateur: str = Field(..., min_length=1)
    telephone_payeur: str = Field(..., min_length=8)
    telephone_recepteur: Optional[str] = None
    operateur_recepteur: Optional[str] = None
    montant: str = Field(..., min_length=1)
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
# Application FastAPI + CORS
# ---------------------------------------------------------------------------
app = FastAPI(title="Affermissement Backend")

cors_origins_env = os.getenv("CORS_ALLOW_ORIGINS", "*").strip()
allow_origins = (
    ["*"]
    if cors_origins_env == "*"
    else [o.strip() for o in cors_origins_env.split(",") if o.strip()]
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    return {"status": "ok", "auto_payout_enabled": AUTO_PAYOUT_ENABLED}


@app.post("/api/paiements", status_code=status.HTTP_201_CREATED)
async def creer_paiement(payload: PaiementCreate, db: Session = Depends(get_db)):
    if not PAWAPAY_TOKEN:
        raise HTTPException(status_code=500, detail="PAWAPAY_API_KEY manquante sur le serveur")

    operateur_clean = payload.operateur.strip()
    correspondent = OPERATEUR_TO_CORRESPONDENT.get(operateur_clean)
    if not correspondent:
        raise HTTPException(status_code=400, detail=f"Opérateur non supporté: {operateur_clean}")

    telephone_payeur = normaliser_telephone_rdc(payload.telephone_payeur)
    telephone_recepteur = (
        normaliser_telephone_rdc(payload.telephone_recepteur)
        if payload.telephone_recepteur
        else None
    )
    montant = extraire_montant_numerique(payload.montant)
    devise = (payload.devise or "CDF").strip().upper()
    deposit_id = str(uuid.uuid4())

    body = {
        "depositId": deposit_id,
        "amount": montant,
        "currency": devise,
        "payer": {
            "type": "MMO",
            "accountDetails": {
                "phoneNumber": telephone_payeur,
                "provider": correspondent,
            },
        },
        "metadata": [
            {"source": "affermissement_deposit"},
            {"bloc": payload.bloc or ""},
            {"nom_payeur": payload.nom_payeur or ""},
        ],
    }

    headers = {
        "Authorization": f"Bearer {PAWAPAY_TOKEN}",
        "Content-Type": "application/json",
    }
    if PUBLIC_WEBHOOK_URL:
        headers["X-Callback-URL"] = PUBLIC_WEBHOOK_URL

    async with httpx.AsyncClient(timeout=25) as client:
        res = await client.post(f"{PAWAPAY_BASE_URL}/v2/deposits", headers=headers, json=body)

    if res.status_code not in (200, 201, 202):
        raise HTTPException(
            status_code=502,
            detail=f"Erreur PawaPay Deposit ({res.status_code}): {res.text}",
        )

    data = res.json() if res.content else {}
    statut = mapper_statut_deposit(data.get("status") or "ACCEPTED")

    paiement = PaiementDB(
        pawapay_deposit_id=deposit_id,
        nom_payeur=payload.nom_payeur,
        type_contribution=payload.type_contribution,
        bloc=payload.bloc,
        telephone_payeur=telephone_payeur,
        telephone_recepteur=telephone_recepteur,
        operateur=operateur_clean,
        operateur_recepteur=payload.operateur_recepteur or operateur_clean,
        montant=montant,
        devise=devise,
        statut=statut,
    )
    db.add(paiement)
    db.commit()
    db.refresh(paiement)

    return {
        "id": paiement.id,
        "deposit_id": paiement.pawapay_deposit_id,
        "statut": paiement.statut,
        "montant": paiement.montant,
        "devise": paiement.devise,
    }


@app.get("/api/paiements")
def lister_paiements(limit: int = 50, db: Session = Depends(get_db)):
    rows = (
        db.query(PaiementDB)
        .order_by(PaiementDB.id.desc())
        .limit(min(max(limit, 1), 200))
        .all()
    )
    return [
        {
            "id": r.id,
            "deposit_id": r.pawapay_deposit_id,
            "nom_payeur": r.nom_payeur,
            "type_contribution": r.type_contribution,
            "bloc": r.bloc,
            "telephone_payeur": r.telephone_payeur,
            "telephone_recepteur": r.telephone_recepteur,
            "operateur": r.operateur,
            "montant": r.montant,
            "devise": r.devise,
            "statut": r.statut,
            "payout_id": r.payout_id,
        }
        for r in rows
    ]


async def _executer_payout(payload: PayoutCreate, db: Session) -> PayoutResponse:
    if not PAWAPAY_TOKEN:
        raise HTTPException(status_code=500, detail="PAWAPAY_API_KEY manquante sur le serveur")

    operateur_clean = payload.operateur.strip()
    correspondent = OPERATEUR_TO_CORRESPONDENT.get(operateur_clean)
    if not correspondent:
        raise HTTPException(status_code=400, detail=f"Opérateur non supporté: {operateur_clean}")

    if correspondent in CORRIDORS_EN_INCIDENT and not payload.forcer_vodacom:
        raise HTTPException(
            status_code=409,
            detail="Incident Vodacom RDC en cours sur PawaPay. Utilisez Airtel Money / Orange Money.",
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

    montant = extraire_montant_numerique(payload.montant)
    devise = (payload.devise or "CDF").strip().upper()
    telephone = normaliser_telephone_rdc(payload.telephone_recepteur)
    payout_id = str(uuid.uuid4())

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
            {"source": "affermissement_payout"},
            {"bloc": payload.bloc or ""},
            {"reference_paiement_id": str(payload.reference_paiement_id or "")},
        ],
    }

    headers = {
        "Authorization": f"Bearer {PAWAPAY_TOKEN}",
        "Content-Type": "application/json",
    }
    if PUBLIC_WEBHOOK_URL:
        headers["X-Callback-URL"] = PUBLIC_WEBHOOK_URL

    async with httpx.AsyncClient(timeout=25) as client:
        res = await client.post(f"{PAWAPAY_BASE_URL}/v2/payouts", headers=headers, json=body)

    if res.status_code not in (200, 201, 202):
        raise HTTPException(
            status_code=502,
            detail=f"Erreur PawaPay Payout ({res.status_code}): {res.text}",
        )

    data = res.json() if res.content else {}
    raw_status = data.get("status") or "ACCEPTED"
    statut = mapper_statut_payout(raw_status)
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


@app.post("/api/payouts", response_model=PayoutResponse, status_code=status.HTTP_201_CREATED)
async def creer_payout(
    payload: PayoutCreate,
    db: Session = Depends(get_db),
    _: None = Depends(verifier_admin_key),
):
    return await _executer_payout(payload, db)


@app.get("/api/payouts/{payout_id}", response_model=PayoutResponse)
async def consulter_payout(
    payout_id: str,
    db: Session = Depends(get_db),
    _: None = Depends(verifier_admin_key),
):
    row = db.query(ReversementDB).filter(ReversementDB.payout_id == payout_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Reversement introuvable")

    if PAWAPAY_TOKEN and row.statut not in {"Validé", "Échoué"}:
        async with httpx.AsyncClient(timeout=20) as client:
            res = await client.get(
                f"{PAWAPAY_BASE_URL}/v2/payouts/{payout_id}",
                headers={"Authorization": f"Bearer {PAWAPAY_TOKEN}"},
            )
        if res.status_code == 200:
            payload = res.json()
            item = payload.get("data", payload)
            raw_status = item.get("status")
            if raw_status:
                row.pawapay_raw_status = raw_status
                mapped = mapper_statut_payout(raw_status)
                if row.statut != "Validé":
                    row.statut = mapped
                if isinstance(item.get("failureReason"), dict):
                    row.failure_reason = item["failureReason"].get("failureMessage")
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


def appliquer_webhook_payout(db: Session, payload: dict) -> bool:
    payout_id = payload.get("payoutId") or payload.get("id")
    if not payout_id:
        return False

    row = db.query(ReversementDB).filter(ReversementDB.payout_id == payout_id).first()
    if not row:
        return False

    raw_status = payload.get("status")
    if raw_status:
        row.pawapay_raw_status = raw_status
        nouveau_statut = mapper_statut_payout(raw_status)
        if not (row.statut == "Validé" and nouveau_statut == "Échoué"):
            row.statut = nouveau_statut

    failure_reason = payload.get("failureReason")
    if isinstance(failure_reason, dict):
        row.failure_reason = failure_reason.get("failureMessage")

    db.commit()
    return True


async def declencher_payout_automatique_si_eligible(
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

    devise = (paiement.devise or "CDF").strip().upper()
    if devise != "CDF":
        return None

    telephone_cible = paiement.telephone_recepteur
    operateur_cible = paiement.operateur_recepteur or paiement.operateur
    if not telephone_cible or not operateur_cible:
        return None

    correspondent = OPERATEUR_TO_CORRESPONDENT.get(operateur_cible.strip())
    if not correspondent or correspondent in CORRIDORS_EN_INCIDENT:
        return None

    montant_net = calculer_montant_net_payout(str(paiement.montant))
    if montant_net <= 0 or montant_net < AUTO_PAYOUT_MIN_CDF:
        return None

    async with AUTO_PAYOUT_LOCK:
        db.refresh(paiement)
        if paiement.payout_id:
            return paiement.payout_id

        payout_payload = PayoutCreate(
            montant=str(montant_net),
            telephone_recepteur=telephone_cible,
            operateur=correspondent,
            devise=devise,
            bloc=paiement.bloc,
            reference_paiement_id=paiement.id,
            forcer_vodacom=False,
        )
        res = await _executer_payout(payout_payload, db)
        paiement.payout_id = res.payout_id
        db.commit()
        return res.payout_id


@app.post("/api/webhooks/pawapay")
async def webhook_pawapay(request: Request, db: Session = Depends(get_db)):
    body = await request.json()

    if body.get("payoutId"):
        appliquer_webhook_payout(db, body)
        return {"status": "ok", "type": "payout"}

    deposit_id = body.get("depositId") or body.get("id")
    raw_status = body.get("status")
    paiement = (
        db.query(PaiementDB)
        .filter(PaiementDB.pawapay_deposit_id == deposit_id)
        .first()
    )
    if not paiement:
        return {"status": "ignored"}

    ancien_statut = paiement.statut
    nouveau_statut = mapper_statut_deposit(raw_status)

    if not (ancien_statut == "Validé" and nouveau_statut == "Échoué"):
        paiement.statut = nouveau_statut
        db.commit()
        db.refresh(paiement)

    payout_id = None
    if ancien_statut != "Validé" and paiement.statut == "Validé":
        payout_id = await declencher_payout_automatique_si_eligible(db, paiement)

    return {"status": "ok", "type": "deposit", "payout_id": payout_id}
