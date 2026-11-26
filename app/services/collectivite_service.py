"""Fiche collectivité : choix des formulaires, projets liés, création/édition.

Règles :
- les champs FORMULE (num_dep, reg) ne sont JAMAIS écrits (piège Grist n°5) ;
- seuls les champs de la liste blanche du formulaire sont transmis ;
- les valeurs Choice sont contrôlées contre les choix configurés + utilisés ;
- coordonnées (latitude/longitude, colonnes Texte saisissables) : géocodées à
  l'écriture — création, changement d'adresse ou coordonnées absentes. Seul un
  point réellement géocodé est stocké (jamais un repli préfecture). Adresse
  changée mais géocodage en échec : les anciennes coordonnées sont vidées (la
  carte recalcule le point). Adresse inchangée : coordonnées conservées (une
  correction manuelle dans Grist n'est pas écrasée : la décision se prend sur
  la fiche RELUE dans Grist, pas sur le cache). Pas de transaction Grist :
  une saisie faite dans Grist entre cette relecture et l'écriture (quelques
  dizaines de millisecondes) peut encore être écrasée. Un échec de géocodage
  n'empêche jamais l'enregistrement.
"""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar

import anyio
import anyio.from_thread

from app.repositories.base import GristError, extract_values, ref_ids
from app.repositories.collectivite_repository import CollectiviteRepositoryProtocol
from app.repositories.projet_repository import ProjetRepositoryProtocol
from app.repositories.reference_repository import ReferenceRepositoryProtocol
from app.repositories.types import TABLE_COLLECTIVITES, CollectiviteRecord, ProjetRecord
from app.services.geo_service import GeoResolver
from app.services.geocode_client import GeocodeClient, stored_coords
from app.services.types import CollectiviteForm

logger = logging.getLogger(__name__)

T = TypeVar("T")


def _executer(fonction: Callable[[], Coroutine[Any, Any, T]]) -> T:
    """Exécute une coroutine depuis le code synchrone d'une route (thread de
    travail AnyIO) : sur la boucle de l'application, celle du client HTTP
    partagé. Hors de ce contexte (scripts, tests unitaires) : boucle dédiée."""
    try:
        return anyio.from_thread.run(fonction)
    except anyio.NoEventLoopError:
        return asyncio.run(_attendre(fonction))


async def _attendre(fonction: Callable[[], Coroutine[Any, Any, T]]) -> T:
    return await fonction()


def _adresse_normalisee(valeur: object) -> str:
    return " ".join(str(valeur or "").split()).casefold()


def _texte_coordonnee(valeur: float) -> str:
    """Colonnes latitude/longitude de type Texte : point décimal, 6 décimales
    au plus (≈ 10 cm)."""
    return str(round(valeur, 6))


class CollectiviteService:
    def __init__(
        self,
        collectivites: CollectiviteRepositoryProtocol,
        projets: ProjetRepositoryProtocol,
        references: ReferenceRepositoryProtocol,
        geocode: GeocodeClient | None = None,
    ):
        self._collectivites = collectivites
        self._projets = projets
        self._references = references
        # None : pas de géocodage à l'écriture (coordonnées jamais touchées)
        self._geocode = geocode

    # --- Choix des formulaires ---

    def form_choices(self) -> dict:
        """Choix configurés (widgetOptions) complétés des valeurs utilisées,
        dans l'ordre configuré (comportement v1)."""
        configures = self._references.get_configured_choices(TABLE_COLLECTIVITES)
        records = self._collectivites.list_all()
        choix: dict[str, list[str]] = {}
        for champ in ("statut", "couverture"):
            utilises: set[str] = set()
            for record in records:
                utilises.update(extract_values(record.get(champ)))
            base = configures.get(champ, [])
            choix[champ] = list(base) + sorted(utilises - set(base))
        return {
            "statut": choix["statut"],
            "couverture": choix["couverture"],
            "departements": self._references.list_departements(),
        }

    def is_valid_choice(self, champ: str, valeur: str) -> bool:
        if not valeur:
            return True  # « — » (vide) toujours accepté
        return valeur in self.form_choices().get(champ, [])

    # --- Projets liés ---

    def projets_lies(self, collectivite: CollectiviteRecord) -> list[ProjetRecord]:
        """RefList directe + recherche inverse (robustesse v1 conservée)."""
        ids = set(ref_ids(collectivite.get("projets")))
        tous = self._projets.list_all()
        cid = collectivite["id"]
        for projet in tous:
            if cid in self._projets.collectivites_porteuses(projet):
                ids.add(projet["id"])
        return [p for p in tous if p["id"] in ids]

    # --- Écritures (liste blanche, jamais les formules) ---

    def create(self, formulaire: CollectiviteForm) -> int:
        fields = self._fields(formulaire)
        fields.update(self._localisation(formulaire, ancien=None))
        return self._collectivites.create(fields)

    def update(self, record_id: int, formulaire: CollectiviteForm) -> None:
        fields = self._fields(formulaire)
        if self._geocode is not None:
            # Décision prise sur la fiche RELUE dans Grist, pas sur le cache
            # (jusqu'à 5 min de retard) : des coordonnées saisies à la main
            # dans Grist juste avant ne sont pas écrasées. Relecture en échec :
            # coordonnées laissées telles quelles, enregistrement maintenu.
            try:
                ancien = self._collectivites.get_frais(record_id)
            except GristError as exc:
                logger.warning("GEOCODAGE_ECRITURE_IMPOSSIBLE collectivite=%s "
                               "(relecture : %s)", record_id, type(exc).__name__)
            else:
                fields.update(self._localisation(formulaire, ancien=ancien))
        self._collectivites.update(record_id, fields)

    @staticmethod
    def _fields(formulaire: CollectiviteForm) -> dict:
        # num_dep et region sont des formules Grist (déduites de departement) : exclues.
        return {
            "nom": formulaire.nom,
            "siren": formulaire.siren,
            "statut": formulaire.statut,
            "couverture": formulaire.couverture,
            "departement": formulaire.departement,
            "site_web": formulaire.site_web,
            "adresse": formulaire.adresse,
        }

    # --- Coordonnées géocodées à l'écriture ---

    def _localisation(
        self, formulaire: CollectiviteForm, ancien: CollectiviteRecord | None
    ) -> dict:
        """Champs latitude/longitude à écrire ({} : laissés tels quels)."""
        if self._geocode is None:
            return {}
        adresse_changee = ancien is not None and (
            _adresse_normalisee(ancien.get("adresse"))
            != _adresse_normalisee(formulaire.adresse)
        )
        if (
            ancien is not None
            and not adresse_changee
            and stored_coords(dict(ancien)) is not None
        ):
            return {}
        coords = self._geocoder(formulaire)
        if coords is not None:
            return {
                "latitude": _texte_coordonnee(coords[0]),
                "longitude": _texte_coordonnee(coords[1]),
            }
        if adresse_changee:
            # L'ancien point ne correspond plus à l'adresse : la carte le
            # recalculera (repli préfecture, puis nouvel essai de géocodage)
            logger.warning(
                "COORDONNEES_VIDEES collectivite=%s adresse modifiée, géocodage "
                "sans résultat", ancien["id"] if ancien is not None else "?",
            )
            return {"latitude": "", "longitude": ""}
        return {}

    def _geocoder(self, formulaire: CollectiviteForm) -> tuple[float, float] | None:
        """Point géocodé (adresse, sinon ville tirée du nom) validé contre le
        département de la fiche ; None si rien de précis n'est trouvé."""
        geocode = self._geocode
        if geocode is None:
            return None
        try:
            departements = self._references.list_departements()
            regions = self._references.list_regions()
            departement = next(
                (d for d in departements if d["id"] == formulaire.departement), None
            )
            champs = {
                "nom": formulaire.nom,
                "adresse": formulaire.adresse,
                "num_dep": str(departement.get("num_dep") or "") if departement else "",
                "dep": str(departement.get("nom") or "") if departement else "",
                "reg": str(departement.get("region") or "") if departement else "",
            }
            resolver = GeoResolver(departements, regions=regions)

            async def _localiser() -> tuple[float, float] | None:
                return await resolver.resolve(champs, geocode.geocode, avec_repli=False)

            return _executer(_localiser)
        except Exception as exc:  # enrichissement facultatif : jamais bloquant
            logger.warning("GEOCODAGE_ECRITURE_IMPOSSIBLE (%s)", type(exc).__name__)
            return None
