"""Client api-adresse.data.gouv.fr : géocodage borné et validé.

- chaque géocodage est borné à 3 s, attente d'un créneau comprise (délai
  httpx ET ``asyncio.wait_for``) : un échec de géocodage n'est jamais un
  échec de page (faiblesse v1 n°10) ;
- un client HTTP et un sémaphore PARTAGÉS (5 appels simultanés au plus pour
  tout le processus, quel que soit le nombre de requêtes en cours) ; une même
  requête demandée en parallèle par plusieurs chargements de la carte ne part
  qu'une fois (les suivants attendent son résultat) ;
- validation départementale : un résultat hors du département attendu est
  rejeté (le repli préfecture est géré par le GeoResolver appelant) ;
- réponse hors contrat (non JSON, sans ``features``, feature sans géométrie ou
  aux coordonnées invalides) : traitée comme un échec, jamais une erreur 500 ;
- cache mémoire : un point trouvé est gardé pour la durée du processus ;
  l'absence de résultat et les échecs (réseau, délai, réponse hors contrat)
  sont gardés 10 min (cache négatif) — une API en panne n'est pas
  réinterrogée à chaque chargement de la carte.
"""

import asyncio
import logging
import math
import time
from collections.abc import Callable

import httpx

logger = logging.getLogger(__name__)

_API_URL = "https://api-adresse.data.gouv.fr/search/"

DELAI_APPEL_S = 3.0
PARALLELISME = 5
DUREE_CACHE_NEGATIF_S = 600.0


def stored_coords(fields: dict) -> tuple[float, float] | None:
    """Coordonnées stockées dans Grist (latitude/longitude), ou None si absentes/invalides."""
    try:
        lat = float(str(fields.get("latitude") or "").replace(",", "."))
        lng = float(str(fields.get("longitude") or "").replace(",", "."))
        if lat or lng:
            return (lat, lng)
    except (ValueError, TypeError):
        pass
    return None


def _feature_dep(props: dict) -> str:
    """Code département d'un résultat api-adresse (context ou citycode)."""
    ctx = str(props.get("context") or "")
    if ctx:
        first = ctx.split(",")[0].strip()
        if first:
            return first
    citycode = str(props.get("citycode") or "")
    if citycode[:2] in ("2A", "2B"):
        return citycode[:2]
    return citycode[:3] if citycode[:2] == "97" else citycode[:2]


def _point(feature: dict) -> tuple[float, float] | None:
    """(lat, lng) d'une feature GeoJSON, ou None si sa géométrie est absente
    ou invalide (l'API renvoie [longitude, latitude])."""
    geometrie = feature.get("geometry")
    if not isinstance(geometrie, dict):
        return None
    coordonnees = geometrie.get("coordinates")
    if not isinstance(coordonnees, list | tuple) or len(coordonnees) < 2:
        return None
    try:
        lng, lat = float(coordonnees[0]), float(coordonnees[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lng)):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return (lat, lng)


def _coordonnees(donnees: object, expected_dep: str | None) -> tuple[float, float] | None:
    """Premier résultat exploitable (du département attendu s'il est fourni),
    ou None. ValueError si la réponse n'a pas la forme attendue."""
    if not isinstance(donnees, dict):
        raise ValueError("réponse hors contrat")
    features = donnees.get("features", [])
    if not isinstance(features, list):
        raise ValueError("réponse hors contrat")
    for feature in features:
        if not isinstance(feature, dict):
            continue
        if expected_dep:
            proprietes = feature.get("properties")
            if _feature_dep(proprietes if isinstance(proprietes, dict) else {}) != expected_dep:
                continue
        point = _point(feature)
        if point is not None:
            return point
    return None


class GeocodeClient:
    """Un seul par processus (fabrique de ``dependencies``) : il porte le cache,
    le client HTTP et le sémaphore partagés.

    ``transport`` : transport httpx de remplacement (tests : MockTransport).
    """

    def __init__(
        self,
        timeout_seconds: float = DELAI_APPEL_S,
        *,
        parallelisme: int = PARALLELISME,
        duree_cache_negatif_s: float = DUREE_CACHE_NEGATIF_S,
        transport: httpx.AsyncBaseTransport | None = None,
        horloge: Callable[[], float] = time.monotonic,
    ):
        self._timeout = timeout_seconds
        self._parallelisme = parallelisme
        self._duree_cache_negatif = duree_cache_negatif_s
        self._transport = transport
        self._horloge = horloge
        self._trouves: dict[str, tuple[float, float]] = {}
        self._negatifs: dict[str, float] = {}  # clé → échéance (horloge)
        self._client: httpx.AsyncClient | None = None
        self._semaphore: asyncio.Semaphore | None = None
        # Géocodages en cours, par clé (une seule requête pour N demandeurs)
        self._en_vol: dict[str, asyncio.Future[tuple[float, float] | None]] = {}
        self._boucle: asyncio.AbstractEventLoop | None = None

    def _ressources(self) -> tuple[httpx.AsyncClient, asyncio.Semaphore]:
        """Client HTTP et sémaphore partagés, liés à la boucle d'événements
        courante — une seule en production (mono-worker) ; recréés si la
        boucle change (tests, scripts : une boucle par exécution)."""
        boucle = asyncio.get_running_loop()
        if self._client is None or self._semaphore is None or self._boucle is not boucle:
            self._client = httpx.AsyncClient(timeout=self._timeout, transport=self._transport)
            self._semaphore = asyncio.Semaphore(self._parallelisme)
            self._en_vol = {}
            self._boucle = boucle
        return self._client, self._semaphore

    def _en_cache_negatif(self, cle: str) -> bool:
        echeance = self._negatifs.get(cle)
        if echeance is None:
            return False
        if self._horloge() < echeance:
            return True
        del self._negatifs[cle]
        return False

    async def geocode(
        self,
        query: str,
        expected_dep: str | None = None,
        municipality: bool = False,
    ) -> tuple[float, float] | None:
        """Géocode une requête. Retourne (lat, lng) ou None — ne lève jamais
        sur une erreur réseau ou une réponse inattendue.

        - ``municipality=True`` restreint aux communes (type=municipality) ;
        - ``expected_dep`` : seul un résultat de ce département est retenu.
        """
        if not query or not query.strip():
            return None
        query = query.strip()
        cle = f"{query}|{expected_dep or ''}|{int(municipality)}"
        if cle in self._trouves:
            return self._trouves[cle]
        if self._en_cache_negatif(cle):
            return None
        client, semaphore = self._ressources()
        tache = self._en_vol.get(cle)
        if tache is None:
            en_vol = self._en_vol
            tache = asyncio.ensure_future(
                self._interroger(client, semaphore, cle, query, expected_dep, municipality)
            )
            en_vol[cle] = tache
            tache.add_done_callback(lambda _fin: en_vol.pop(cle, None))
        # shield : un demandeur annulé n'interrompt pas la requête partagée
        return await asyncio.shield(tache)

    @staticmethod
    async def _appeler(
        client: httpx.AsyncClient, semaphore: asyncio.Semaphore, params: dict
    ) -> httpx.Response:
        async with semaphore:
            return await client.get(_API_URL, params=params)

    async def _interroger(
        self,
        client: httpx.AsyncClient,
        semaphore: asyncio.Semaphore,
        cle: str,
        query: str,
        expected_dep: str | None,
        municipality: bool,
    ) -> tuple[float, float] | None:
        params: dict = {"q": query, "limit": 8}
        if municipality:
            params["type"] = "municipality"
        try:
            # Délai global : attente d'un créneau du sémaphore + requête
            reponse = await asyncio.wait_for(
                self._appeler(client, semaphore, params), timeout=self._timeout
            )
            reponse.raise_for_status()
            resultat = _coordonnees(reponse.json(), expected_dep)
        except (
            httpx.HTTPError,  # réseau, délai httpx, statut 4xx/5xx
            TimeoutError,  # asyncio.wait_for
            ValueError,  # réponse non JSON ou hors contrat
            KeyError,
            TypeError,
            IndexError,
        ) as exc:
            logger.warning("GEOCODAGE_ECHOUE '%s' : %s (nouvel essai dans %d min)",
                           query, type(exc).__name__, self._duree_cache_negatif // 60)
            resultat = None
        if resultat is None:
            self._negatifs[cle] = self._horloge() + self._duree_cache_negatif
        else:
            self._trouves[cle] = resultat
        return resultat
