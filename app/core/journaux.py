"""Journalisation : filtres posés au démarrage (invariant « erreurs sobres »).

- ``FiltreMasquageGrist`` : retire le DOC_ID, l'URL du serveur Grist (et la
  clé API, par précaution) des messages et des traces. Indispensable pour
  urllib3, dont les avertissements de relance écrivent l'hôte Grist et le
  chemin ``/api/docs/{DOC_ID}/…`` ; posé aussi sur ``uvicorn.error`` (traces
  des exceptions non gérées) et sur le handler racine de l'application.
  ``build_grist_api`` (grist_session.py) pose le MÊME filtre sur les loggers
  urllib3, pour les scripts qui n'importent pas l'application web.
- ``FiltreAccesHealth`` : retire du journal d'accès uvicorn les appels réussis
  à ``/health`` (sondes Docker toutes les 30 s : ~80 % des lignes sinon).
- ``FiltreAccesSansRequete`` : masque la query string dans ce même journal
  (code d'autorisation et state du retour de l'IdP).
- httpx et httpcore (appels à l'IdP et au géocodage) relevés au niveau
  WARNING : la racine est en INFO (main.py), et httpx y écrivait sinon
  chaque requête avec son URL (adresse géocodée comprise).

Les filtres sont posés sur les LOGGERS (et non seulement sur leurs handlers) :
uvicorn configure ses handlers avant d'importer l'application, et
``logging.config.dictConfig`` ne retire jamais les filtres d'un logger.
"""

import logging
import re
import traceback
from collections.abc import Iterable
from urllib.parse import urlsplit

MASQUE_DOC = "<doc>"
MASQUE_GRIST = "<grist>"
MASQUE_CLE = "<cle>"

# Chemin d'API Grist : /api/docs/{DOC_ID}/… — masqué quel que soit l'identifiant
_CHEMIN_DOC = re.compile(r"/api/docs/[^/\s'\"?]+")

# Loggers dont les messages peuvent contenir l'URL ou le document Grist
LOGGERS_A_MASQUER = (
    "urllib3.connectionpool",
    "urllib3.util.retry",
    "uvicorn.error",
)

# Clients HTTP (IdP, géocodage) : httpx journalise CHAQUE requête en INFO,
# URL comprise (« HTTP Request: GET https://… ») ; seuls leurs avertissements
# et erreurs sont gardés
LOGGERS_HTTP_SORTANTS = ("httpx", "httpcore")


class FiltreMasquageGrist(logging.Filter):
    """Réécrit le message (et la trace) d'un enregistrement sans valeur Grist.

    Ne supprime jamais un enregistrement : il est seulement assaini.
    """

    def __init__(self, doc_id: str = "", serveur_url: str = "", cle_api: str = ""):
        super().__init__()
        remplacements: list[tuple[str, str]] = []
        # Les plus longues d'abord : l'URL complète avant son seul hôte
        url = serveur_url.strip().rstrip("/")
        if url:
            remplacements.append((url, MASQUE_GRIST))
            hote = urlsplit(url).netloc
            if hote:
                remplacements.append((hote, MASQUE_GRIST))
                nom_hote = urlsplit(url).hostname or ""
                if nom_hote and nom_hote != hote:
                    remplacements.append((nom_hote, MASQUE_GRIST))
        # Valeurs trop courtes ignorées : elles masqueraient des mots ordinaires
        if len(doc_id.strip()) >= 4:
            remplacements.append((doc_id.strip(), MASQUE_DOC))
        if len(cle_api.strip()) >= 8:
            remplacements.append((cle_api.strip(), MASQUE_CLE))
        self._remplacements = remplacements

    def masquer(self, texte: str) -> str:
        for valeur, masque in self._remplacements:
            texte = texte.replace(valeur, masque)
        return _CHEMIN_DOC.sub(f"/api/docs/{MASQUE_DOC}", texte)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # arguments incohérents : laisser le module logging signaler
            return True
        masque = self.masquer(message)
        if masque != message:
            record.msg = masque
            record.args = None
        if record.exc_info and not record.exc_text:
            # Pré-formate la trace (les formateurs réutilisent exc_text)
            trace = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = self.masquer(trace.rstrip("\n"))
        elif record.exc_text:
            record.exc_text = self.masquer(record.exc_text)
        if record.stack_info:
            record.stack_info = self.masquer(record.stack_info)
        return True


class FiltreAccesHealth(logging.Filter):
    """Écarte du journal d'accès uvicorn les appels réussis à /health.

    Les échecs (statut ≥ 400) restent journalisés : ils sont significatifs.
    Format des arguments uvicorn : (client, méthode, chemin, version, statut).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 5:
            return True
        chemin, statut = args[2], args[4]
        if not isinstance(chemin, str) or chemin.split("?", 1)[0] != "/health":
            return True
        try:
            return int(str(statut)) >= 400
        except (TypeError, ValueError):
            return True


MASQUE_REQUETE = "<masqué>"


class FiltreAccesSansRequete(logging.Filter):
    """Retire la query string des lignes du journal d'accès uvicorn.

    Le retour de l'IdP (``/auth/callback?code=…&state=…&session_state=…``)
    y écrivait en clair le code d'autorisation, le state et l'identifiant de
    session SSO de l'IdP. Aucune route de l'application ne lit de paramètre
    de requête hors de ce retour : la query string est masquée partout (sa
    présence reste visible : ``?<masqué>``), comme dans le journal d'audit
    (chemin sans query). Ne supprime jamais une ligne.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) < 5:
            return True
        chemin = args[2]
        if isinstance(chemin, str) and "?" in chemin:
            record.args = (*args[:2], f"{chemin.split('?', 1)[0]}?{MASQUE_REQUETE}",
                           *args[3:])
        return True


def poser_filtre(cible: logging.Filterer, filtre: logging.Filter) -> None:
    """Pose le filtre une seule fois par type (rechargements, tests)."""
    for existant in list(cible.filters):
        if type(existant) is type(filtre):
            cible.removeFilter(existant)
    cible.addFilter(filtre)


def configurer_journaux(
    masquage: FiltreMasquageGrist,
    handlers_racine: Iterable[logging.Handler] = (),
) -> None:
    """Pose les filtres de journalisation et le niveau des clients HTTP
    sortants (idempotent)."""
    for nom in LOGGERS_A_MASQUER:
        poser_filtre(logging.getLogger(nom), masquage)
    for handler in handlers_racine:
        poser_filtre(handler, masquage)
    acces = logging.getLogger("uvicorn.access")
    poser_filtre(acces, FiltreAccesHealth())
    poser_filtre(acces, FiltreAccesSansRequete())
    for nom in LOGGERS_HTTP_SORTANTS:
        logging.getLogger(nom).setLevel(logging.WARNING)
