"""Socle HTTP (lot « plateforme », audit de novembre 2026) — tests unitaires.

Middleware de taille de corps (flux réel en morceaux), filtres de
journalisation (urllib3, /health), configuration, vérification du schéma en
tâche de fond, version des fichiers statiques, image Docker et compose.
"""

import asyncio
import logging
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app import dependencies
from app.core.config import Settings
from app.core.journaux import (
    FiltreAccesHealth,
    FiltreAccesSansRequete,
    FiltreMasquageGrist,
    configurer_journaux,
)
from app.core.middlewares import CorpsTropVolumineux, LimiteTailleCorpsMiddleware
from app.core.statiques import VersionStatique, empreinte_contenu, requete_versionnee
from tests.conftest import FakeGristApi

RACINE = Path(__file__).resolve().parent.parent.parent
BASE = {
    "GRIST_API_KEY": "cle-factice",
    "GRIST_DOC_ID": "doc-factice",
    "GRIST_SERVER_URL": "https://grist.exemple.test",
}


# --- 1. Limite de taille : le corps n'est jamais lu en entier ---


async def _envoyer_en_morceaux(app, nb_morceaux: int, taille: int, entetes=()):
    """Pilote une requête ASGI en morceaux ; renvoie (statut, morceaux lus)."""
    lus = 0
    messages: list[dict] = []

    async def receive():
        nonlocal lus
        lus += 1
        return {"type": "http.request", "body": b"a" * taille,
                "more_body": lus < nb_morceaux}

    async def send(message):
        messages.append(message)

    scope = {"type": "http", "method": "POST", "path": "/formulaire",
             "headers": list(entetes), "query_string": b"", "root_path": ""}
    await app(scope, receive, send)
    statut = next(m["status"] for m in messages if m["type"] == "http.response.start")
    return statut, lus


def _app_qui_lit_le_corps():
    async def formulaire(request: Request):
        try:
            corps = await request.body()
        except CorpsTropVolumineux:
            return PlainTextResponse("trop gros", status_code=413)
        return PlainTextResponse(str(len(corps)))

    return Starlette(routes=[Route("/formulaire", formulaire, methods=["POST"])])


async def test_flux_coupe_des_le_depassement():
    app = LimiteTailleCorpsMiddleware(_app_qui_lit_le_corps(), max_octets=256 * 1024)
    # 1 000 morceaux de 64 Kio annoncés (~64 Mio) : 5 seulement sont lus
    statut, lus = await _envoyer_en_morceaux(app, 1000, 64 * 1024)
    assert statut == 413
    assert lus == 5


async def test_flux_sous_la_limite_intact():
    app = LimiteTailleCorpsMiddleware(_app_qui_lit_le_corps(), max_octets=256 * 1024)
    statut, lus = await _envoyer_en_morceaux(app, 4, 64 * 1024)
    assert (statut, lus) == (200, 4)


async def test_content_length_trop_grand_refuse_sans_rien_lire():
    app = LimiteTailleCorpsMiddleware(_app_qui_lit_le_corps(), max_octets=1024)
    statut, lus = await _envoyer_en_morceaux(
        app, 1, 10, entetes=[(b"content-length", b"999999999")]
    )
    assert (statut, lus) == (413, 0)


# --- 5. Configuration : SECRET_KEY en production ---


def test_production_secret_key_trop_courte_refusee_sans_afficher_la_cle():
    with pytest.raises(ValidationError) as erreur:
        Settings(_env_file=None, **BASE, ENVIRONMENT="production",  # pyright: ignore[reportCallIssue]
                 SECRET_KEY="cle-courte-secrete")
    message = str(erreur.value)
    assert "SECRET_KEY trop courte" in message
    assert "32 caractères" in message
    # Ni la clé de session, ni la clé API, ni aucune valeur saisie
    assert "cle-courte-secrete" not in message
    assert "cle-factice" not in message
    assert "input_value" not in message


def test_production_secret_key_de_32_caracteres_acceptee():
    settings = Settings(_env_file=None, **BASE, ENVIRONMENT="production",  # pyright: ignore[reportCallIssue]
                        SECRET_KEY="k" * 32, OIDC_ISSUER="https://idp.exemple.test/realms/fdr",
                        OIDC_CLIENT_ID="tcd", APP_PUBLIC_URL="https://tcd.exemple.test")
    assert settings.is_production


def test_limite_de_corps_par_defaut_256_kio():
    settings = Settings(_env_file=None, **BASE)  # pyright: ignore[reportCallIssue]
    assert settings.MAX_REQUEST_BYTES == 256 * 1024


# --- 11. Suite hermétique au .env local ---


def test_suite_hermetique_au_dotenv_local():
    assert Settings.model_config.get("env_file") is None
    settings = dependencies.get_settings()
    assert settings.OIDC_ISSUER == ""
    assert settings.ENVIRONMENT == "test"
    assert settings.GRIST_DOC_ID == "doc-factice"


# --- 5. Vérification du schéma en tâche de fond ---


class _GristSansTables(FakeGristApi):
    """Schéma vide : toutes les tables attendues sont absentes."""


class _GristMuet(FakeGristApi):
    def __init__(self):
        super().__init__()
        self.liberer = threading.Event()

    def list_tables(self):
        self.liberer.wait(5)
        return super().list_tables()


async def test_schema_divergent_reste_critical(monkeypatch, caplog):
    from app.main import verifier_schema_en_fond

    monkeypatch.setattr(dependencies, "get_grist_api", lambda: _GristSansTables())
    with caplog.at_level(logging.INFO, logger="app.main"):
        await verifier_schema_en_fond(delai=5)
    critiques = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert any("Table absente" in r.getMessage() for r in critiques)
    assert any("DIVERGENT" in r.getMessage() for r in critiques)


async def test_schema_delai_global_depasse(monkeypatch, caplog):
    from app.main import verifier_schema_en_fond

    muet = _GristMuet()
    monkeypatch.setattr(dependencies, "get_grist_api", lambda: muet)
    try:
        with caplog.at_level(logging.WARNING, logger="app.main"):
            await asyncio.wait_for(verifier_schema_en_fond(delai=0.2), timeout=3)
    finally:
        muet.liberer.set()
    assert any("abandonnée" in r.getMessage() for r in caplog.records)


class _GristEnErreur(FakeGristApi):
    """list_tables ou list_cols répond par une erreur HTTP."""

    def __init__(self, methode: str, statut: int):
        super().__init__({"BDD_Projets": [{"id": 1, "nom": "x"}]})
        self.methode = methode
        self.statut = statut

    def list_tables(self) -> Any:
        if self.methode == "list_tables":
            return self.statut, "<html>Erreur du proxy</html>"
        from scripts.check_grist_schema import SCHEMA_ATTENDU

        return 200, [{"id": t} for t in SCHEMA_ATTENDU]

    def list_cols(self, table_id, hidden=False) -> Any:
        return self.statut, {"error": "indisponible"}


@pytest.mark.parametrize(
    ("methode", "statut", "niveau"),
    [
        ("list_tables", 500, logging.WARNING),
        ("list_tables", 429, logging.WARNING),
        ("list_tables", 520, logging.WARNING),
        ("list_cols", 500, logging.WARNING),
        ("list_tables", 401, logging.ERROR),
        ("list_tables", 403, logging.ERROR),
        ("list_tables", 404, logging.ERROR),
    ],
)
async def test_erreur_http_n_est_pas_une_divergence(monkeypatch, caplog, methode, statut, niveau):
    """Régression corrigée : une erreur HTTP passagère pendant le contrôle
    périodique déclenchait l'alerte CRITICAL « Schéma Grist DIVERGENT »."""
    from app.main import verifier_schema_en_fond

    grist = _GristEnErreur(methode, statut)
    monkeypatch.setattr(dependencies, "get_grist_api", lambda: grist)
    with caplog.at_level(logging.INFO, logger="app.main"):
        await verifier_schema_en_fond(delai=5)
    enregistrements = [r for r in caplog.records if r.name == "app.main"]
    assert not [r for r in enregistrements if r.levelno == logging.CRITICAL]
    assert [r.levelno for r in enregistrements] == [niveau]  # une seule ligne
    message = enregistrements[0].getMessage()
    assert f"HTTP {statut}" in message and "DIVERGENT" not in message
    assert "Erreur du proxy" not in message


def test_cli_code_distinct_si_verification_impossible(monkeypatch):
    from scripts import check_grist_schema as module

    monkeypatch.setattr(dependencies, "get_grist_api", lambda: _GristEnErreur("list_tables", 500))
    assert module.main() == 2
    monkeypatch.setattr(dependencies, "get_grist_api", lambda: _GristSansTables())
    assert module.main() == 1


async def test_schema_reverifie_periodiquement(monkeypatch):
    import app.main as principal

    appels = []

    async def verification_factice(delai=0):
        appels.append(1)

    monkeypatch.setattr(principal, "verifier_schema_en_fond", verification_factice)
    tache = asyncio.create_task(principal.surveiller_schema(intervalle=0.01))
    await asyncio.sleep(0.2)
    tache.cancel()
    with pytest.raises(asyncio.CancelledError):
        await tache
    assert len(appels) >= 3


def test_singletons_instancies_au_demarrage(monkeypatch, fake_grist):
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr(dependencies, "get_grist_api", lambda: fake_grist)
    with TestClient(app):
        assert dependencies.get_table_cache.construite()
        assert dependencies.get_restitution_service.construite()
        assert dependencies.get_projet_service.construite()


def test_delai_de_lecture_grist_par_defaut_10_s():
    settings = Settings(_env_file=None, **BASE)  # pyright: ignore[reportCallIssue]
    assert settings.GRIST_TIMEOUT_READ == 10.0


# --- 6. Masquage du DOC_ID et de l'URL Grist dans les journaux ---


def _filtre() -> FiltreMasquageGrist:
    return FiltreMasquageGrist(
        doc_id="doc-factice", serveur_url="https://grist.exemple.test",
        cle_api="cle-factice-pour-tests",
    )


def test_masquage_message_de_relance_urllib3():
    enregistrement = logging.LogRecord(
        "urllib3.connectionpool", logging.WARNING, __file__, 1,
        "Retrying (%r) after connection broken by '%r': %s",
        ("Retry(total=1)",
         "ReadTimeoutError(\"HTTPSConnectionPool(host='grist.exemple.test', port=443)\")",
         "/api/docs/doc-factice/tables/BDD_Projets/records"),
        None,
    )
    assert _filtre().filter(enregistrement) is True
    message = enregistrement.getMessage()
    assert "doc-factice" not in message
    assert "grist.exemple.test" not in message
    assert "/api/docs/<doc>/tables/BDD_Projets/records" in message
    assert "Retrying" in message


def test_masquage_d_une_trace_d_exception():
    try:
        raise RuntimeError("echec https://grist.exemple.test/api/docs/AUTRE-DOC/x "
                           "cle=cle-factice-pour-tests")
    except RuntimeError:
        import sys

        enregistrement = logging.LogRecord(
            "uvicorn.error", logging.ERROR, __file__, 1,
            "Exception in ASGI application\n", None, sys.exc_info(),
        )
    _filtre().filter(enregistrement)
    sortie = logging.Formatter("%(message)s").format(enregistrement)
    assert "Traceback" in sortie
    for interdit in ("grist.exemple.test", "AUTRE-DOC", "cle-factice-pour-tests"):
        assert interdit not in sortie


def test_relance_urllib3_reelle_masquee(caplog):
    """Vraie relance urllib3 (serveur local qui coupe la connexion)."""
    from app.repositories.grist_session import build_grist_api

    serveur = socket.socket()
    serveur.bind(("127.0.0.1", 0))
    serveur.listen(8)
    port = serveur.getsockname()[1]
    arret = threading.Event()

    def couper():
        serveur.settimeout(0.2)
        while not arret.is_set():
            try:
                connexion, _ = serveur.accept()
                connexion.close()
            except OSError:
                continue

    threading.Thread(target=couper, daemon=True).start()
    url = f"http://127.0.0.1:{port}"
    configurer_journaux(FiltreMasquageGrist(doc_id="doc-factice", serveur_url=url))
    settings = Settings(_env_file=None, GRIST_API_KEY="cle-factice",  # pyright: ignore[reportCallIssue]
                        GRIST_DOC_ID="doc-factice", GRIST_SERVER_URL=url,
                        GRIST_TIMEOUT_CONNECT=1, GRIST_TIMEOUT_READ=1, GRIST_RETRIES=1)
    try:
        with caplog.at_level(logging.WARNING, logger="urllib3"):
            with pytest.raises(Exception):  # noqa: B017 — connexion coupée
                build_grist_api(settings).list_records("BDD_Projets")
    finally:
        arret.set()
        serveur.close()
    relances = [r.getMessage() for r in caplog.records
                if r.name == "urllib3.connectionpool"]
    assert relances, "aucune relance urllib3 journalisée"
    for message in relances:
        assert "doc-factice" not in message
        assert f"127.0.0.1:{port}" not in message


def test_journal_de_production_sans_les_requetes_httpx():
    """Processus neuf, comme sous uvicorn (sa configuration des journaux, puis
    l'import de l'application) : la racine est en INFO, mais httpx (IdP,
    géocodage) n'y écrit plus chaque requête avec son URL (« HTTP Request:
    GET https://… »). Témoin : une ligne INFO de l'application est écrite."""
    code = (
        "import logging, httpx, uvicorn\n"
        "from app.core.config import Settings\n"
        "Settings.model_config['env_file'] = None\n"
        "uvicorn.Config('app.main:app')\n"
        "import app.main\n"
        "logging.getLogger('app.temoin').info('ligne-temoin')\n"
        "transport = httpx.MockTransport(lambda requete: httpx.Response(200))\n"
        "with httpx.Client(transport=transport) as client:\n"
        "    client.get('https://idp.exemple.test/realms/fdr/.well-known/openid-configuration')\n"
        "print('niveau-httpx', logging.getLogger('httpx').getEffectiveLevel(), flush=True)\n"
    )
    resultat = subprocess.run(
        [sys.executable, "-c", code], cwd=RACINE, capture_output=True, timeout=120,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"}, encoding="utf-8", errors="replace",
    )
    assert resultat.returncode == 0, resultat.stderr
    sortie = resultat.stdout
    assert "ligne-temoin" in sortie  # racine en INFO : le journal n'est pas muet
    assert f"niveau-httpx {logging.WARNING}" in sortie
    assert "HTTP Request" not in sortie and "idp.exemple.test" not in sortie
    assert "idp.exemple.test" not in resultat.stderr


# --- 4. /health filtré du journal d'accès uvicorn ---


def _acces(chemin: str, statut: int) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5000", "GET", chemin, "1.1", statut), None,
    )


def test_filtre_acces_health():
    filtre = FiltreAccesHealth()
    assert filtre.filter(_acces("/health", 200)) is False
    assert filtre.filter(_acces("/health?x=1", 200)) is False
    assert filtre.filter(_acces("/health", 503)) is True  # échec : gardé
    assert filtre.filter(_acces("/login", 200)) is True
    assert filtre.filter(_acces("/healthz", 200)) is True


def test_filtre_acces_masque_la_query_string():
    filtre = FiltreAccesSansRequete()
    retour = _acces("/auth/callback?code=c0de&session_state=s&state=st4te", 303)
    assert filtre.filter(retour) is True  # assaini, jamais supprimé
    assert retour.getMessage() == (
        '127.0.0.1:5000 - "GET /auth/callback?<masqué> HTTP/1.1" 303'
    )
    sans_query = _acces("/cartographie", 200)
    assert filtre.filter(sans_query) is True
    assert sans_query.getMessage() == '127.0.0.1:5000 - "GET /cartographie HTTP/1.1" 200'
    autre = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "%s", ("x?y",), None)
    assert filtre.filter(autre) is True and autre.getMessage() == "x?y"  # format inconnu


def test_journal_acces_reel_sans_code_ni_state(caplog):
    """Serveur uvicorn réel, journal d'accès actif : le retour de l'IdP
    (code d'autorisation, state, session_state) n'apparaît jamais en clair."""
    import httpx
    import uvicorn

    from app.main import app

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    serveur = uvicorn.Server(uvicorn.Config(
        app, log_config=None, access_log=True, lifespan="off", log_level="info",
    ))
    fil = threading.Thread(target=serveur.run, kwargs={"sockets": [sock]}, daemon=True)
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        fil.start()
        try:
            for _ in range(200):
                if serveur.started:
                    break
                threading.Event().wait(0.02)
            httpx.get(f"http://127.0.0.1:{port}/auth/callback?code=c0de-secret"
                      "&session_state=s3ss10n&state=st4te-secret", timeout=5)
        finally:
            serveur.should_exit = True
            fil.join(10)
            sock.close()
    lignes = [r.getMessage() for r in caplog.records if r.name == "uvicorn.access"]
    assert any("/auth/callback?<masqué>" in ligne for ligne in lignes), lignes
    for ligne in lignes:
        for secret in ("code=", "state=", "c0de-secret", "s3ss10n", "st4te-secret"):
            assert secret not in ligne


def test_filtres_poses_sur_les_loggers():
    import app.main  # noqa: F401 — pose les filtres à l'import

    def types(nom):
        return {type(f) for f in logging.getLogger(nom).filters}

    assert {FiltreAccesHealth, FiltreAccesSansRequete} <= types("uvicorn.access")
    for nom in ("urllib3.connectionpool", "uvicorn.error"):
        assert FiltreMasquageGrist in types(nom)
    # Idempotent : un seul filtre de chaque type même après plusieurs appels
    configurer_journaux(_filtre())
    configurer_journaux(_filtre())
    assert len(logging.getLogger("uvicorn.access").filters) == 2
    assert len(logging.getLogger("urllib3.connectionpool").filters) == 1


def test_health_est_asynchrone():
    import inspect

    from app.api.menu import health

    assert inspect.iscoroutinefunction(health)


# --- 8. Version des fichiers statiques ---


def test_version_statique_suit_le_contenu(tmp_path):
    (tmp_path / "js").mkdir()
    (tmp_path / "js" / "a.js").write_text("console.log(1);", encoding="utf-8")
    version = VersionStatique(tmp_path)
    v1 = version()
    assert re.fullmatch(r"[0-9a-f]{12}", v1)
    assert v1 == empreinte_contenu(tmp_path)
    (tmp_path / "js" / "a.js").write_text("console.log(22);", encoding="utf-8")
    assert version() != v1


def test_version_statique_prefixee_par_le_git_sha(tmp_path):
    (tmp_path / "style.css").write_text("body{}", encoding="utf-8")
    version = VersionStatique(tmp_path)
    assert version("dev") == empreinte_contenu(tmp_path)
    assert version("90aef8c") == f"90aef8c-{empreinte_contenu(tmp_path)}"
    # Valeur hostile : jamais de caractère hors [A-Za-z0-9-_.] dans l'URL
    assert re.fullmatch(r"[\w.-]+", version('"><script>'))


def test_version_figee_en_production(tmp_path):
    fichier = tmp_path / "style.css"
    fichier.write_text("body{}", encoding="utf-8")
    version = VersionStatique(tmp_path)
    v1 = version(fige=True)
    fichier.write_text("body{color:red}", encoding="utf-8")
    assert version(fige=True) == v1


def test_requete_versionnee():
    assert requete_versionnee({"query_string": b"v=abc"})
    assert not requete_versionnee({"query_string": b""})
    assert not requete_versionnee({"query_string": b"v="})
    assert not requete_versionnee({"query_string": b"x=1"})


# --- 9 et 10. Image Docker et compose de production ---


def _lignes_actives(nom: str) -> str:
    texte = (RACINE / nom).read_text(encoding="utf-8")
    return "\n".join(ligne for ligne in texte.splitlines()
                     if not ligne.lstrip().startswith("#"))


def test_dockerfile_durci():
    dockerfile = _lignes_actives("Dockerfile")
    assert "chown -R" not in dockerfile
    assert "chown fdr2:fdr2 /app/data" in dockerfile
    assert "ARG GIT_SHA" in dockerfile and "GIT_SHA=${GIT_SHA}" in dockerfile
    assert "PYTHONDONTWRITEBYTECODE=1" in dockerfile
    assert re.search(r'uv==\$\{UV_VERSION\}', dockerfile)
    assert re.search(r"ARG UV_VERSION=\d+\.\d+\.\d+", dockerfile)
    assert 'FORWARDED_ALLOW_IPS="*"' in dockerfile
    cmd = next(ligne for ligne in dockerfile.splitlines() if ligne.startswith("CMD"))
    assert "--forwarded-allow-ips" not in cmd
    assert "--proxy-headers" in cmd
    assert "--workers" not in cmd  # invariant mono-worker


def test_compose_production_durci():
    prod = _lignes_actives("docker-compose.prod.yml")
    assert "ENVIRONMENT=production" in prod
    assert re.search(r"pids_limit: \d+", prod)
    assert "read_only: true" in prod
    assert "init: true" in prod
    # Hérités de docker-compose.yml (fusionné avec le fichier de production)
    base = _lignes_actives("docker-compose.yml")
    assert "- ALL" in base and "cap_drop" in base
    assert "no-new-privileges:true" in base
    assert "/tmp:" in base and "tmpfs" in base
    # IP de nginx-proxy exigée : jamais « * » par défaut en production
    assert "${FORWARDED_ALLOW_IPS:?" in prod and "FORWARDED_ALLOW_IPS:-" not in prod
    assert "FORWARDED_ALLOW_IPS" in (RACINE / "docker-compose.prod.yml").read_text(
        encoding="utf-8"
    )
    # Nom d'hôte exigé lui aussi (.env.example : « refus de démarrer sinon ») :
    # vide, nginx-proxy ne router rien et aucun certificat ne serait demandé
    assert "${VIRTUAL_HOST:?" in prod
    assert re.search(r"^\s+- VIRTUAL_HOST\s*$", prod, re.MULTILINE) is None


def test_env_example_lignes_commentees_egales_aux_defauts_du_code():
    """.env.example, partie 1 : « Les lignes commentées montrent la valeur par
    défaut du code ». Vérifié pour chacune (sauf l'exemple Keycloak local, qui
    montre des valeurs de développement, pas des défauts)."""
    from pydantic import TypeAdapter

    texte = (RACINE / ".env.example").read_text(encoding="utf-8")
    partie_1 = texte.split("PARTIE 2")[0].split("# --- Exemple local Keycloak")[0]
    lignes = re.findall(r"^# ([A-Z][A-Z0-9_]+)=(.*)$", partie_1, re.MULTILINE)
    assert len(lignes) >= 10
    for nom, valeur in lignes:
        champ = Settings.model_fields[nom]
        attendu = champ.default
        lu = TypeAdapter(champ.annotation).validate_python(valeur.strip())
        assert lu == attendu, f"{nom} : .env.example {valeur!r}, code {attendu!r}"


def test_compose_monte_un_volume_sur_app_data():
    """Système de fichiers en lecture seule : sans volume sur /app/data, le
    registre des sessions révoquées (SESSIONS_REVOQUEES_FILE) reste en mémoire
    et une copie du cookie d'une session déconnectée redevient valide après
    chaque redémarrage (relecture tour 2). Le volume est déclaré une seule fois
    (les listes des fichiers compose fusionnés se concatènent)."""
    base = _lignes_actives("docker-compose.yml")
    assert re.search(r"^\s+- fdr_data:/app/data\s*$", base, re.MULTILINE)
    assert re.search(r"^volumes:\s*\n\s+fdr_data:", base, re.MULTILINE)
    for surcharge in ("docker-compose.prod.yml", "docker-compose.dev.yml"):
        assert "/app/data" not in _lignes_actives(surcharge)
    assert Settings.model_fields["SESSIONS_REVOQUEES_FILE"].default.startswith("data/")
    assert "WORKDIR /app" in _lignes_actives("Dockerfile")
