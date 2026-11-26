"""Socle HTTP (lot « plateforme », audit de novembre 2026) — tests de route.

Limite de taille des corps, gestionnaires d'erreurs sobres, CSP et
Cache-Control, /health, démarrage, journal d'audit, fichiers statiques
versionnés. Données synthétiques uniquement (fixtures de conftest.py).
"""

import logging
import re
import threading
import time
from pathlib import Path

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app import dependencies
from app.main import app
from tests.conftest import FakeGristApi, connecter, extraire_csrf

RACINE = Path(__file__).resolve().parent.parent.parent
LIMITE = 256 * 1024


# --- 1. Limite de taille des corps de requête ---


def test_corps_annonce_trop_gros_refuse_en_413_html(client):
    reponse = client.post(
        "/login", content=b"a" * (LIMITE + 1),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert reponse.status_code == 413
    assert "text/html" in reponse.headers["content-type"]
    assert "Requête trop volumineuse" in reponse.text
    # Émise avant les middlewares : en-têtes de sécurité tout de même posés
    assert "default-src 'self'" in reponse.headers["content-security-policy"]
    assert reponse.headers["cache-control"] == "no-store"


def test_corps_annonce_trop_gros_sous_api_en_json(client):
    reponse = client.post("/api/cartographie/donnees", content=b"a" * (LIMITE + 1))
    assert reponse.status_code == 413
    assert reponse.json() == {
        "error": "Requête trop volumineuse.", "detail": "Requête trop volumineuse.",
    }


def test_corps_sans_content_length_compte_sur_le_flux(client):
    """Corps « chunked » (aucun Content-Length) : coupé dès le dépassement."""

    def morceaux():
        for _ in range(8):
            yield b"a" * (64 * 1024)

    # Route protégée : le formulaire est lu AVANT le contrôle d'accès, donc la
    # limite doit agir même pour un anonyme (pas de redirection vers /login)
    reponse = client.post(
        "/projet/nouveau", content=morceaux(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert "content-length" not in {k.lower() for k in reponse.request.headers}
    assert reponse.status_code == 413
    assert "Requête trop volumineuse" in reponse.text


def test_corps_sous_la_limite_traite_normalement(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10")
    reponse = client.post(
        "/projet/10",
        data={"nom": "Projet Lampadaires", "description": "x" * 10_000,
              "collectivite_id": "5", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert reponse.status_code == 303


# --- 2. Gestionnaires d'erreurs ---


@pytest.fixture
def routes_de_test():
    """Routes éphémères (retirées après le test) pour provoquer les erreurs."""
    routeur = APIRouter()

    @routeur.get("/__test/erreur")
    def erreur_html():
        raise RuntimeError(
            "boom https://grist.exemple.test/api/docs/doc-factice/tables"
        )

    @routeur.get("/api/__test/erreur")
    def erreur_api():
        raise RuntimeError("boom doc-factice")

    @routeur.get("/api/__test/entier/{valeur}")
    def entier_api(valeur: int):
        return {"valeur": valeur}

    avant = list(app.router.routes)
    app.include_router(routeur)
    try:
        yield
    finally:
        app.router.routes[:] = avant


def test_422_page_sobre_sans_champ_ni_valeur(client):
    connecter(client, "admin@exemple.fr")
    reponse = client.get("/projet/zzqx")
    assert reponse.status_code == 422
    assert "text/html" in reponse.headers["content-type"]
    assert "Requête invalide" in reponse.text
    for interdit in ("record_id", "zzqx", "int_parsing", "loc", "input"):
        assert interdit not in reponse.text


def test_422_api_json_sobre(client, routes_de_test):
    reponse = client.get("/api/__test/entier/zzqx")
    assert reponse.status_code == 422
    assert reponse.json() == {"error": "Requête invalide.", "detail": "Requête invalide."}


def test_500_page_sobre_sans_detail_technique(fake_grist, monkeypatch, routes_de_test,
                                             caplog):
    monkeypatch.setattr(dependencies, "get_grist_api", lambda: fake_grist)
    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="app.main"):
        reponse = client.get("/__test/erreur")
    assert reponse.status_code == 500
    assert "text/html" in reponse.headers["content-type"]
    assert "Erreur interne" in reponse.text
    for interdit in ("boom", "doc-factice", "grist.exemple.test", "Traceback",
                     "RuntimeError"):
        assert interdit not in reponse.text
    assert "default-src 'self'" in reponse.headers["content-security-policy"]
    assert reponse.headers["cache-control"] == "no-store"
    # Une ligne de contexte côté serveur, sans le message de l'exception
    lignes = [r.getMessage() for r in caplog.records if r.name == "app.main"]
    assert any("Erreur interne (500)" in ligne for ligne in lignes)
    assert not any("doc-factice" in ligne for ligne in lignes)


def test_500_api_json_sobre(routes_de_test):
    client = TestClient(app, raise_server_exceptions=False)
    reponse = client.get("/api/__test/erreur")
    assert reponse.status_code == 500
    assert reponse.json() == {"error": "Erreur interne", "detail": "Erreur interne"}


def test_429_api_json_avec_retry_after(client):
    connecter(client, "visiteur@exemple.fr")
    statuts = [client.get("/api/cartographie/donnees").status_code for _ in range(31)]
    assert statuts[:30] == [200] * 30
    reponse = client.get("/api/cartographie/donnees")
    assert reponse.status_code == 429
    assert reponse.headers["content-type"].startswith("application/json")
    assert "error" in reponse.json()
    assert 1 <= int(reponse.headers["retry-after"]) <= 61


def test_429_html_porte_aussi_retry_after(client):
    # 5/minute sur /demande-modification : la 6e tentative est refusée
    reponses = [client.post("/demande-modification", data={"csrf_token": "faux"},
                            follow_redirects=False) for _ in range(6)]
    assert [r.status_code for r in reponses[:5]] == [403] * 5
    assert reponses[-1].status_code == 429
    assert "text/html" in reponses[-1].headers["content-type"]
    assert int(reponses[-1].headers["retry-after"]) >= 1


# --- 3. CSP et Cache-Control ---


def test_csp_complete_sans_google_fonts(client):
    csp = client.get("/login").headers["content-security-policy"]
    for directive in ("base-uri 'self'", "form-action 'self'", "object-src 'none'",
                      "font-src 'self';", "frame-ancestors 'self'", "script-src 'self';"):
        assert directive in csp
    assert "googleapis" not in csp
    assert "gstatic" not in csp


def test_no_store_avec_session_utilisateur(client):
    assert "no-store" not in client.get("/login").headers.get("cache-control", "")
    connecter(client, "admin@exemple.fr")
    assert client.get("/").headers["cache-control"] == "no-store"
    assert client.get("/admin").headers["cache-control"] == "no-store"
    # Les fichiers statiques restent cachables, même connecté
    statique = client.get("/static/style.css?v=abc")
    assert "no-store" not in statique.headers["cache-control"]


def test_no_store_sur_api_meme_anonyme(client):
    reponse = client.get("/api/cartographie/donnees")
    assert reponse.status_code == 401
    assert reponse.headers["cache-control"] == "no-store"


def test_carte_connectee_sans_no_store(client):
    """Régression corrigée : un no-store sur la page /cartographie OU sur ses
    données empêche le navigateur de la restaurer au retour arrière (filtres
    et onglet perdus) — Firefox exclut toujours une page no-store de son cache
    aller-retour. Page et API en « private, no-cache » (aucun cache partagé,
    revalidation à chaque usage) ; toutes les autres pages connectées restent
    en no-store."""
    connecter(client, "visiteur@exemple.fr")
    reponse = client.get("/api/cartographie/donnees")
    assert reponse.status_code == 200
    assert reponse.headers["cache-control"] == "private, no-cache"
    page = client.get("/cartographie")
    assert page.status_code == 200
    assert page.headers["cache-control"] == "private, no-cache"
    assert client.get("/").headers["cache-control"] == "no-store"


def test_deconnexion_vide_le_cache_du_navigateur(client):
    """La carte, cachable, ne doit pas être réaffichée par un retour arrière
    après la déconnexion (poste partagé) : POST /logout porte
    ``Clear-Site-Data: "cache"``."""
    connecter(client, "visiteur@exemple.fr")
    assert client.get("/cartographie").status_code == 200
    page = client.get("/")
    reponse = client.post(
        "/logout", data={"csrf_token": extraire_csrf(page.text)}, follow_redirects=False
    )
    assert reponse.status_code == 303
    assert reponse.headers["location"] == "/login"
    assert reponse.headers["clear-site-data"] == '"cache"'
    # Session bien fermée : la carte n'est plus servie
    assert client.get("/cartographie", follow_redirects=False).status_code in (302, 303)


# --- 4. /health ---


def test_health_accepte_head_et_garde_la_version():
    client = TestClient(app)
    assert client.head("/health").status_code == 200
    corps = client.get("/health").json()
    assert corps == {"statut": "ok", "version": "dev"}


# --- 5. Démarrage ---


def test_demarrage_journalise_environnement_et_mode(client, caplog):
    with caplog.at_level(logging.INFO, logger="app.main"):
        with TestClient(app) as c:
            c.get("/health")
    assert any("ENVIRONMENT=test" in r.getMessage() and "SSO=non configuré" in r.getMessage()
               for r in caplog.records)


class _GristQuiPend(FakeGristApi):
    def __init__(self):
        super().__init__()
        self.liberer = threading.Event()

    def list_tables(self):
        self.liberer.wait(10)
        return super().list_tables()


def test_verification_schema_ne_retarde_pas_le_demarrage(monkeypatch):
    lent = _GristQuiPend()
    monkeypatch.setattr(dependencies, "get_grist_api", lambda: lent)
    debut = time.monotonic()
    try:
        with TestClient(app) as c:
            assert c.get("/health").status_code == 200
            assert time.monotonic() - debut < 3
        # Arrêt immédiat lui aussi : le thread de vérification, toujours
        # bloqué, est un thread démon que l'arrêt n'attend pas
        assert time.monotonic() - debut < 5
    finally:
        lent.liberer.set()


# --- 7. Journal d'audit des écritures ---


def _lignes_audit(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "audit"]


def test_audit_ecriture_utilisateur_par_id_sans_email(client, caplog):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10")
    with caplog.at_level(logging.INFO, logger="audit"):
        client.get("/projet/10")
        client.post(
            "/projet/10",
            data={"nom": "Projet Lampadaires", "collectivite_id": "5",
                  "csrf_token": extraire_csrf(page.text)},
            follow_redirects=False,
        )
    lignes = _lignes_audit(caplog)
    assert lignes == [
        "AUDIT_ECRITURE methode=POST chemin=/projet/10 statut=303 utilisateur=2"
    ]
    assert not any("@" in ligne for ligne in lignes)


def test_audit_ecriture_anonyme(client, caplog):
    with caplog.at_level(logging.INFO, logger="audit"):
        client.post("/demande-modification", data={"csrf_token": "faux"})
    assert _lignes_audit(caplog) == [
        "AUDIT_ECRITURE methode=POST chemin=/demande-modification statut=403 "
        "utilisateur=anonyme"
    ]


def test_duree_des_appels_api_journalisee(client, caplog):
    connecter(client, "visiteur@exemple.fr")
    with caplog.at_level(logging.INFO, logger="app.duree"):
        client.get("/api/cartographie/donnees")
        client.get("/login")
    lignes = [r.getMessage() for r in caplog.records if r.name == "app.duree"]
    assert len(lignes) == 1
    assert re.fullmatch(
        r"DUREE_API chemin=/api/cartographie/donnees statut=200 duree_ms=\d+", lignes[0]
    )


# --- 9. Proxies de confiance (FORWARDED_ALLOW_IPS) et limitation par IP ---


async def _statuts_avec_xff(trusted_hosts: str) -> list[int]:
    import httpx
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    # Types ASGI de uvicorn, starlette et httpx non unifiés : ignorés ici
    application = ProxyHeadersMiddleware(
        app, trusted_hosts=trusted_hosts  # pyright: ignore[reportArgumentType]
    )
    transport = httpx.ASGITransport(
        app=application, client=("203.0.113.5", 4000)  # pyright: ignore[reportArgumentType]
    )
    statuts = []
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        for i in range(7):
            reponse = await c.post(
                "/demande-modification", data={"csrf_token": "faux"},
                headers={"X-Forwarded-For": f"198.51.100.{i}"},
            )
            statuts.append(reponse.status_code)
    return statuts


async def test_xff_ignore_si_le_client_n_est_pas_un_proxy_de_confiance():
    # FORWARDED_ALLOW_IPS fixé sur l'IP du proxy : un client direct ne peut
    # pas changer d'IP apparente en falsifiant X-Forwarded-For
    statuts = await _statuts_avec_xff("10.0.0.2")
    assert statuts[5:] == [429, 429]


async def test_xff_avec_etoile_permet_la_falsification():
    # Comportement documenté de « * » (valeur par défaut de l'image) : à
    # n'utiliser que derrière un proxy qui écrase l'en-tête X-Forwarded-For
    statuts = await _statuts_avec_xff("*")
    assert 429 not in statuts


# --- 8. Fichiers statiques versionnés ---


def test_statique_versionne_cache_immutable(client):
    reponse = client.get("/static/style.css?v=abc123")
    assert reponse.status_code == 200
    assert reponse.headers["cache-control"] == "public, max-age=31536000, immutable"


def test_statique_sans_version_cache_court(client):
    reponse = client.get("/static/logo.jpg")
    assert reponse.status_code == 200
    assert reponse.headers["cache-control"] == "public, max-age=300"


def test_tous_les_css_js_locaux_des_templates_sont_versionnes():
    reference = re.compile(r"""(?:src|href)=["'](/static/[^"']+\.(?:css|js))([^"']*)["']""")
    trouves = 0
    for template in sorted((RACINE / "templates").glob("*.html")):
        for chemin, suite in reference.findall(template.read_text(encoding="utf-8")):
            trouves += 1
            assert suite == "?v={{ version_statique() }}", f"{template.name} : {chemin}"
    assert trouves >= 8


def test_pages_rendues_portent_la_version(client):
    connecter(client, "admin@exemple.fr")
    html = client.get("/cartographie").text
    versions = set(re.findall(r'/static/[^"]+\.(?:css|js)\?v=([^"]+)"', html))
    assert len(versions) == 1
    assert re.fullmatch(r"[0-9a-f]{12}", versions.pop())
