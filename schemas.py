from datetime import datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    status: str
    user_role: str
    message: str


class VisiteBase(BaseModel):
    famille: str
    adresse: str
    bloc: str


class VisiteCreate(VisiteBase):
    pass


class VisiteResponse(VisiteBase):
    id: int
    statut: str
    date_creation: datetime

    model_config = ConfigDict(from_attributes=True)


class VisiteStatutUpdate(BaseModel):
    statut: str


class PaiementCreate(BaseModel):
    bloc: str
    montant: str
    telephone: Optional[str] = None
    devise: Optional[str] = "CDF"
    operateur: Optional[str] = None
    type_contribution: Optional[str] = None
    mois: Optional[str] = None
    code_confirmation: Optional[str] = None


class PaiementResponse(BaseModel):
    id: int
    bloc: str
    montant: str
    devise: str = "CDF"
    telephone: Optional[str] = None
    reference_externe: Optional[str] = None
    statut: str
    date_paiement: datetime

    model_config = ConfigDict(from_attributes=True)


class PaiementStatutUpdate(BaseModel):
    statut: str


class MembreCreate(BaseModel):
    nom: str
    telephone: str
    bloc: str


class MembreBlocCreate(BaseModel):
    nom: str
    postnom: Optional[str] = ""
    telephone: str


class MembreResponse(BaseModel):
    id: int
    nom: str
    telephone: str
    bloc: str
    date_inscription: datetime
    username: Optional[str] = None
    temp_password: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class BlocCreate(BaseModel):
    nom_bloc: str


class BlocResponse(BaseModel):
    id: int
    nom_bloc: str
    identifiant_bloc: str
    code_acces: str
    date_creation: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)