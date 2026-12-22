import os
import re
import uuid
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import Column, DateTime, Integer, String, Text, create_engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./affermissement.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

PAWAPAY_BASE_URL = os.getenv("PAWAPAY_BASE_URL", "https://api.pawapay.io").rstrip("/")
PAWAPAY_TOKEN = os.getenv("PAWAPAY_API_KEY", "").strip()
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "").strip()
PUBLIC_WEBHOOK_URL = os.getenv("PUBLIC_WEBHOOK_URL", "").strip()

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


class ReversementDB(Base):
    __tablename__ = "reversements"

    id = Column(Integer, primary_key=True, index=True)
    payout_id = Column(String(64), unique=True, index=True, nullable=False)
    reference_paiement_id = Column(Integer, nullable=True, index=True)
    bloc = Column(String(100), nullable=True, index=True)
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
    cleaned = montant_raw.replace(",", ".").strip()
    match = re.search(r"\d+(?:\.\d{1,2})?", cleaned)
    if not match:
        raise HTTPException(status_code=400, detail="Montant invalide")
    val = float(match.group(0))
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


def mapper_statut_payout(raw_status: Optional[str]) -> str:
    s = (raw_status or "").upper()
    if s in {"COMPLETED", "ACCEPTED", "SUCCESS", "SUCCEEDED"}:
        return "Validé"
    if s in {"FAILED", "REJECTED", "CANCELLED", "EXPIRED"}:
        return "Échoué"
    return "EN_ATTENTE"


# ---------------------------------------------------------------------------
# Schémas Pydantic
# ---------------------------------------------------------------------------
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
# Application FastAPI
# ---------------------------------------------------------------------------
app = FastAPI(title="Affermissement Payouts Module")


@app.post("/api/payouts", response_model=PayoutResponse, status_code=status.HTTP_201_CREATED)
async def creer_payout(
    payload: PayoutCreate,
    db: Session = Depends(get_db),
    _: None = Depends(verifier_admin_key),
):
    if not PAWAPAY_TOKEN:
        raise HTTPException(status_code=500, detail="PAWAPAY_API_KEY manquante sur le serveur")

    operateur_clean = payload.operateur.strip()
    correspondent = OPERATEUR_TO_CORRESPONDENT.get(operateur_clean)
    if not correspondent:
        raise HTTPException(status_code=400, detail=f"Opérateur non supporté: {operateur_clean}")

    if correspondent in CORRIDORS_EN_INCIDENT and not payload.forcer_vodacom:
        raise HTTPException(
            status_code=409,
            detail="Incident Vodacom RDC en cours sur PawaPay. Utilisez Airtel Money / Orange Money ou passez forcer_vodacom=true.",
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
    """À appeler depuis ton routeur /api/webhooks/pawapay quand un événement Payout arrive."""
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
        # Idempotence : ne pas écraser un Validé par un callback tardif Échoué
        if not (row.statut == "Validé" and nouveau_statut == "Échoué"):
            row.statut = nouveau_statut

    failure_reason = payload.get("failureReason")
    if isinstance(failure_reason, dict):
        row.failure_reason = failure_reason.get("failureMessage")

    db.commit()
    return True
