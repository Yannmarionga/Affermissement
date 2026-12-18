import hashlib
import hmac
import os
import re
import secrets
import traceback
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import List, Optional

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

import database
import models
import schemas

load_dotenv()

PAWAPAY_BASE_URL = (
    os.getenv("PAWAPAY_BASE_URL")
    or os.getenv("PAWAPAY_API_URL")
    or "https://api.pawapay.io"
).strip().rstrip("/")

PAWAPAY_API_TOKEN = (
    os.getenv("PAWAPAY_API_TOKEN")
    or os.getenv("PAWAPAY_API_KEY")
    or ""
).strip()

PAWAPAY_DEFAULT_CORRESPONDENT = os.getenv("PAWAPAY_DEFAULT_CORRESPONDENT", "").strip()
AUTH_CODE_SECRET = os.getenv("AUTH_CODE_SECRET", "AFFERMISSEMENT_SECRET_V1").strip()

BLOCS_PAR_DEFAUT = [
    "QUARTIER MISSION",
    "KADEL",
    "SHITURU",
    "PANDA",
    "KIKULA",
]

STARTUP_INIT_ERROR: Optional[str] = None


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(8)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000
    ).hex()
    return f"{salt}${digest}"


def _verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash or "$" not in stored_hash:
        return False
    salt, digest = stored_hash.split("$", 1)
    computed = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000
    ).hex()
    return hmac.compare_digest(computed, digest)


def _generer_code_acces_fixe(nom_bloc: str) -> str:
    """Génère un code d'accès définitif et identique même après redémarrage Vercel."""
    digest = hashlib.sha256(
        f"{AUTH_CODE_SECRET}:{nom_bloc.strip().upper()}".encode("utf-8")
    ).hexdigest()
    return f"BLK-{digest[:4].upper()}"


def _parse_amount(montant_str: str) -> float:
    cleaned = montant_str.replace(",", ".").strip()
    match = re.search(r"\d+(?:\.\d+)?", cleaned)
    if not match:
        raise HTTPException(
            status_code=400, detail=f"Montant invalide : '{montant_str}'"
        )
    valeur = float(match.group(0))
    if valeur <= 0:
        raise HTTPException(
            status_code=400, detail="Le montant doit être supérieur à zéro"
        )
    return valeur


def _normaliser_telephone_rdc(telephone: Optional[str]) -> str:
    if not telephone:
        raise HTTPException(
            status_code=400, detail="Le numéro de téléphone est requis"
        )
    digits = re.sub(r"\D", "", telephone.strip())
    if digits.startswith("0") and len(digits) == 10:
        digits = "243" + digits[1:]
    elif len(digits) == 9:
        digits = "243" + digits
    if not digits.startswith("243") or len(digits) < 12:
        raise HTTPException(
            status_code=400,
            detail="Numéro de téléphone invalide pour la RDC (attendu : 243...)",
        )
    return digits


def _detecter_correspondant_rdc(
    phone_msisdn: str, operateur: Optional[str]
) -> Optional[str]:
    if operateur and operateur.strip():
        op = operateur.strip().upper()
        mapping = {
            "AIRTEL": "AIRTEL_COD",
            "AIRTEL MONEY": "AIRTEL_COD",
            "AIRTEL_COD": "AIRTEL_COD",
            "ORANGE": "ORANGE_COD",
            "ORANGE MONEY": "ORANGE_COD",
            "ORANGE_COD": "ORANGE_COD",
            "VODACOM": "VODACOM_MPESA_COD",
            "M-PESA": "VODACOM_MPESA_COD",
            "MPESA": "VODACOM_MPESA_COD",
            "VODACOM_MPESA_COD": "VODACOM_MPESA_COD",
            "AFRIMONEY": "AFRIMONEY_COD",
            "AFRICELL": "AFRIMONEY_COD",
            "AFRIMONEY_COD": "AFRIMONEY_COD",
        }
        if op in mapping:
            return mapping[op]
    if PAWAPAY_DEFAULT_CORRESPONDENT:
        return PAWAPAY_DEFAULT_CORRESPONDENT
    return None


def _code_court_bloc(bloc: str) -> str:
    mots = [m for m in bloc.strip().upper().replace("-", " ").split() if m]
    if not mots:
        return "BLC"
    if len(mots) == 1:
        return mots[0][:4]
    return "".join(m[0] for m in mots)[:4]


def _creer_ou_recuperer_bloc(db: Session, nom_bloc: str):
    bloc_clean = nom_bloc.strip().upper()
    if not bloc_clean:
        raise HTTPException(status_code=400, detail="Nom du bloc requis")

    if hasattr(models, "BlocDB"):
        existant = (
            db.query(models.BlocDB)
            .filter(models.BlocDB.nom_bloc == bloc_clean)
            .first()
        )
        if existant:
            code_fixe = existant.code_acces or _generer_code_acces_fixe(bloc_clean)
            if existant.code_acces != code_fixe:
                existant.code_acces = code_fixe

            user_bloc = (
                db.query(models.UserDB)
                .filter(models.UserDB.username == existant.identifiant_bloc)
                .first()
            )
            if not user_bloc:
                db.add(
                    models.UserDB(
                        username=existant.identifiant_bloc,
                        password_hash=_hash_password(code_fixe),
                        role=existant.nom_bloc,
                    )
                )
            else:
                if not _verify_password(code_fixe, user_bloc.password_hash):
                    user_bloc.password_hash = _hash_password(code_fixe)
                user_bloc.role = existant.nom_bloc
            db.commit()
            return {
                "id": existant.id,
                "nom_bloc": existant.nom_bloc,
                "identifiant_bloc": existant.identifiant_bloc,
                "code_acces": code_fixe,
            }

        code = _code_court_bloc(bloc_clean)
        num = db.query(models.BlocDB).count() + 1
        identifiant = f"{code}_BLC{num:03d}"
        while (
            db.query(models.BlocDB)
            .filter(models.BlocDB.identifiant_bloc == identifiant)
            .first()
        ):
            num += 1
            identifiant = f"{code}_BLC{num:03d}"
        code_acces = _generer_code_acces_fixe(bloc_clean)

        bloc_row = models.BlocDB(
            nom_bloc=bloc_clean,
            identifiant_bloc=identifiant,
            code_acces=code_acces,
        )
        db.add(bloc_row)
        db.commit()
        db.refresh(bloc_row)

        user_bloc = (
            db.query(models.UserDB)
            .filter(models.UserDB.username == identifiant)
            .first()
        )
        if not user_bloc:
            db.add(
                models.UserDB(
                    username=identifiant,
                    password_hash=_hash_password(code_acces),
                    role=bloc_clean,
                )
            )
            db.commit()

        return {
            "id": bloc_row.id,
            "nom_bloc": bloc_row.nom_bloc,
            "identifiant_bloc": bloc_row.identifiant_bloc,
            "code_acces": bloc_row.code_acces,
        }

    code_acces = _generer_code_acces_fixe(bloc_clean)
    return {
        "id": 0,
        "nom_bloc": bloc_clean,
        "identifiant_bloc": f"{_code_court_bloc(bloc_clean)}_BLC",
        "code_acces": code_acces,
    }


def _creer_membre_et_acces(
    db: Session,
    nom: str,
    telephone: str,
    bloc: str,
    postnom: str = "",
) -> dict:
    bloc_clean = bloc.strip().upper()
    _creer_ou_recuperer_bloc(db, bloc_clean)

    nom_complet = f"{nom.strip()} {postnom.strip()}".strip()
    nouveau_membre = models.MembreDB(
        nom=nom_complet,
        telephone=telephone.strip(),
        bloc=bloc_clean,
    )
    db.add(nouveau_membre)
    db.commit()
    db.refresh(nouveau_membre)

    code = _code_court_bloc(bloc_clean)
    username_genere = f"{code}_M{nouveau_membre.id:03d}"
    mot_de_passe_fixe = f"AFF-{_generer_code_acces_fixe(f'{bloc_clean}:{nouveau_membre.id}')[-4:]}"

    existant_user = (
        db.query(models.UserDB)
        .filter(models.UserDB.username == username_genere)
        .first()
    )
    if not existant_user:
        nouvel_utilisateur = models.UserDB(
            username=username_genere,
            password_hash=_hash_password(mot_de_passe_fixe),
            role=bloc_clean,
        )
        db.add(nouvel_utilisateur)
        db.commit()

    return {
        "id": nouveau_membre.id,
        "nom": nouveau_membre.nom,
        "postnom": postnom.strip(),
        "telephone": nouveau_membre.telephone,
        "bloc": nouveau_membre.bloc,
        "date_inscription": nouveau_membre.date_inscription,
        "username": username_genere,
        "identifiant_membre": username_genere,
        "temp_password": mot_de_passe_fixe,
        "mot_de_passe": mot_de_passe_fixe,
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    global STARTUP_INIT_ERROR
    try:
        models.Base.metadata.create_all(bind=database.engine)
        with database.SessionLocal() as db:
            for nom_bloc in BLOCS_PAR_DEFAUT:
                _creer_ou_recuperer_bloc(db, nom_bloc)
    except Exception:
        STARTUP_INIT_ERROR = traceback.format_exc()
    yield


app = FastAPI(
    title="API Backend - Affermissement App",
    description="Serveur central de gestion des visites, paiements, blocs et membres",
    version="1.2.4",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def read_root():
    return {
        "status": "ok" if not STARTUP_INIT_ERROR else "degraded",
        "message": "Serveur Affermissement actif",
        "pawapay_configured": bool(PAWAPAY_API_TOKEN),
        "startup_init_error": STARTUP_INIT_ERROR,
        "timestamp": datetime.now(timezone.utc),
    }


@app.get("/api/debug/auth-test")
def debug_auth_test(
    username: str = "SHIT_BLC003",
    password: str = "",
    db: Session = Depends(database.get_db),
):
    u_clean = username.strip().upper()
    p_clean = password.strip()
    user = db.query(models.UserDB).filter(models.UserDB.username == u_clean).first()
    bloc = (
        db.query(models.BlocDB)
        .filter(models.BlocDB.identifiant_bloc == u_clean)
        .first()
        if hasattr(models, "BlocDB")
        else None
    )
    effective_pwd = p_clean or (bloc.code_acces if bloc else "")
    all_users = [u.username for u in db.query(models.UserDB).all()]
    return {
        "username_tested": u_clean,
        "password_tested": effective_pwd,
        "user_found": bool(user),
        "user_role": user.role if user else None,
        "verify_result": _verify_password(effective_pwd, user.password_hash)
        if user
        else False,
        "bloc_code_acces": bloc.code_acces if bloc else None,
        "all_users_in_db": all_users,
    }


@app.post("/api/login", response_model=schemas.LoginResponse)
def login(credentials: schemas.LoginRequest, db: Session = Depends(database.get_db)):
    username_clean = credentials.username.strip().upper()
    password_clean = credentials.password.strip()

    user = (
        db.query(models.UserDB)
        .filter(models.UserDB.username == username_clean)
        .first()
    )
    if not user or not _verify_password(password_clean, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identifiant ou mot de passe incorrect",
        )
    return {
        "status": "success",
        "user_role": user.username,
        "message": "Connexion réussie",
    }


@app.get("/api/visites/{bloc}", response_model=List[schemas.VisiteResponse])
def obtenir_visites_par_bloc(bloc: str, db: Session = Depends(database.get_db)):
    if bloc.upper() == "ALL":
        return db.query(models.VisiteDB).all()
    return (
        db.query(models.VisiteDB)
        .filter(models.VisiteDB.bloc == bloc.strip().upper())
        .all()
    )


@app.post("/api/visites", response_model=schemas.VisiteResponse)
def attribuer_visite(visite: schemas.VisiteCreate, db: Session = Depends(database.get_db)):
    nouvelle_visite = models.VisiteDB(
        famille=visite.famille.strip(),
        adresse=visite.adresse.strip(),
        bloc=visite.bloc.strip().upper(),
    )
    db.add(nouvelle_visite)
    db.commit()
    db.refresh(nouvelle_visite)
    return nouvelle_visite


@app.patch("/api/visites/{visite_id}/statut", response_model=schemas.VisiteResponse)
def mettre_a_jour_statut_visite(
    visite_id: int,
    update_data: schemas.VisiteStatutUpdate,
    db: Session = Depends(database.get_db),
):
    visite = db.query(models.VisiteDB).filter(models.VisiteDB.id == visite_id).first()
    if not visite:
        raise HTTPException(status_code=404, detail="Visite non trouvée")
    visite.statut = update_data.statut.strip()
    db.commit()
    db.refresh(visite)
    return visite


@app.delete("/api/visites/{visite_id}")
def supprimer_visite(visite_id: int, db: Session = Depends(database.get_db)):
    visite = db.query(models.VisiteDB).filter(models.VisiteDB.id == visite_id).first()
    if not visite:
        raise HTTPException(status_code=404, detail="Visite non trouvée")
    db.delete(visite)
    db.commit()
    return {"status": "deleted", "id": visite_id}


@app.post("/api/paiements", response_model=schemas.PaiementResponse)
def enregistrer_paiement(
    paiement: schemas.PaiementCreate, db: Session = Depends(database.get_db)
):
    bloc_clean = paiement.bloc.strip().upper()
    montant_num = _parse_amount(paiement.montant)
    devise_clean = (paiement.devise or "CDF").strip().upper()
    if devise_clean not in ("CDF", "USD"):
        devise_clean = "CDF"

    phone_msisdn = _normaliser_telephone_rdc(paiement.telephone)
    deposit_id = str(uuid.uuid4())
    statut_paiement = "En attente USSD"

    if PAWAPAY_API_TOKEN:
        amount_str = (
            f"{int(montant_num)}"
            if devise_clean == "CDF" and montant_num.is_integer()
            else f"{montant_num:.2f}"
        )
        body = {
            "depositId": deposit_id,
            "amount": amount_str,
            "currency": devise_clean,
            "payer": {
                "type": "MMO",
                "accountDetails": {
                    "phoneNumber": phone_msisdn,
                    "provider": _detecter_correspondant_rdc(
                        phone_msisdn, paiement.operateur
                    ),
                },
            },
            "customerTimestamp": datetime.now(timezone.utc).isoformat(),
            "statementDescription": "Affermissement",
        }
        if not body["payer"]["accountDetails"]["provider"]:
            del body["payer"]["accountDetails"]["provider"]

        headers = {
            "Authorization": f"Bearer {PAWAPAY_API_TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        try:
            with httpx.Client(timeout=25.0) as client:
                resp = client.post(
                    f"{PAWAPAY_BASE_URL}/v2/deposits", json=body, headers=headers
                )
            if resp.status_code not in (200, 201, 202):
                raise HTTPException(
                    status_code=502,
                    detail=f"Échec PawaPay ({resp.status_code}) : {resp.text}",
                )
            data_pawa = resp.json() if resp.content else {}
            pawa_status = str(data_pawa.get("status", "")).upper()
            if pawa_status in ("ACCEPTED", "SUBMITTED", "ENQUEUED"):
                statut_paiement = "En attente USSD"
            elif pawa_status == "COMPLETED":
                statut_paiement = "Validé"
            elif pawa_status == "REJECTED":
                statut_paiement = "Rejeté"
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Impossible de joindre PawaPay : {exc}",
            )

    nouveau_paiement = models.PaiementDB(
        bloc=bloc_clean,
        montant=str(paiement.montant).strip(),
        devise=devise_clean,
        telephone=phone_msisdn,
        reference_externe=deposit_id,
        statut=statut_paiement,
    )
    db.add(nouveau_paiement)
    db.commit()
    db.refresh(nouveau_paiement)
    return nouveau_paiement


@app.get("/api/paiements/pawapay/{deposit_id}")
def verifier_statut_pawapay(deposit_id: str):
    if not PAWAPAY_API_TOKEN:
        raise HTTPException(
            status_code=400, detail="PAWAPAY_API_TOKEN non configuré"
        )
    headers = {
        "Authorization": f"Bearer {PAWAPAY_API_TOKEN}",
        "Accept": "application/json",
    }
    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(
                f"{PAWAPAY_BASE_URL}/v2/deposits/{deposit_id.strip()}",
                headers=headers,
            )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"Erreur consultation PawaPay ({resp.status_code}) : {resp.text}",
            )
        return resp.json()
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Impossible de joindre PawaPay : {exc}",
        )


@app.patch("/api/paiements/{paiement_id}/statut", response_model=schemas.PaiementResponse)
def mettre_a_jour_statut_paiement(
    paiement_id: int,
    update_data: schemas.PaiementStatutUpdate,
    db: Session = Depends(database.get_db),
):
    paiement = (
        db.query(models.PaiementDB).filter(models.PaiementDB.id == paiement_id).first()
    )
    if not paiement:
        raise HTTPException(status_code=404, detail="Paiement non trouvé")
    paiement.statut = update_data.statut.strip()
    db.commit()
    db.refresh(paiement)
    return paiement


@app.delete("/api/paiements/{paiement_id}")
def supprimer_paiement(paiement_id: int, db: Session = Depends(database.get_db)):
    paiement = (
        db.query(models.PaiementDB).filter(models.PaiementDB.id == paiement_id).first()
    )
    if not paiement:
        raise HTTPException(status_code=404, detail="Paiement non trouvé")
    db.delete(paiement)
    db.commit()
    return {"status": "deleted", "id": paiement_id}


@app.get("/api/paiements/{bloc}", response_model=List[schemas.PaiementResponse])
def obtenir_paiements_par_bloc(bloc: str, db: Session = Depends(database.get_db)):
    if bloc.upper() == "ALL":
        return db.query(models.PaiementDB).all()
    return (
        db.query(models.PaiementDB)
        .filter(models.PaiementDB.bloc == bloc.strip().upper())
        .all()
    )


@app.get("/api/blocs")
def lister_blocs(db: Session = Depends(database.get_db)):
    if hasattr(models, "BlocDB"):
        rows = db.query(models.BlocDB).order_by(models.BlocDB.id.asc()).all()
        return [
            {
                "id": r.id,
                "nom_bloc": r.nom_bloc,
                "identifiant_bloc": r.identifiant_bloc,
                "code_acces": r.code_acces,
            }
            for r in rows
        ]
    return [
        {
            "id": i + 1,
            "nom_bloc": nom,
            "identifiant_bloc": f"{_code_court_bloc(nom)}_BLC{i + 1:03d}",
            "code_acces": _generer_code_acces_fixe(nom),
        }
        for i, nom in enumerate(BLOCS_PAR_DEFAUT)
    ]


@app.post("/api/blocs")
def creer_bloc(payload: schemas.BlocCreate, db: Session = Depends(database.get_db)):
    return _creer_ou_recuperer_bloc(db, payload.nom_bloc)


@app.put("/api/blocs/{bloc_id}")
def modifier_bloc(
    bloc_id: int, payload: schemas.BlocCreate, db: Session = Depends(database.get_db)
):
    if not hasattr(models, "BlocDB"):
        raise HTTPException(status_code=400, detail="Table BlocDB indisponible")
    bloc = db.query(models.BlocDB).filter(models.BlocDB.id == bloc_id).first()
    if not bloc:
        raise HTTPException(status_code=404, detail="Bloc non trouvé")
    ancien_nom = bloc.nom_bloc
    nouveau_nom = payload.nom_bloc.strip().upper()
    if not nouveau_nom:
        raise HTTPException(status_code=400, detail="Nom du bloc requis")
    bloc.nom_bloc = nouveau_nom
    db.query(models.UserDB).filter(models.UserDB.role == ancien_nom).update(
        {"role": nouveau_nom}
    )
    db.commit()
    db.refresh(bloc)
    return {
        "id": bloc.id,
        "nom_bloc": bloc.nom_bloc,
        "identifiant_bloc": bloc.identifiant_bloc,
        "code_acces": bloc.code_acces,
    }


@app.delete("/api/blocs/{bloc_id}")
def supprimer_bloc(bloc_id: int, db: Session = Depends(database.get_db)):
    if not hasattr(models, "BlocDB"):
        raise HTTPException(status_code=400, detail="Table BlocDB indisponible")
    bloc = db.query(models.BlocDB).filter(models.BlocDB.id == bloc_id).first()
    if not bloc:
        raise HTTPException(status_code=404, detail="Bloc non trouvé")
    db.query(models.UserDB).filter(
        models.UserDB.username == bloc.identifiant_bloc
    ).delete()
    db.delete(bloc)
    db.commit()
    return {"status": "deleted", "id": bloc_id}


@app.get("/api/blocs/{bloc}/membres")
def lister_membres_bloc(bloc: str, db: Session = Depends(database.get_db)):
    bloc_clean = bloc.strip().upper()
    rows = (
        db.query(models.MembreDB)
        .filter(models.MembreDB.bloc == bloc_clean)
        .order_by(models.MembreDB.id.asc())
        .all()
    )
    code = _code_court_bloc(bloc_clean)
    return [
        {
            "id": r.id,
            "nom": r.nom,
            "telephone": r.telephone,
            "bloc": r.bloc,
            "identifiant_membre": f"{code}_M{r.id:03d}",
        }
        for r in rows
    ]


@app.post("/api/blocs/{bloc}/membres")
def ajouter_membre_bloc(
    bloc: str, payload: schemas.MembreBlocCreate, db: Session = Depends(database.get_db)
):
    return _creer_membre_et_acces(
        db=db,
        nom=payload.nom,
        postnom=payload.postnom or "",
        telephone=payload.telephone,
        bloc=bloc,
    )


@app.post("/api/communaute/membres", response_model=schemas.MembreResponse)
def inscrire_membre(membre: schemas.MembreCreate, db: Session = Depends(database.get_db)):
    return _creer_membre_et_acces(
        db=db,
        nom=membre.nom,
        telephone=membre.telephone,
        bloc=membre.bloc,
    )


@app.get("/api/communaute/membres", response_model=List[schemas.MembreResponse])
def lister_tous_les_membres(db: Session = Depends(database.get_db)):
    return db.query(models.MembreDB).all()


@app.put("/api/communaute/membres/{membre_id}", response_model=schemas.MembreResponse)
def modifier_membre(
    membre_id: int, payload: schemas.MembreCreate, db: Session = Depends(database.get_db)
):
    membre = db.query(models.MembreDB).filter(models.MembreDB.id == membre_id).first()
    if not membre:
        raise HTTPException(status_code=404, detail="Membre non trouvé")
    membre.nom = payload.nom.strip()
    membre.telephone = payload.telephone.strip()
    membre.bloc = payload.bloc.strip().upper()
    db.commit()
    db.refresh(membre)
    return membre


@app.delete("/api/communaute/membres/{membre_id}")
def supprimer_membre(membre_id: int, db: Session = Depends(database.get_db)):
    membre = db.query(models.MembreDB).filter(models.MembreDB.id == membre_id).first()
    if not membre:
        raise HTTPException(status_code=404, detail="Membre non trouvé")
    db.delete(membre)
    db.commit()
    return {"status": "deleted", "id": membre_id}


@app.get("/admin/formulaire", response_class=HTMLResponse)
def afficher_formulaire_membre():
    return """
    <!DOCTYPE html>
    <html lang="fr">
    <head>
        <meta charset="UTF-8">
        <title>Enregistrement - Affermissement</title>
        <style>
            body { background-color: #0F141C; color: white; font-family: Arial, sans-serif; display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; }
            .card { background-color: #1E293B; padding: 30px; border-radius: 12px; width: 380px; box-shadow: 0 4px 15px rgba(0,0,0,0.4); }
            h2 { text-align: center; color: #3B82F6; margin-bottom: 20px; }
            label { display: block; margin-bottom: 8px; font-size: 14px; color: #94A3B8; }
            input { width: 100%; padding: 12px; margin-bottom: 16px; background-color: #0F141C; border: 1px solid #334155; border-radius: 8px; color: white; box-sizing: border-box; font-size: 14px; }
            input:focus { outline: none; border-color: #2563EB; }
            button { width: 100%; padding: 12px; background-color: #2563EB; border: none; border-radius: 8px; color: white; font-weight: bold; cursor: pointer; font-size: 15px; }
            button:hover { background-color: #1D4ED8; }
        </style>
    </head>
    <body>
        <div class="card">
            <h2>Gestion des Membres</h2>
            <form action="/admin/ajouter-membre" method="post">
                <label>Nom et Prénom</label>
                <input type="text" name="nom" placeholder="Ex: Jean Dupont" required>

                <label>Numéro de Téléphone</label>
                <input type="text" name="telephone" placeholder="Ex: +243..." required>

                <label>Bloc</label>
                <input type="text" name="bloc" placeholder="Ex: QUARTIER MISSION" required>

                <button type="submit">Enregistrer et Générer les Accès</button>
            </form>
        </div>
    </body>
    </html>
    """


@app.post("/admin/ajouter-membre", response_class=HTMLResponse)
def inserer_membre_depuis_formulaire(
    nom: str = Form(...),
    telephone: str = Form(...),
    bloc: str = Form(...),
    db: Session = Depends(database.get_db),
):
    data = _creer_membre_et_acces(db=db, nom=nom, telephone=telephone, bloc=bloc)
    bloc_clean = data["bloc"]
    username_genere = data["username"]
    mot_de_passe_temporaire = data["temp_password"]

    return f"""
    <!DOCTYPE html>
    <html lang="fr">
    <head>
        <meta charset="UTF-8">
        <title>Succès - Affermissement</title>
        <style>
            body {{ background-color: #0F141C; color: white; font-family: Arial, sans-serif; display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; }}
            .card {{ background-color: #1E293B; padding: 30px; border-radius: 12px; width: 420px; box-shadow: 0 4px 15px rgba(0,0,0,0.4); text-align: center; }}
            h2 {{ color: #22C55E; margin-bottom: 10px; }}
            p {{ color: #94A3B8; font-size: 14px; line-height: 1.5; }}
            .box {{ background-color: #0F141C; padding: 15px; border-radius: 8px; margin: 20px 0; text-align: left; border: 1px solid #334155; }}
            .box p {{ color: white; margin: 8px 0; }}
            a {{ display: inline-block; margin-top: 10px; color: #3B82F6; text-decoration: none; font-weight: bold; }}
            a:hover {{ text-decoration: underline; }}
        </style>
    </head>
    <body>
        <div class="card">
            <h2>Membre Enregistré !</h2>
            <p>Le membre a été ajouté à la base de données et ses accès ont été créés automatiquement.</p>
            <div class="box">
                <p><strong>Nom :</strong> {nom}</p>
                <p><strong>Bloc :</strong> {bloc_clean}</p>
                <hr style="border:0; border-top:1px solid #334155; margin:10px 0;">
                <p><strong>Identifiant :</strong> <span style="color:#3B82F6;">{username_genere}</span></p>
                <p><strong>Mot de passe :</strong> <span style="color:#22C55E;">{mot_de_passe_temporaire}</span></p>
            </div>
            <a href="/admin/formulaire">← Enregistrer un autre membre</a>
        </div>
    </body>
    </html>
    """
