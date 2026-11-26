"""Fabrique du client pygrister partagé.

Seul endroit de l'application où vivent la clé API et l'URL du serveur Grist.
Les erreurs remontées plus haut (base.py) sont reformulées sans doc ID ni URL.

- timeout global (connect, read) via ``request_options`` ;
- relances bornées : connexion impossible (la requête n'est pas partie) et
  502/503/504 sur les GET uniquement (les écritures ne sont pas idempotentes).
  JAMAIS de relance sur délai de lecture dépassé (``read=0``) : un Grist qui
  ne répond pas coûterait sinon 3 × le délai de lecture par appel. L'en-tête
  ``Retry-After`` (503, 429) est IGNORÉ : urllib3 dormait sinon la durée
  annoncée (jusqu'à 6 h) à chaque relance, hors de tout délai, verrou de
  table et lecture unique tenus ;
- **échéance totale par appel** (``GRIST_TIMEOUT_TOTAL``, par défaut
  2 × délai de lecture) : le délai de lecture ne borne que CHAQUE réception ;
  des en-têtes ou un corps livrés au goutte-à-goutte tenaient sinon, sans
  limite, la lecture unique de la table ou son verrou d'écriture. Au-delà de
  l'échéance, un minuteur coupe la connexion en cours (même pendant la
  réception des en-têtes), aucune relance n'est faite (pas même celle d'une
  réponse 502/503/504 dont la vidange ou l'attente a franchi l'échéance :
  voir ``RetrySansDelaiDeLecture.sleep``), et l'appel lève
  ``requests.ReadTimeout`` — reformulé en GristError transitoire (copie de
  secours) par base.py, y compris quand l'échéance tombe pendant
  l'établissement d'une connexion (résolution DNS ou connexion TCP lentes :
  voir ``RetrySansDelaiDeLecture.increment``). Le corps est lu dans
  l'adaptateur, par blocs (``read1``), avant de rendre la réponse à
  pygrister ;
- erreur HTTP à corps non JSON (page d'un proxy) : statut conservé (voir
  ``ApiCallerParThread.apicall``) ;
- ``pool_maxsize`` dimensionné pour les lectures parallèles de la restitution,
  attente BORNÉE d'une connexion libre quand le pool est plein ;
- client thread-safe : la dernière requête/réponse de pygrister est propre à
  chaque thread (sinon une réponse peut être attribuée à la mauvaise table) ;
- ``GRIST_RAISE_ERROR='N'`` : les status HTTP sont vérifiés par ``base.py``,
  qui produit des erreurs sobres (jamais de stacktrace utilisateur) ;
- journaux urllib3 (relances) : adresse du serveur et doc ID masqués.
"""

import logging
import socket
import threading
import time
from types import TracebackType
from typing import Any, Self, cast

import requests
from pygrister.api import GristApi
from pygrister.apicaller import ApiCaller
from pygrister.config import Configurator
from requests import PreparedRequest, Response, Session
from requests.adapters import HTTPAdapter
from urllib3.connectionpool import ConnectionPool, HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import (
    DecodeError,
    EmptyPoolError,
    MaxRetryError,
    ProtocolError,
    ReadTimeoutError,
    ResponseError,
    SSLError,
)
from urllib3.response import BaseHTTPResponse
from urllib3.util.retry import Retry

from app.core.config import Settings
from app.core.journaux import FiltreMasquageGrist, poser_filtre

# Connexions simultanées vers Grist (borne dure : protège le Grist partagé)
POOL_MAXSIZE = 8

# Journaux urllib3 susceptibles de citer l'URL complète d'une requête
_JOURNAUX_URLLIB3 = ("urllib3.connectionpool", "urllib3.util.retry")

# Taille maximale d'un bloc lu dans le corps d'une réponse (l'échéance est
# vérifiée entre deux blocs ; read1 rend ce qui est arrivé sans attendre plus)
_TAILLE_BLOC = 64 * 1024
# Après l'échéance, intervalle de surveillance d'une connexion encore en cours
# d'établissement (aucun socket à couper avant la fin de la connexion TCP)
_INTERVALLE_SURVEILLANCE_S = 0.05


def delai_total(settings: Settings) -> float:
    """Échéance totale d'un appel : ``GRIST_TIMEOUT_TOTAL`` s'il est fixé,
    sinon 2 × délai de lecture, et jamais moins que connexion + lecture."""
    if settings.GRIST_TIMEOUT_TOTAL > 0:
        return settings.GRIST_TIMEOUT_TOTAL
    return max(
        2 * settings.GRIST_TIMEOUT_READ,
        settings.GRIST_TIMEOUT_CONNECT + settings.GRIST_TIMEOUT_READ,
    )


def build_grist_api(settings: Settings, pool_maxsize: int = POOL_MAXSIZE) -> GristApi:
    """Construit le client Grist configuré pour l'instance self-managed FDR."""
    configurator = Configurator(
        config={
            "GRIST_API_KEY": settings.GRIST_API_KEY,
            "GRIST_DOC_ID": settings.GRIST_DOC_ID,
            "GRIST_SELF_MANAGED": "Y",
            "GRIST_SELF_MANAGED_HOME": settings.GRIST_SERVER_URL,
            "GRIST_SELF_MANAGED_SINGLE_ORG": "Y",
            "GRIST_RAISE_ERROR": "N",
        }
    )
    caller = ApiCallerParThread(
        configurator,
        request_options={
            "timeout": (settings.GRIST_TIMEOUT_CONNECT, settings.GRIST_TIMEOUT_READ)
        },
    )
    caller.session = _build_session(settings, pool_maxsize)
    _masquer_adresse_dans_les_journaux(settings)
    return GristApi(custom_apicaller=caller)


class ApiCallerParThread(ApiCaller):
    """ApiCaller sans état partagé entre threads.

    pygrister range la dernière requête et la dernière réponse sur l'INSTANCE
    (``self.request`` / ``self.response``), puis les relit pour décoder le
    résultat (``apicall``) et tester le succès (``GristApi.ok``). Avec un
    client unique servant le threadpool et les lectures parallèles de la
    restitution, un thread pouvait décoder la réponse d'un autre. Ici, ces
    deux attributs sont propres à chaque thread ; la ``requests.Session``
    (pool de connexions thread-safe) reste partagée.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._par_thread = threading.local()
        super().__init__(*args, **kwargs)

    # Propriétés à la place des attributs d'instance de pygrister (même type)
    @property
    def request(self) -> PreparedRequest | None:
        return getattr(self._par_thread, "request", None)

    @request.setter
    def request(  # pyright: ignore[reportIncompatibleVariableOverride]
        self, valeur: PreparedRequest | None
    ) -> None:
        self._par_thread.request = valeur

    @property
    def response(self) -> Response | None:
        return getattr(self._par_thread, "response", None)

    @response.setter
    def response(  # pyright: ignore[reportIncompatibleVariableOverride]
        self, valeur: Response | None
    ) -> None:
        self._par_thread.response = valeur

    def apicall(self, *args: Any, **kwargs: Any) -> tuple[int, Any]:
        """Appel pygrister ; une réponse d'ERREUR (statut >= 300) dont le corps
        n'est pas un objet JSON (page d'erreur HTML d'un proxy, corps vide ou
        texte) est remplacée par un corps d'erreur sobre.

        Sans cela, pygrister (``list_records``, ``add_records``…) indexait ce
        texte, levait ``TypeError`` et le statut HTTP était perdu : la panne
        (500, 520…) devenait une « réponse hors contrat », sans copie de
        secours, et un 404 ne valait plus « table absente ». Une réponse 200
        non JSON reste « hors contrat » (contrôlée par base.py)."""
        statut, corps = super().apicall(*args, **kwargs)
        if statut >= 300 and not isinstance(corps, dict):
            corps = {"error": "Réponse d'erreur non JSON"}
        return statut, corps


class RetrySansDelaiDeLecture(Retry):
    """Relances urllib3 qui ne rejouent JAMAIS un délai de lecture dépassé.

    Même effet que ``read=0`` sur les délais de lecture (un Grist qui ne
    répond pas coûtait 3 × GRIST_TIMEOUT_READ par appel), mais une connexion
    persistante coupée par le serveur avant la réponse (``ProtocolError``,
    erreur immédiate) reste relancée sur un GET, comme une connexion refusée.
    """

    def increment(
        self,
        method: str | None = None,
        url: str | None = None,
        response: BaseHTTPResponse | None = None,
        error: Exception | None = None,
        _pool: ConnectionPool | None = None,
        _stacktrace: TracebackType | None = None,
    ) -> Self:
        if isinstance(error, ReadTimeoutError):
            raise error.with_traceback(_stacktrace)
        if _echeance_depassee():
            # Échéance totale de l'appel dépassée : aucune relance. Toujours la
            # fin des relances (ReadTimeout), jamais l'erreur brute : une erreur
            # de connexion (NameResolutionError, ConnectTimeoutError…) sortie
            # hors MaxRetryError traverse requests sans conversion (page 500
            # au lieu d'une GristError transitoire et de la copie de secours)
            raise _echeance_atteinte(_pool, url) from error
        return super().increment(method, url, response, error, _pool, _stacktrace)

    def sleep(self, response: BaseHTTPResponse | None = None) -> None:
        """Appelé par urllib3 juste avant de relancer, APRÈS avoir vidé la
        réponse à rejouer (502/503/504). L'échéance peut expirer pendant
        cette vidange (corps au goutte-à-goutte) ou pendant l'attente entre
        deux essais : le minuteur, sa coupure faite, ne surveille plus rien,
        et la relance partirait hors échéance. Elle n'est donc pas faite."""
        if _echeance_depassee():
            raise _echeance_atteinte()
        super().sleep(response)
        if _echeance_depassee():
            raise _echeance_atteinte()


def _echeance_atteinte(pool: ConnectionPool | None = None, url: str | None = None) -> MaxRetryError:
    """Fin des relances pour échéance dépassée — convertie en
    ``requests.ReadTimeout`` par ``AdaptateurPoolBorne.send``."""
    return MaxRetryError(
        cast(ConnectionPool, pool), url or "", ResponseError("Échéance totale dépassée")
    )


# ---------------------------------------------------------------------------
# Échéance totale par appel
# ---------------------------------------------------------------------------

# Appel en cours du thread (posé par AdaptateurPoolBorne.send) : les pools
# urllib3 y inscrivent la connexion utilisée, dans le même thread
_appel_courant = threading.local()


def _echeance_courante() -> "_Echeance | None":
    return getattr(_appel_courant, "echeance", None)


def _echeance_depassee() -> bool:
    echeance = _echeance_courante()
    return echeance is not None and echeance.depassee


def _couper(connexion: Any) -> bool:
    """Coupe le socket d'une connexion (débloque une réception en cours dans
    un autre thread). Méthode de ``socket.socket`` : sur un socket TLS, la
    surcharge de ``SSLSocket.shutdown`` modifierait l'objet TLS en cours
    d'utilisation. False s'il n'y a pas (encore) de socket."""
    sock = getattr(connexion, "sock", None)
    if sock is None:
        return False
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass
    return True


class _Echeance:
    """Échéance totale d'un appel vers Grist.

    La connexion tenue par l'appel est inscrite (``tenir``) quand le pool la
    fournit et désinscrite (``rendre``) AVANT d'être remise au pool, sous le
    même verrou que la coupure : le minuteur ne coupe jamais une connexion
    déjà rendue au pool, donc utilisée par un autre appel."""

    __slots__ = ("depassee", "termine", "_connexion", "_verrou")

    def __init__(self) -> None:
        self.depassee = False
        self.termine = False
        self._connexion: Any = None
        self._verrou = threading.Lock()

    def tenir(self, connexion: Any) -> None:
        with self._verrou:
            self._connexion = connexion

    def rendre(self, connexion: Any) -> None:
        with self._verrou:
            if self._connexion is connexion:
                self._connexion = None

    def terminer(self) -> None:
        with self._verrou:
            self.termine = True
            self._connexion = None

    def expirer(self) -> None:
        """Thread du minuteur : marque l'échéance, puis coupe la connexion en
        cours — dès qu'elle a un socket si elle s'établit encore."""
        while True:
            with self._verrou:
                if self.termine:
                    return
                self.depassee = True
                if self._connexion is not None and _couper(self._connexion):
                    return
            time.sleep(_INTERVALLE_SURVEILLANCE_S)


def _build_session(settings: Settings, pool_maxsize: int = POOL_MAXSIZE) -> Session:
    session = Session()
    retry = RetrySansDelaiDeLecture(
        total=settings.GRIST_RETRIES,
        connect=settings.GRIST_RETRIES,
        backoff_factor=0.5,
        status_forcelist=(502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        # Retry-After ignoré : sinon chaque relance dort la durée annoncée par
        # le serveur (plafond urllib3 : 6 h), hors de GRIST_TIMEOUT_READ
        respect_retry_after_header=False,
    )
    # pool_block=True : borne DURE sur la concurrence sortante vers Grist —
    # si Grist ralentit, les threads excédentaires ATTENDENT une connexion du
    # pool au lieu d'empiler des connexions et d'écrouler l'app en cascade
    # (revue : « deadly embrace »). Attente bornée par GRIST_POOL_TIMEOUT.
    adapter = AdaptateurPoolBorne(
        attente_pool_s=settings.GRIST_POOL_TIMEOUT,
        echeance_totale_s=delai_total(settings),
        max_retries=retry,
        pool_maxsize=pool_maxsize,
        pool_block=True,
    )
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class _AttenteBornee:
    """Mixin de pool urllib3 : attente d'une connexion libre plafonnée.

    requests n'expose pas le ``pool_timeout`` d'urllib3 : sans lui, un pool
    plein en mode bloquant attend indéfiniment.

    Échéance totale : la connexion fournie est inscrite auprès de l'appel en
    cours du thread, et désinscrite avant d'être remise au pool."""

    attente_pool_s: float = 10.0

    def _get_conn(self, timeout: float | None = None) -> Any:
        connexion = super()._get_conn(  # type: ignore[misc]
            timeout=self.attente_pool_s if timeout is None else timeout
        )
        echeance = _echeance_courante()
        if echeance is not None:
            echeance.tenir(connexion)
        return connexion

    def _put_conn(self, conn: Any) -> None:
        echeance = _echeance_courante()
        if echeance is not None and conn is not None:
            echeance.rendre(conn)
        super()._put_conn(conn)  # type: ignore[misc]


class _PoolHttpBorne(_AttenteBornee, HTTPConnectionPool):
    pass


class _PoolHttpsBorne(_AttenteBornee, HTTPSConnectionPool):
    pass


class AdaptateurPoolBorne(HTTPAdapter):
    """HTTPAdapter dont l'attente d'une connexion libre est bornée ; un pool
    saturé lève ``requests.ConnectionError`` (reformulée en GristError).

    ``echeance_totale_s`` (> 0) : durée maximale d'un appel complet —
    connexion, relances, en-têtes et corps. Au-delà : ``requests.ReadTimeout``.
    """

    __attrs__ = [*HTTPAdapter.__attrs__, "_attente_pool_s", "_echeance_totale_s"]

    def __init__(
        self, *, attente_pool_s: float, echeance_totale_s: float = 0.0, **kwargs: Any
    ) -> None:
        # Posés AVANT super().__init__, qui appelle init_poolmanager
        self._attente_pool_s = attente_pool_s
        self._echeance_totale_s = echeance_totale_s
        super().__init__(**kwargs)

    def init_poolmanager(
        self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any
    ) -> None:
        super().init_poolmanager(connections, maxsize, block, **pool_kwargs)
        attente = {"attente_pool_s": self._attente_pool_s}
        self.poolmanager.pool_classes_by_scheme = {
            "http": type("PoolHttpBorne", (_PoolHttpBorne,), attente),
            "https": type("PoolHttpsBorne", (_PoolHttpsBorne,), attente),
        }

    def send(self, request: PreparedRequest, *args: Any, **kwargs: Any) -> Response:
        if self._echeance_totale_s <= 0:
            return self._envoyer(request, *args, **kwargs)
        echeance = _Echeance()
        precedente = _echeance_courante()
        _appel_courant.echeance = echeance
        minuteur = threading.Timer(self._echeance_totale_s, echeance.expirer)
        minuteur.daemon = True
        minuteur.start()
        try:
            reponse = self._envoyer(request, *args, **kwargs)
            try:
                _lire_corps(reponse, echeance)
            except BaseException:
                # Jamais une connexion à moitié lue rendue au pool
                reponse.close()
                raise
            return reponse
        except requests.RequestException as exc:
            if echeance.depassee:
                raise requests.ReadTimeout(
                    "Échéance totale de l'appel dépassée", request=request
                ) from exc
            raise
        finally:
            minuteur.cancel()
            echeance.terminer()
            _appel_courant.echeance = precedente

    def _envoyer(self, request: PreparedRequest, *args: Any, **kwargs: Any) -> Response:
        try:
            return super().send(request, *args, **kwargs)
        except EmptyPoolError as exc:
            raise requests.ConnectionError(
                "Pool de connexions saturé", request=request
            ) from exc


def _lire_corps(reponse: Response, echeance: _Echeance) -> None:
    """Lit tout le corps de la réponse sous l'échéance, par blocs (``read1``
    rend ce qui est arrivé, sans attendre un bloc plein), et le remet à
    requests comme s'il l'avait lu (``.content``, ``.json()`` de pygrister).

    Erreurs de lecture converties comme le fait requests ; échéance dépassée
    (connexion coupée par le minuteur, ou entre deux blocs) : ReadTimeout."""
    brut = reponse.raw
    morceaux: list[bytes] = []
    try:
        while True:
            if echeance.depassee:
                raise requests.ReadTimeout("Échéance totale de l'appel dépassée")
            bloc = brut.read1(_TAILLE_BLOC, decode_content=True)
            if not bloc:
                break
            morceaux.append(bloc)
    except ProtocolError as exc:
        raise requests.exceptions.ChunkedEncodingError(exc) from exc
    except DecodeError as exc:
        raise requests.exceptions.ContentDecodingError(exc) from exc
    except ReadTimeoutError as exc:
        raise requests.ConnectionError(exc) from exc
    except SSLError as exc:
        raise requests.exceptions.SSLError(exc) from exc
    except OSError as exc:
        raise requests.ConnectionError(exc) from exc
    if echeance.depassee:
        # Coupure par le minuteur vue comme une fin de corps (sans longueur
        # annoncée) : corps tronqué, jamais rendu
        raise requests.ReadTimeout("Échéance totale de l'appel dépassée")
    reponse._content = b"".join(morceaux)
    reponse._content_consumed = True


def _masquer_adresse_dans_les_journaux(settings: Settings) -> None:
    """Retire l'adresse du serveur Grist, le doc ID et la clé API des messages
    d'urllib3 (avertissements de relance) : erreurs sobres jusque dans les
    journaux d'exploitation, y compris hors de l'application web (scripts).

    Même filtre que celui posé au démarrage par main.py (un seul filtre de
    masquage par logger : celui de la configuration courante)."""
    filtre = FiltreMasquageGrist(
        doc_id=settings.GRIST_DOC_ID,
        serveur_url=settings.GRIST_SERVER_URL,
        cle_api=settings.GRIST_API_KEY,
    )
    for nom in _JOURNAUX_URLLIB3:
        poser_filtre(logging.getLogger(nom), filtre)
