"""Types du domaine côté services : droits et modèles Pydantic des formulaires.

Les valeurs des droits vivent dans ``repositories/types.py`` (couche données,
qui en a besoin pour la normalisation) — re-exportées ici comme référence
unique pour les services, les dépendances d'accès et les templates.

Chaque formulaire HTML a son modèle : types, longueurs maximales, emails
valides (faiblesse v1 n°4). Les erreurs de validation produisent un flash
côté route, jamais de 500.
"""

from typing import Annotated

from pydantic import BaseModel, BeforeValidator, EmailStr, Field, HttpUrl, field_validator

from app.repositories.types import (
    AVANCEMENTS,
    DROIT_ADMINISTRATEUR,
    DROIT_EDITEUR,
    DROIT_EN_ATTENTE,
    DROIT_EXTENTION,
    DROIT_LECTEUR,
    DROIT_VISITEUR,
    DROITS,
)


def _sans_espaces_autour(valeur: object) -> object:
    return valeur.strip() if isinstance(valeur, str) else valeur


def _espaces_compactes(valeur: object) -> object:
    return " ".join(valeur.split()) if isinstance(valeur, str) else valeur


# Saisies texte nettoyées AVANT validation (une saisie « blanche » échoue donc
# à min_length) — un seul validateur partagé par tous les formulaires.
TexteNettoye = Annotated[str, BeforeValidator(_sans_espaces_autour)]
# Variante : espaces internes également ramenés à un seul (noms comparés)
TexteCompacte = Annotated[str, BeforeValidator(_espaces_compactes)]


class InscriptionForm(BaseModel):
    prenom: TexteNettoye = Field(min_length=1, max_length=100)
    nom: TexteNettoye = Field(min_length=1, max_length=100)
    email: EmailStr
    organisation: TexteNettoye = Field(default="", max_length=200)
    collectivite_id: int = Field(default=0, ge=0)
    # Nom de la collectivité résolu par la route (pour l'email de notification)
    collectivite_nom: str = Field(default="", max_length=200)


def _url_http_ou_vide(valeur: str) -> str:
    """Champ URL optionnel : vide, ou http(s) exclusivement (anti
    ``javascript:`` — S8). Les URL sans schéma reçoivent https://."""
    valeur = valeur.strip()
    if not valeur:
        return ""
    if "://" not in valeur:
        valeur = f"https://{valeur}"
    if not valeur.lower().startswith(("http://", "https://")):
        raise ValueError("URL invalide : seuls http(s) sont acceptés")
    HttpUrl(valeur)  # validation structurelle complète
    return valeur


class CollectiviteForm(BaseModel):
    nom: TexteNettoye = Field(min_length=1, max_length=200)
    siren: int = Field(default=0, ge=0)
    statut: TexteNettoye = Field(default="", max_length=100)
    couverture: TexteNettoye = Field(default="", max_length=100)
    departement: int = Field(default=0, ge=0)  # Ref:BDD_Departements (0 = vide)
    site_web: str = Field(default="", max_length=300)
    adresse: TexteNettoye = Field(default="", max_length=300)

    @field_validator("site_web")
    @classmethod
    def _valider_url(cls, valeur: str) -> str:
        return _url_http_ou_vide(valeur)

    @field_validator("siren", "departement", mode="before")
    @classmethod
    def _entier_tolerant(cls, valeur: object) -> object:
        if valeur is None or (isinstance(valeur, str) and not valeur.strip()):
            return 0
        return valeur


class ProjetForm(BaseModel):
    """Fiche projet. Les listes sont des IDs de référence (entiers > 0) ;
    les champs formule (themes, region, partenaires, cas_usages, *_compile*)
    ne figurent volontairement PAS ici — jamais écrits.

    Avancement, connectivités et solutions se saisissent désormais PAR USAGE
    (``UsageProjetForm``) et sont compilés au niveau du projet. Les
    départements du projet restent saisis ici (ils s'ajoutent à ceux des usages).
    """

    nom: TexteNettoye = Field(min_length=1, max_length=200)
    description: TexteNettoye = Field(default="", max_length=5000)
    echelle: TexteNettoye = Field(default="", max_length=100)
    mutualisation: TexteNettoye = Field(default="", max_length=100)
    soutien: TexteNettoye = Field(default="", max_length=100)
    dev_interne: bool = False
    contrats: list[int] = Field(default_factory=list)
    departements: list[int] = Field(default_factory=list)

    @field_validator("contrats", "departements")
    @classmethod
    def _ids_positifs(cls, ids: list[int]) -> list[int]:
        return [i for i in ids if i > 0]


def avancement_depuis_niveau(niveau: int) -> str:
    """Position du curseur d'avancement → valeur : 0 = non renseigné, 1..5 =
    AVANCEMENTS dans l'ordre de maturité. ValueError hors bornes."""
    if not 0 <= niveau <= len(AVANCEMENTS):
        raise ValueError("niveau d'avancement hors bornes")
    return AVANCEMENTS[niveau - 1] if niveau else ""


def niveau_avancement(avancement: str) -> int:
    """Inverse de ``avancement_depuis_niveau`` (0 si vide ou inconnu)."""
    return AVANCEMENTS.index(avancement) + 1 if avancement in AVANCEMENTS else 0


class UsageProjetForm(BaseModel):
    """Un cas d'usage dans un projet : ses propres caractéristiques."""

    # Nom propre au projet (vide = nom du cas d'usage)
    nom: TexteNettoye = Field(default="", max_length=200)
    description: TexteNettoye = Field(default="", max_length=5000)
    avancement: TexteNettoye = Field(default="", max_length=100)
    departements: list[int] = Field(default_factory=list)
    solutions: list[int] = Field(default_factory=list)
    connectivites: list[int] = Field(default_factory=list)

    @field_validator("avancement")
    @classmethod
    def _avancement_connu(cls, valeur: str) -> str:
        if valeur and valeur not in AVANCEMENTS:
            raise ValueError("avancement inconnu")
        return valeur

    @field_validator("departements", "solutions", "connectivites")
    @classmethod
    def _ids_positifs(cls, ids: list[int]) -> list[int]:
        # Dédoublonnés, ordre conservé
        return list(dict.fromkeys(i for i in ids if i > 0))


class SolutionCreationForm(BaseModel):
    """Nouvelle solution saisie depuis le formulaire d'un cas d'usage.
    Type et partenaire inconnus sont ignorés par le service (listes fermées)."""

    nom: TexteCompacte = Field(min_length=1, max_length=200)
    type: TexteCompacte = Field(default="", max_length=100)
    partenaire: int = Field(default=0, ge=0)


class CasUsageSelectionForm(BaseModel):
    """Liaison de cas d'usage existants (mode « select »)."""

    cas_usage_ids: list[int] = Field(min_length=1)

    @field_validator("cas_usage_ids")
    @classmethod
    def _ids_positifs(cls, ids: list[int]) -> list[int]:
        ids = [i for i in ids if i > 0]
        if not ids:
            raise ValueError("aucun cas d'usage sélectionné")
        return ids


class CasUsageCreationForm(BaseModel):
    """Création d'un nouveau cas d'usage (mode « create »)."""

    nom: TexteNettoye = Field(min_length=1, max_length=200)
    theme: TexteNettoye = Field(default="", max_length=100)


class PartenaireForm(BaseModel):
    nom: TexteNettoye = Field(min_length=1, max_length=200)
    roles: TexteNettoye = Field(default="", max_length=100)
    url: str = Field(default="", max_length=300)

    @field_validator("url")
    @classmethod
    def _valider_url(cls, valeur: str) -> str:
        return _url_http_ou_vide(valeur)


class ProgrammeForm(BaseModel):
    nom: TexteNettoye = Field(min_length=1, max_length=200)
    info_web: str = Field(default="", max_length=300)
    echelle: TexteNettoye = Field(default="", max_length=100)

    @field_validator("info_web")
    @classmethod
    def _valider_url(cls, valeur: str) -> str:
        return _url_http_ou_vide(valeur)


class DocumentForm(BaseModel):
    titre: TexteNettoye = Field(min_length=1, max_length=300)
    lien: str = Field(default="", max_length=300)
    type: TexteNettoye = Field(default="", max_length=100)

    @field_validator("lien")
    @classmethod
    def _valider_url(cls, valeur: str) -> str:
        return _url_http_ou_vide(valeur)


# Droits attribuables depuis la console administrateur (parité v1 :
# « Extention » est un état transitoire demandé par l'utilisateur, pas attribué)
DROITS_ATTRIBUABLES = (
    DROIT_ADMINISTRATEUR,
    DROIT_EDITEUR,
    DROIT_LECTEUR,
    DROIT_EN_ATTENTE,
)

__all__ = [
    "DROITS",
    "DROITS_ATTRIBUABLES",
    "DROIT_ADMINISTRATEUR",
    "DROIT_EDITEUR",
    "DROIT_EN_ATTENTE",
    "DROIT_EXTENTION",
    "DROIT_LECTEUR",
    "DROIT_VISITEUR",
]
