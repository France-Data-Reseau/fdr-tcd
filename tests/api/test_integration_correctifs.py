"""Cohérence entre les lots de correctifs de l'audit (intégration).

- CSP (socle HTTP) et police Inter auto-hébergée (front) : la page ne charge
  aucune feuille ni police externe, la CSP n'autorise que 'self' pour les
  polices, et les fichiers woff2 sont servis avec leur type MIME ;
- page authentifiée : formulaire de déconnexion en POST avec jeton CSRF
  (auth) ET fichiers statiques versionnés par ``version_statique()``
  (socle HTTP), réponse ``no-store`` ;
- liaison d'un cas d'usage puis saisie de l'usage : valeurs initiales (services)
  et enregistrement (``save_usage``) passent tous deux par les lectures
  fraîches FILTRÉES de BDD_UsagesProjets (grist), références inexistantes
  écartées ;
- journal d'audit : écritures (socle HTTP) et connexions (auth) dans le même
  logger « audit », valeurs nettoyées ;
- configuration : aucun réglage déclaré deux fois.

Double de Grist uniquement, données synthétiques.
"""

import logging
import re
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.statiques import CACHE_COURT, CACHE_VERSIONNE
from app.repositories.types import TABLE_PROJETS, TABLE_USAGES_PROJETS
from tests.api.test_correctifs_grist import GristInstrumente
from tests.conftest import connecter, extraire_csrf

RACINE = Path(__file__).resolve().parent.parent.parent


@pytest.fixture
def fake_grist():
    """Double qui applique et journalise le paramètre ``filter`` de Grist."""
    return GristInstrumente()


# --- CSP et police Inter auto-hébergée ------------------------------------------


def test_csp_et_police_auto_hebergee_coherentes(client):
    page = client.get("/login")
    assert page.status_code == 200
    csp = page.headers["Content-Security-Policy"]
    directives = {d.split()[0]: d.split()[1:] for d in csp.split("; ")}
    assert directives["font-src"] == ["'self'"]
    assert directives["style-src"] == ["'self'", "'unsafe-inline'"]
    assert "googleapis" not in csp and "gstatic" not in csp
    # Aucune feuille de style ni préconnexion vers un hôte externe
    liens = re.findall(r"<link[^>]+>", page.text)
    assert liens, "la page doit charger sa feuille de style locale"
    for lien in liens:
        assert "http://" not in lien and "https://" not in lien, lien
    # La feuille de style (versionnée) déclare Inter depuis /static/fonts
    href = re.search(r'href="(/static/style\.css\?v=[^"]+)"', page.text)
    assert href is not None
    feuille = client.get(href.group(1))
    assert feuille.headers["Cache-Control"] == CACHE_VERSIONNE
    polices = re.findall(r"url\(([^)]+\.woff2)\)", feuille.text)
    assert polices and all(p.startswith("/static/fonts/inter/") for p in polices)
    for chemin in set(polices):
        police = client.get(chemin)
        assert police.status_code == 200
        assert police.headers["content-type"] == "font/woff2"
        assert police.headers["Cache-Control"] == CACHE_COURT
        assert police.content[:4] == b"wOF2"


# --- Déconnexion (auth) et versions des statiques (socle HTTP) -------------------


def test_page_authentifiee_deconnexion_post_et_statiques_versionnes(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/")
    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    html = page.text
    # Déconnexion : formulaire POST avec jeton CSRF, plus de lien GET
    assert 'href="/logout"' not in html
    debut = html.index('<form action="/logout" method="post"')
    assert 'name="csrf_token"' in html[debut:html.index("</form>", debut)]
    # Tous les CSS/JS locaux portent la même version, aucun ?v= manuel
    versions = set(re.findall(r'/static/[^"\']+\.(?:css|js)\?v=([^"\'&]+)', html))
    assert len(versions) == 1
    assert not re.search(r'\.(?:css|js)\?v=\d+["\']', html)
    # La déconnexion fonctionne avec le jeton de la page
    reponse = client.post(
        "/logout", data={"csrf_token": extraire_csrf(html)}, follow_redirects=False
    )
    assert reponse.status_code == 303
    assert client.get("/", follow_redirects=False).status_code == 303


# --- Valeurs initiales (services) et lectures filtrées (grist) -------------------


def _lectures_usages(fake: GristInstrumente, debut: int) -> list[dict | None]:
    return [f for t, f in fake.filtres[debut:] if t == TABLE_USAGES_PROJETS]


def test_liaison_puis_saisie_usage_lectures_filtrees_et_references_valides(client):
    fake = client.fake_grist
    # Projet 11 sans aucune ligne d'usage : l'historique v1 sera repris,
    # sans les références disparues (888888, 999999)
    fake.records[TABLE_USAGES_PROJETS] = [
        u for u in fake.records[TABLE_USAGES_PROJETS] if u["projet"] != 11
    ]
    projet = next(r for r in fake.records[TABLE_PROJETS] if r["id"] == 11)
    projet.update(
        {"avancement": "Exploitation partielle", "connectivites": ["L", 71, 888888],
         "solutions": ["L", 999999, 90]}
    )
    connecter(client, "admin@exemple.fr")
    page = client.get("/projet/11/cas-usage/nouveau?collectivite_id=6")

    debut = len(fake.filtres)
    reponse = client.post(
        "/projet/11/cas-usage/nouveau",
        data={"mode": "select", "cas_usage_ids": ["21"], "collectivite_id": "6",
              "action": "retour", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,  # la page affichée ensuite lit le cache
    )
    assert reponse.status_code == 303
    # _valeurs_initiales (projet) puis _assurer_usage (couple) : lectures
    # fraîches filtrées uniquement, jamais la table entière
    assert _lectures_usages(fake, debut) == [
        {"projet": [11]},
        {"projet": [11], "cas_usage": [21]},
    ]
    usage = next(
        u for u in fake.records[TABLE_USAGES_PROJETS]
        if u["projet"] == 11 and u["cas_usage"] == 21
    )
    assert usage["avancement"] == "Exploitation partielle"
    assert usage["connectivites"] == ["L", 71]
    assert usage["solutions"] == ["L", 90]

    # Saisie de l'usage : save_usage relit le seul couple, et la route écarte
    # les références inexistantes avant l'écriture
    formulaire = client.get("/projet/11/usage/21?collectivite_id=6")
    assert formulaire.status_code == 200
    debut = len(fake.filtres)
    reponse = client.post(
        "/projet/11/usage/21",
        data={"avancement_niveau": "2", "connectivites": ["71", "888888"],
              "collectivite_id": "6", "csrf_token": extraire_csrf(formulaire.text)},
        follow_redirects=False,
    )
    assert reponse.status_code == 303
    assert _lectures_usages(fake, debut) == [{"projet": [11], "cas_usage": [21]}]
    lignes = [
        u for u in fake.records[TABLE_USAGES_PROJETS]
        if u["projet"] == 11 and u["cas_usage"] == 21
    ]
    assert len(lignes) == 1
    assert lignes[0]["avancement"] == "Expérimentation"
    assert lignes[0]["connectivites"] == ["L", 71]


# --- Journal d'audit commun (auth et socle HTTP) ----------------------------------


def test_journal_d_audit_commun_et_nettoye(client, caplog):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/")
    with caplog.at_level(logging.INFO, logger="audit"):
        client.post("/x%0AFAUX_EVENEMENT%20utilisateur=1", data={})
        client.post(
            "/logout", data={"csrf_token": extraire_csrf(page.text)},
            follow_redirects=False,
        )
    lignes = [r.getMessage() for r in caplog.records if r.name == "audit"]
    # Écritures (socle HTTP) et déconnexion (auth) dans le MÊME journal
    assert any(ligne.startswith("AUDIT_ECRITURE methode=POST chemin=/logout") for ligne in lignes)
    assert any(ligne.startswith("LOGOUT ") for ligne in lignes)
    # Chemin forgé : aucun retour à la ligne, donc aucune fausse ligne
    forge = [ligne for ligne in lignes if "FAUX_EVENEMENT" in ligne]
    assert len(forge) == 1
    assert "\n" not in forge[0] and forge[0].startswith("AUDIT_ECRITURE ")
    assert not any("@" in ligne for ligne in lignes)


# --- Configuration ------------------------------------------------------------------


def test_reglages_declares_une_seule_fois():
    source = (RACINE / "app" / "core" / "config.py").read_text(encoding="utf-8")
    declares = re.findall(r"^    ([A-Z][A-Z0-9_]+):", source, flags=re.MULTILINE)
    doublons = {nom for nom in declares if declares.count(nom) > 1}
    assert not doublons
    assert set(declares) == set(Settings.model_fields)
    for nom in (
        "INSCRIPTION_OUVERTE", "SESSION_ABSOLUTE_MAX_AGE_SECONDS",  # auth
        "MAX_REQUEST_BYTES",  # socle HTTP
        "GRIST_POOL_TIMEOUT", "CACHE_STALE_MAX_SECONDS",  # grist
    ):
        assert nom in declares
    assert Settings.model_fields["GRIST_TIMEOUT_READ"].default == 10.0
