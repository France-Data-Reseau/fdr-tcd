"""Échéance totale d'un appel Grist (relecture tour 2).

Le délai de lecture ne borne que CHAQUE réception : des en-têtes ou un corps
livrés au goutte-à-goutte tenaient sans limite la lecture unique d'une table
(et son verrou d'écriture pour une liaison). Chaque appel est désormais borné
par ``GRIST_TIMEOUT_TOTAL`` (par défaut 2 × délai de lecture).

Serveurs HTTP locaux sur 127.0.0.1 uniquement, données synthétiques.
"""

import gzip
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest
import requests
import urllib3.util.connection

from app.core.config import Settings
from app.repositories.base import BaseGristRepository, GristError
from app.repositories.cache import TableCache
from app.repositories.grist_session import AdaptateurPoolBorne, build_grist_api, delai_total

CORPS = b'{"records": [{"id": 1, "fields": {"nom": "Alpha"}}]}'
ATTENDU = [{"id": 1, "nom": "Alpha"}]


class RepoTest(BaseGristRepository[dict]):
    table_id = "BDD_Test"


def _reglages(url: str, **kwargs: Any) -> Settings:
    valeurs: dict[str, Any] = {
        "GRIST_API_KEY": "cle-factice",
        "GRIST_DOC_ID": "doc-factice",
        "GRIST_SERVER_URL": url,
        "ENVIRONMENT": "test",
        "GRIST_TIMEOUT_CONNECT": 1.0,
        "GRIST_TIMEOUT_READ": 0.5,
        "GRIST_TIMEOUT_TOTAL": 1.0,
        "GRIST_POOL_TIMEOUT": 0.3,
    }
    valeurs.update(kwargs)
    return Settings(**valeurs)


def _entetes(longueur: int | None = None, *extra: bytes, statut: bytes = b"200 OK") -> bytes:
    lignes = [b"HTTP/1.1 " + statut, b"Content-Type: application/json", *extra]
    if longueur is not None:
        lignes.append(b"Content-Length: " + str(longueur).encode())
    return b"\r\n".join(lignes) + b"\r\n\r\n"


def _goutte_a_goutte(donnees: bytes, intervalle: float) -> list[tuple[float, bytes]]:
    return [(intervalle, bytes([octet])) for octet in donnees]


@contextmanager
def _serveur(script: Callable[[], list[tuple[float, bytes]]]) -> Iterator[tuple[str, list]]:
    """Serveur brut : pour chaque requête reçue (connexion persistante
    comprise), envoie les morceaux de ``script()`` (attente, octets). Renvoie
    l'URL et la liste des connexions reçues."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(20)
    connexions: list[socket.socket] = []

    def servir(connexion: socket.socket) -> None:
        try:
            while True:
                recu = b""
                while b"\r\n\r\n" not in recu:
                    morceau = connexion.recv(65536)
                    if not morceau:
                        return
                    recu += morceau
                for attente, octets in script():
                    time.sleep(attente)
                    connexion.sendall(octets)
        except OSError:
            return

    def accepter() -> None:
        while True:
            try:
                connexion, _ = srv.accept()
            except OSError:
                return
            connexions.append(connexion)
            threading.Thread(target=servir, args=(connexion,), daemon=True).start()

    threading.Thread(target=accepter, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{srv.getsockname()[1]}", connexions
    finally:
        srv.close()
        for connexion in connexions:
            connexion.close()


def _lire(url: str, **reglages: Any) -> tuple[list[dict] | GristError, float]:
    repo = RepoTest(build_grist_api(_reglages(url, **reglages)), TableCache())
    debut = time.monotonic()
    try:
        resultat: list[dict] | GristError = repo.list_all()
    except GristError as exc:
        resultat = exc
    return resultat, time.monotonic() - debut


# --- Réglage ---------------------------------------------------------------------


def test_echeance_par_defaut_deux_delais_de_lecture():
    assert Settings.model_fields["GRIST_TIMEOUT_TOTAL"].default == 0.0
    assert delai_total(_reglages("http://x", GRIST_TIMEOUT_TOTAL=0,
                                 GRIST_TIMEOUT_READ=10.0, GRIST_TIMEOUT_CONNECT=5.0)) == 20.0
    # Plancher : connexion + lecture
    assert delai_total(_reglages("http://x", GRIST_TIMEOUT_TOTAL=0,
                                 GRIST_TIMEOUT_READ=1.0, GRIST_TIMEOUT_CONNECT=5.0)) == 6.0
    assert delai_total(_reglages("http://x", GRIST_TIMEOUT_TOTAL=7.5)) == 7.5


def test_session_porte_l_echeance():
    api = build_grist_api(_reglages("http://127.0.0.1:9"))
    session = api.apicaller.session
    assert session is not None
    adaptateur = session.get_adapter("http://127.0.0.1:9/")
    assert isinstance(adaptateur, AdaptateurPoolBorne)
    assert adaptateur._echeance_totale_s == 1.0


# --- Goutte-à-goutte ---------------------------------------------------------------


def test_corps_au_goutte_a_goutte_coupe_a_l_echeance():
    """Avant : 52 octets à 0,2 s d'intervalle (délai de lecture 0,5 s jamais
    atteint) = lecture de plus de 10 s. Désormais : arrêt vers l'échéance
    (1 s), erreur transitoire (copie de secours possible)."""
    with _serveur(lambda: [(0, _entetes(len(CORPS)))] + _goutte_a_goutte(CORPS, 0.2)) as (url, _):
        resultat, duree = _lire(url)
    assert isinstance(resultat, GristError)
    assert resultat.reseau and resultat.transitoire
    assert 0.9 <= duree < 2.0
    assert "doc-factice" not in str(resultat)


def test_entetes_au_goutte_a_goutte_coupes_a_l_echeance():
    """Les en-têtes eux-mêmes livrés octet par octet : la coupure a lieu
    pendant leur réception (avant que requests ne rende la réponse)."""
    entetes = _entetes(len(CORPS))
    with _serveur(lambda: _goutte_a_goutte(entetes, 0.1) + [(0, CORPS)]) as (url, connexions):
        resultat, duree = _lire(url)
        time.sleep(0.2)
        nombre = len(connexions)
    assert isinstance(resultat, GristError) and resultat.transitoire
    assert duree < 2.0
    assert nombre == 1  # aucune relance après l'échéance


def test_corps_sans_longueur_coupe_n_est_jamais_rendu_tronque():
    """Corps délimité par la fermeture de la connexion (sans Content-Length) :
    la coupure par le minuteur ressemble à une fin normale — le corps tronqué
    ne doit pas être rendu à pygrister."""
    with _serveur(lambda: [(0, _entetes(None, b"Connection: close"))]
                  + _goutte_a_goutte(CORPS, 0.2)) as (url, _):
        resultat, duree = _lire(url)
    assert isinstance(resultat, GristError) and resultat.transitoire
    assert duree < 2.0


@pytest.mark.parametrize("relance", ["rapide", "entetes_au_goutte_a_goutte"])
def test_echeance_pendant_la_vidange_d_un_503_aucune_relance(relance):
    """503 relançable dont le corps arrive au goutte-à-goutte : l'échéance
    expire pendant qu'urllib3 vide cette réponse, avant de relancer. Avant :
    le minuteur, sa coupure faite, s'arrêtait, et la relance partait quand
    même, sans plus aucune surveillance (en-têtes lents : plus de 7 s pour
    une échéance de 1 s). Désormais : aucune relance, erreur transitoire."""
    corps_503 = b'{"error": "Service indisponible"}'
    requetes: list[int] = []

    def script() -> list[tuple[float, bytes]]:
        requetes.append(1)
        if len(requetes) == 1:
            return ([(0, _entetes(len(corps_503), statut=b"503 Service Unavailable"))]
                    + _goutte_a_goutte(corps_503, 0.3))
        if relance == "rapide":
            return [(0, _entetes(len(CORPS)) + CORPS)]
        return _goutte_a_goutte(_entetes(len(CORPS)), 0.1) + [(0, CORPS)]

    with _serveur(script) as (url, _):
        resultat, duree = _lire(url)
        time.sleep(0.2)
        nombre = len(requetes)
    assert isinstance(resultat, GristError) and resultat.transitoire, resultat
    assert duree < 1.8
    assert nombre == 1  # la relance ne part plus après l'échéance


def test_echeance_pendant_l_attente_entre_deux_essais_aucune_relance():
    """Deux 503 rapides, puis l'attente avant le 3e essai (1 s : 0,5 × 2)
    franchit l'échéance (0,8 s) : le 3e essai n'est pas envoyé."""
    corps_503 = b'{"error": "Service indisponible"}'
    requetes: list[int] = []

    def script() -> list[tuple[float, bytes]]:
        requetes.append(1)
        return [(0, _entetes(len(corps_503), statut=b"503 Service Unavailable") + corps_503)]

    with _serveur(script) as (url, _):
        resultat, duree = _lire(url, GRIST_TIMEOUT_TOTAL=0.8)
        time.sleep(0.2)
        nombre = len(requetes)
    assert isinstance(resultat, GristError) and resultat.transitoire, resultat
    assert duree < 1.5
    assert nombre == 2


@pytest.mark.parametrize("phase", ["resolution_dns", "connexion_tcp"])
def test_echeance_pendant_l_etablissement_d_une_connexion(phase, monkeypatch):
    """Chaque essai de connexion échoue en 0,6 s (résolveur DNS lent, hôte qui
    ne répond plus) : le 2e essai se termine après l'échéance (1 s). Avant :
    l'erreur urllib3 brute (NameResolutionError, ConnectTimeoutError) sortait
    de requests sans conversion — page 500 « Erreur interne », sans copie de
    secours. Désormais : GristError transitoire, copie de secours servie,
    aucun 3e essai. Aucun appel réseau : résolution ou connexion simulée."""
    essais: list[int] = []

    def resolution_lente(*_args: Any, **_kwargs: Any) -> Any:
        essais.append(1)
        time.sleep(0.6)
        raise socket.gaierror(socket.EAI_NONAME, "nom inconnu (simulé)")

    def connexion_lente(*_args: Any, **_kwargs: Any) -> Any:
        essais.append(1)
        time.sleep(0.6)
        raise TimeoutError("délai de connexion dépassé (simulé)")

    if phase == "resolution_dns":
        monkeypatch.setattr(socket, "getaddrinfo", resolution_lente)
        url = "http://grist.exemple.test"
    else:
        monkeypatch.setattr(urllib3.util.connection, "create_connection", connexion_lente)
        url = "http://127.0.0.1:9"

    # Sans copie : erreur transitoire (jamais l'exception urllib3 brute)
    resultat, duree = _lire(url)
    assert isinstance(resultat, GristError), resultat
    assert resultat.reseau and resultat.transitoire
    assert "doc-factice" not in str(resultat)
    assert duree < 2.0
    assert len(essais) == 2  # aucune relance après l'échéance

    # Copie expirée (TTL) mais de moins de stale_max : servie (mode dégradé)
    horloge = [1000.0]
    cache = TableCache(ttl_seconds=300, clock=lambda: horloge[0], stale_max_seconds=3600)
    cache.set("BDD_Test", [{"id": 1, "nom": "Copie"}])
    horloge[0] += 400
    assert RepoTest(build_grist_api(_reglages(url)), cache).list_all() == [
        {"id": 1, "nom": "Copie"}
    ]


def test_lecture_concurrente_de_la_table_liberee_a_l_echeance():
    """La lecture meneuse ne tient plus la table au-delà de l'échéance : un
    second lecteur reçoit son erreur (puis peut relire) au lieu d'attendre."""
    with _serveur(lambda: [(0, _entetes(len(CORPS)))] + _goutte_a_goutte(CORPS, 0.2)) as (url, _):
        repo = RepoTest(build_grist_api(_reglages(url)), TableCache(attente_lecture_seconds=30))
        durees: list[float] = []

        def meneur() -> None:
            debut = time.monotonic()
            with pytest.raises(GristError):
                repo.list_all()
            durees.append(time.monotonic() - debut)

        fil = threading.Thread(target=meneur)
        fil.start()
        time.sleep(0.2)
        debut = time.monotonic()
        with pytest.raises(GristError):
            repo.list_all()
        attente = time.monotonic() - debut
        fil.join(10)
    assert durees and durees[0] < 2.0
    assert attente < 2.0


# --- Réponses normales : rien ne change -------------------------------------------


def test_reponse_rapide_intacte_et_connexion_reutilisee():
    with _serveur(lambda: [(0, _entetes(len(CORPS)) + CORPS)]) as (url, connexions):
        repo = RepoTest(build_grist_api(_reglages(url)), TableCache())
        assert repo.list_all() == ATTENDU
        repo._cache.invalidate("BDD_Test")
        time.sleep(1.2)  # au-delà de l'échéance : le minuteur annulé ne coupe rien
        assert repo.list_all() == ATTENDU
        assert len(connexions) == 1  # connexion persistante rendue au pool, intacte


def test_corps_lent_mais_dans_l_echeance():
    with _serveur(lambda: [(0, _entetes(len(CORPS)))]
                  + [(0.05, CORPS[i:i + 13]) for i in range(0, len(CORPS), 13)]) as (url, _):
        resultat, _duree = _lire(url)
    assert resultat == ATTENDU


def test_reponse_compressee_decodee():
    compresse = gzip.compress(CORPS)
    with _serveur(lambda: [(0, _entetes(len(compresse), b"Content-Encoding: gzip")),
                           (0.05, compresse[:10]), (0.05, compresse[10:])]) as (url, _):
        resultat, _duree = _lire(url)
    assert resultat == ATTENDU


def test_reponse_par_morceaux_chunked():
    morceaux = b"".join(
        f"{len(CORPS[i:i + 20]):x}\r\n".encode() + CORPS[i:i + 20] + b"\r\n"
        for i in range(0, len(CORPS), 20)
    ) + b"0\r\n\r\n"
    with _serveur(lambda: [(0, _entetes(None, b"Transfer-Encoding: chunked")),
                           (0.05, morceaux[:15]), (0.05, morceaux[15:])]) as (url, _):
        resultat, _duree = _lire(url)
    assert resultat == ATTENDU


def test_reponse_par_morceaux_au_goutte_a_goutte_coupee():
    morceaux = b"".join(
        f"{len(CORPS[i:i + 4]):x}\r\n".encode() + CORPS[i:i + 4] + b"\r\n"
        for i in range(0, len(CORPS), 4)
    ) + b"0\r\n\r\n"
    with _serveur(lambda: [(0, _entetes(None, b"Transfer-Encoding: chunked"))]
                  + [(0.2, morceaux[i:i + 6]) for i in range(0, len(morceaux), 6)]) as (url, _):
        resultat, duree = _lire(url)
    assert isinstance(resultat, GristError) and resultat.transitoire
    assert duree < 2.0


@pytest.mark.parametrize("phase", ["corps", "entetes"])
def test_pool_intact_apres_une_echeance(phase):
    """Pool d'une seule connexion : après un appel coupé à l'échéance, la
    place est rendue au pool (sinon, après 8 coupures, plus aucun appel
    possible) et l'appel suivant aboutit."""
    appels = []

    def script() -> list[tuple[float, bytes]]:
        appels.append(1)
        if len(appels) == 1:
            if phase == "corps":
                return [(0, _entetes(len(CORPS)))] + _goutte_a_goutte(CORPS, 0.2)
            return _goutte_a_goutte(_entetes(len(CORPS)), 0.1) + [(0, CORPS)]
        return [(0, _entetes(len(CORPS)) + CORPS)]

    with _serveur(script) as (url, _):
        api = build_grist_api(_reglages(url), pool_maxsize=1)
        repo = RepoTest(api, TableCache())
        with pytest.raises(GristError):
            repo.list_all()
        assert repo.list_all() == ATTENDU


def test_adaptateur_seul_leve_read_timeout():
    """Au niveau requests : ReadTimeout (reformulé en GristError transitoire
    par base.py), jamais un corps partiel."""
    with _serveur(lambda: [(0, _entetes(len(CORPS)))] + _goutte_a_goutte(CORPS, 0.2)) as (url, _):
        session = requests.Session()
        session.mount("http://", AdaptateurPoolBorne(attente_pool_s=0.3, echeance_totale_s=0.8))
        debut = time.monotonic()
        with pytest.raises(requests.ReadTimeout):
            session.get(url, timeout=(1.0, 0.5))
        assert time.monotonic() - debut < 1.8


def test_sans_echeance_comportement_d_origine():
    """``echeance_totale_s=0`` : adaptateur inchangé (aucun minuteur)."""
    with _serveur(lambda: [(0, _entetes(len(CORPS)) + CORPS)]) as (url, _):
        session = requests.Session()
        session.mount("http://", AdaptateurPoolBorne(attente_pool_s=0.3))
        assert session.get(url, timeout=(1.0, 0.5)).content == CORPS
