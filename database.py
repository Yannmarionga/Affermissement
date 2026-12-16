import secrets
from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, Integer, String, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

DATABASE_URL = "sqlite:///./affermissement_serveur.db"
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

BLOCS_PAR_DEFAUT = [
    "QUARTIER MISSION",
    "KADEL",
    "SHITURU",
    "PANDA",
    "KIKULA",
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class BlocDB(Base):
    __tablename__ = "blocs"

    id = Column(Integer, primary_key=True, index=True)
    nom_bloc = Column(String, unique=True, index=True, nullable=False)
    identifiant_bloc = Column(String, unique=True, nullable=False)
    code_acces = Column(String, nullable=False)
    created_at = Column(DateTime, default=utc_now)
    date_creation = Column(DateTime, default=utc_now)


class UserDB(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    role = Column(String, default="bloc")


class MembreDB(Base):
    __tablename__ = "membres"

    id = Column(Integer, primary_key=True, index=True)
    bloc = Column(String, index=True, nullable=False)
    nom = Column(String, nullable=False)
    postnom = Column(String, default="", nullable=False)
    telephone = Column(String, nullable=False)
    identifiant_membre = Column(String, unique=True, nullable=True)
    mot_de_passe = Column(String, nullable=True)
    created_at = Column(DateTime, default=utc_now)
    date_inscription = Column(DateTime, default=utc_now)


class VisiteDB(Base):
    __tablename__ = "visites"

    id = Column(Integer, primary_key=True, index=True)
    bloc = Column(String, index=True, nullable=False)
    famille = Column(String, default="", nullable=False)
    adresse = Column(String, default="", nullable=False)
    membre_ou_visiteur = Column(String, default="", nullable=False)
    responsable = Column(String, default="", nullable=False)
    motif = Column(String, default="", nullable=False)
    statut = Column(String, default="Affectée")
    created_at = Column(DateTime, default=utc_now)
    date_creation = Column(DateTime, default=utc_now)


class PaiementDB(Base):
    __tablename__ = "paiements"

    id = Column(Integer, primary_key=True, index=True)
    bloc = Column(String, index=True, nullable=False)
    type_contribution = Column(String, default="Contribution", nullable=False)
    mois = Column(String, default="", nullable=False)
    montant = Column(String, nullable=False)
    devise = Column(String, default="CDF")
    operateur = Column(String, default="Airtel Money")
    telephone = Column(String, nullable=True)
    reference_externe = Column(String, nullable=True, index=True)
    statut = Column(String, default="En attente USSD")
    created_at = Column(DateTime, default=utc_now)
    date_paiement = Column(DateTime, default=utc_now)


Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _code_court_bloc(bloc: str) -> str:
    mots = [m for m in bloc.strip().upper().replace("-", " ").split() if m]
    if not mots:
        return "BLC"
    if len(mots) == 1:
        return mots[0][:4]
    return "".join(m[0] for m in mots)[:4]


def generer_identifiant_bloc(bloc: str, db) -> tuple[str, str]:
    code = _code_court_bloc(bloc)
    num = db.query(BlocDB).count() + 1
    identifiant = f"{code}_BLC{num:03d}"
    while db.query(BlocDB).filter(BlocDB.identifiant_bloc == identifiant).first():
        num += 1
        identifiant = f"{code}_BLC{num:03d}"
    code_acces = f"BLK-{secrets.token_hex(2).upper()}"
    return identifiant, code_acces


def generer_identifiant_et_mdp(bloc: str, db) -> tuple[str, str]:
    bloc_clean = bloc.strip().upper()
    code = _code_court_bloc(bloc_clean)
    count_bloc = db.query(MembreDB).filter(MembreDB.bloc == bloc_clean).count() + 1
    identifiant = f"{code}_M{count_bloc:03d}"
    while db.query(MembreDB).filter(MembreDB.identifiant_membre == identifiant).first():
        count_bloc += 1
        identifiant = f"{code}_M{count_bloc:03d}"
    mot_de_passe = f"{code}@{secrets.token_hex(2).upper()}"
    return identifiant, mot_de_passe


def initialiser_blocs_par_defaut():
    db = SessionLocal()
    try:
        for nom in BLOCS_PAR_DEFAUT:
            bloc_clean = nom.strip().upper()
            existant = db.query(BlocDB).filter(BlocDB.nom_bloc == bloc_clean).first()
            if not existant:
                identifiant, code_acces = generer_identifiant_bloc(bloc_clean, db)
                db.add(
                    BlocDB(
                        nom_bloc=bloc_clean,
                        identifiant_bloc=identifiant,
                        code_acces=code_acces,
                    )
                )
        db.commit()
    finally:
        db.close()