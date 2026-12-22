import asyncio
from decimal import Decimal, ROUND_DOWN

AUTO_PAYOUT_ENABLED = os.getenv("AUTO_PAYOUT_ENABLED", "true").lower() == "true"
AUTO_PAYOUT_MIN_CDF = Decimal(os.getenv("AUTO_PAYOUT_MIN_CDF", "500"))
AUTO_PAYOUT_FEE_BUFFER_CDF = Decimal(os.getenv("AUTO_PAYOUT_FEE_BUFFER_CDF", "0"))
AUTO_PAYOUT_LOCK = asyncio.Lock()


def calculer_montant_net_payout(montant_depose: str) -> Decimal:
    montant = Decimal(extraire_montant_numerique(montant_depose))
    net = (montant - AUTO_PAYOUT_FEE_BUFFER_CDF).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return net


async def declencher_payout_automatique_si_eligible(
    db: Session,
    paiement,  # ton objet PaiementDB déjà passé à "Validé"
) -> Optional[str]:
    """
    À appeler UNIQUEMENT quand le dépôt vient de passer de non-Validé à 'Validé'.
    Retourne le payout_id soumis, ou None si ignoré.
    """
    if not AUTO_PAYOUT_ENABLED:
        return None

    # 1. Anti-doublon : déjà reversé ou en cours
    if getattr(paiement, "payout_id", None):
        return paiement.payout_id

    existant = (
        db.query(ReversementDB)
        .filter(ReversementDB.reference_paiement_id == paiement.id)
        .first()
    )
    if existant:
        return existant.payout_id

    # 2. Vérification devise & opérateur cible
    devise = (getattr(paiement, "devise", None) or "CDF").strip().upper()
    if devise != "CDF":
        return None

    telephone_cible = getattr(paiement, "telephone_recepteur", None)
    operateur_cible = getattr(paiement, "operateur_recepteur", None) or getattr(paiement, "operateur", None)
    if not telephone_cible or not operateur_cible:
        return None

    correspondent = OPERATEUR_TO_CORRESPONDENT.get(operateur_cible.strip())
    if not correspondent or correspondent in CORRIDORS_EN_INCIDENT:
        return None

    # 3. Seuil minimum
    montant_net = calculer_montant_net_payout(str(paiement.montant))
    if montant_net <= 0 or montant_net < AUTO_PAYOUT_MIN_CDF:
        return None

    # 4. Verrou mémoire + appel PawaPay Payout
    async with AUTO_PAYOUT_LOCK:
        db.refresh(paiement)
        if getattr(paiement, "payout_id", None):
            return paiement.payout_id

        payout_payload = PayoutCreate(
            montant=str(montant_net),
            telephone_recepteur=telephone_cible,
            operateur=correspondent,
            devise=devise,
            bloc=getattr(paiement, "bloc", None),
            reference_paiement_id=paiement.id,
            forcer_vodacom=False,
        )
        res = await creer_payout(payload=payout_payload, db=db, _=None)

        if hasattr(paiement, "payout_id"):
            paiement.payout_id = res.payout_id
            db.commit()

        return res.payout_id
