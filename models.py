from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, Integer, String
from database import Base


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
