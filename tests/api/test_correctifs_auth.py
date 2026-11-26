"""Correctifs du lot « auth » — routes : inscription fermée, CSRF non ASCII,
SSO seul mode de connexion (aucune route de connexion locale, limite par IP
du flux SSO), sessions (durée absolue, révocation), déconnexion en POST,
journal d'audit.

Grist simulé (FakeGristApi), IdP jamais contacté, données synthétiques.
"""

import base64
import json
import logging
import time

import pytest

from app import dependencies
from app.api.auth import LIMITE_SSO
from app.core.audit import empreinte_email
from app.repositories.types import TABLE_UTILISATEURS
from tests.conftest import connecter, extraire_csrf

OIDC_ENV = {"OIDC_ISSUER": "https://idp.exemple.test/realms/fdr", "OIDC_CLIENT_ID": "tcd"}


def _contenu_session(client) -> dict:
    """Contenu (signé, non chiffré) du cookie de session."""
    valeur = client.cookies.get("session")
    if not valeur or valeur == "null":
        return {}
    return json.loads(base64.b64decode(valeur.split(".")[0]))


def _audit(caplog) -> list[str]:
    """Événements d'authentification du journal d'audit (les lignes
    AUDIT_ECRITURE du socle HTTP, écrites dans le même journal, sont
    vérifiées par leurs propres tests)."""
    return [
        r.getMessage() for r in caplog.records
        if r.name == "audit" and not r.getMessage().startswith("AUDIT_ECRITURE ")
    ]


@pytest.fixture
def audit_log(caplog):
    caplog.set_level(logging.INFO, logger="audit")
    return caplog


@pytest.fixture
def inscription_ouverte(monkeypatch):
    monkeypatch.setenv("INSCRIPTION_OUVERTE", "true")
    dependencies.get_settings.cache_clear()


# --- 1. Inscription fermée par défaut ---


def test_inscription_fermee_get_et_post_404(client, monkeypatch):
    monkeypatch.setenv("INSCRIPTION_OUVERTE", "false")
    dependencies.get_settings.cache_clear()
    assert client.get("/inscription").status_code == 404
    donnees = {
        "prenom": "Nina", "nom": "Nouvelle", "email": "nina@exemple.fr",
        "organisation": "", "collectivite": "5", "csrf_token": "quelconque",
    }
    # 404 AVANT le CSRF et le rate limiting : jamais 403 ni 429
    statuts = {client.post("/inscription", data=donnees).status_code for _ in range(7)}
    assert statuts == {404}
    assert client.post("/inscription", data={}).status_code == 404
    emails = {r.get("email") for r in client.fake_grist.records[TABLE_UTILISATEURS]}
    assert "nina@exemple.fr" not in emails
    # Aucun lien vers l'inscription sur la page de connexion
    assert 'href="/inscription"' not in client.get("/login").text


def test_inscription_ouverte_collectivite_inconnue_ramenee_a_zero(
    client, inscription_ouverte
):
    csrf = extraire_csrf(client.get("/inscription").text)
    reponse = client.post(
        "/inscription",
        data={
            "prenom": "Nina", "nom": "Nouvelle", "email": "nina@exemple.fr",
            "organisation": "", "collectivite": "424242", "csrf_token": csrf,
        },
    )
    assert reponse.status_code == 200
    cree = [
        r for r in client.fake_grist.records[TABLE_UTILISATEURS]
        if r.get("email") == "nina@exemple.fr"
    ]
    assert len(cree) == 1
    assert cree[0]["collectivite"] == 0
    assert cree[0]["droits"] == "En attente"


def test_inscription_ouverte_message_sans_promesse_d_email(client, inscription_ouverte):
    csrf = extraire_csrf(client.get("/inscription").text)
    reponse = client.post(
        "/inscription",
        data={
            "prenom": "Nina", "nom": "Nouvelle", "email": "nina@exemple.fr",
            "organisation": "", "collectivite": "5", "csrf_token": csrf,
        },
    )
    assert "prise en compte" in reponse.text
    assert "Un administrateur la traitera prochainement" in reponse.text
    assert "recevrez un email" not in reponse.text.lower()


# --- 2. Jetons non ASCII : 403 propre, jamais 500 ---


def test_csrf_non_ascii_sur_post_authentifie(client):
    connecter(client, "visiteur@exemple.fr")
    reponse = client.post("/demande-modification", data={"csrf_token": "é"})
    assert reponse.status_code == 403
    assert "Jeton CSRF invalide" in reponse.text


def test_csrf_non_ascii_sur_admin(client):
    connecter(client, "admin@exemple.fr")
    reponse = client.post(
        "/admin/utilisateur/4",
        data={"droits": "Editeur", "collectivite": "5", "csrf_token": "é"},
    )
    assert reponse.status_code == 403
    attente = next(r for r in client.fake_grist.records[TABLE_UTILISATEURS] if r["id"] == 4)
    assert attente["droits"] == "En attente"


def test_state_oidc_non_ascii_refus_propre(client, monkeypatch):
    """Vrai OidcService : /auth/sso place un state en session, puis le retour
    de l'IdP présente un state non ASCII (ex-erreur 500)."""
    for cle, valeur in OIDC_ENV.items():
        monkeypatch.setenv(cle, valeur)
    dependencies.get_settings.cache_clear()
    service = dependencies.get_oidc_service()

    async def _metadata():
        return {
            "authorization_endpoint": "https://idp.exemple.test/auth",
            "token_endpoint": "https://idp.exemple.test/token",
        }

    monkeypatch.setattr(service, "_get_metadata", _metadata)
    depart = client.get("/auth/sso", follow_redirects=False)
    assert depart.headers["location"].startswith("https://idp.exemple.test/auth?")
    assert _contenu_session(client).get("oidc_state")
    reponse = client.get(
        "/auth/callback", params={"state": "état-é", "code": "x"}, follow_redirects=False
    )
    assert reponse.status_code == 303
    assert reponse.headers["location"] == "/login"
    assert "oidc_state" not in _contenu_session(client)  # usage unique


# --- 3. SSO seul mode de connexion ---


def _activer_sso(monkeypatch):
    for cle, valeur in OIDC_ENV.items():
        monkeypatch.setenv(cle, valeur)
    dependencies.get_settings.cache_clear()
    dependencies.get_oidc_service.cache_clear()


def test_aucune_route_de_connexion_locale(client, monkeypatch):
    """Ni formulaire d'identifiants, ni POST /login : la page de connexion ne
    propose que le bouton SSO (identique au dépôt de référence)."""
    _activer_sso(monkeypatch)
    page = client.get("/login").text
    assert 'href="/auth/sso"' in page
    assert "Se connecter avec France Data Réseau" in page
    assert "<form" not in page.split('<main', 1)[1].split("</main>", 1)[0]
    assert 'type="password"' not in page and 'name="email"' not in page
    reponse = client.post("/login", data={"email": "admin@exemple.fr"},
                          follow_redirects=False)
    assert reponse.status_code == 405
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    chemins = {getattr(route, "path", "") for route in client.app.routes}  # type: ignore[attr-defined]
    assert "/mon-mot-de-passe" not in chemins


@pytest.mark.parametrize("route", ["/auth/sso", "/auth/callback"])
def test_flux_sso_limite_par_ip(client, monkeypatch, route):
    """Démarrage et retour du SSO limités par IP (LIMITE_SSO) : au-delà,
    429 avec Retry-After ; une autre adresse n'est pas concernée."""
    _activer_sso(monkeypatch)

    class _Stub:
        enabled = True

        async def authorize_redirect_url(self, request):
            return "https://idp.exemple.test/authorize"

        async def fetch_verified_email(self, request):
            return None  # échec côté IdP : retour à /login

    monkeypatch.setattr("app.api.auth.get_oidc_service", lambda: _Stub())
    maximum = int(LIMITE_SSO.split("/")[0])
    attaquant = _client_depuis(client, "198.51.100.7")
    statuts = [attaquant.get(route, follow_redirects=False).status_code
               for _ in range(maximum + 1)]
    assert statuts == [303] * maximum + [429]
    refus = attaquant.get(route, follow_redirects=False)
    assert refus.status_code == 429 and int(refus.headers["retry-after"]) >= 1
    assert "Trop de tentatives" in refus.text
    autre = _client_depuis(client, "192.0.2.11")
    assert autre.get(route, follow_redirects=False).status_code == 303


def test_limite_sso_regroupe_un_prefixe_ipv6(client, monkeypatch):
    """Toutes les adresses d'un même /64 comptent pour une seule (sinon une
    rotation dans le préfixe annulerait la limite)."""
    _activer_sso(monkeypatch)

    class _Stub:
        enabled = True

        async def authorize_redirect_url(self, request):
            return "https://idp.exemple.test/authorize"

    monkeypatch.setattr("app.api.auth.get_oidc_service", lambda: _Stub())
    maximum = int(LIMITE_SSO.split("/")[0])
    statuts = [
        _client_depuis(client, f"2001:db8:0:7::{i + 1:x}")
        .get("/auth/sso", follow_redirects=False).status_code
        for i in range(maximum + 1)
    ]
    assert statuts == [303] * maximum + [429]
    voisin = _client_depuis(client, "2001:db8:0:8::1")
    assert voisin.get("/auth/sso", follow_redirects=False).status_code == 303


# --- 4. Sessions : durée absolue, identifiant de session ---


def test_session_oidc_contient_auth_at_et_identifiant(client):
    avant = int(time.time())
    connecter(client, "editeur@exemple.fr")
    session = _contenu_session(client)
    assert avant <= session["auth_at"] <= int(time.time())
    assert isinstance(session["sid"], str) and len(session["sid"]) >= 16
    assert session["email"] == "editeur@exemple.fr"


def test_duree_absolue_depassee_retour_login(client, monkeypatch, audit_log):
    connecter(client, "editeur@exemple.fr")
    decalage = {"secondes": 0}
    original = dependencies.session_expiree

    def _horloge_avancee(request, duree):
        return original(request, duree, maintenant=time.time() + decalage["secondes"])

    monkeypatch.setattr(dependencies, "session_expiree", _horloge_avancee)
    decalage["secondes"] = 12 * 3600 - 120
    assert client.get("/", follow_redirects=False).status_code == 200
    decalage["secondes"] = 12 * 3600
    reponse = client.get("/", follow_redirects=False)
    assert reponse.status_code == 303
    assert reponse.headers["location"] == "/login"
    # Session VIDÉE : revenir à l'heure actuelle ne la ressuscite pas
    decalage["secondes"] = 0
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert (
        f"SESSION_EXPIREE email={empreinte_email('editeur@exemple.fr')} motif=duree_absolue"
        in _audit(audit_log)
    )


def test_session_sans_auth_at_exige_une_reconnexion(client, monkeypatch):
    """Cookie au format antérieur (identité seule) : reconnexion exigée."""
    import app.api.auth as routes

    def _ancien_format(request, email):
        request.session.clear()
        request.session["email"] = email

    monkeypatch.setattr(routes, "open_user_session", _ancien_format)
    connecter(client, "editeur@exemple.fr")
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


# --- 4. Déconnexion en POST avec CSRF ---


def test_get_logout_ne_deconnecte_plus(client):
    connecter(client, "editeur@exemple.fr")
    reponse = client.get("/logout", follow_redirects=False)
    assert reponse.status_code == 303
    assert reponse.headers["location"] == "/"
    assert client.get("/", follow_redirects=False).status_code == 200


@pytest.mark.parametrize("donnees", [{}, {"csrf_token": "falsifie"}, {"csrf_token": "é"}])
def test_post_logout_sans_csrf_valide_refuse(client, donnees):
    connecter(client, "editeur@exemple.fr")
    assert client.post("/logout", data=donnees, follow_redirects=False).status_code == 403
    assert client.get("/", follow_redirects=False).status_code == 200  # toujours connecté


def test_post_logout_avec_csrf_deconnecte_et_journalise(client, audit_log):
    connecter(client, "editeur@exemple.fr")
    csrf = extraire_csrf(client.get("/").text)
    reponse = client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert reponse.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert (
        f"LOGOUT email={empreinte_email('editeur@exemple.fr')} ip=testclient"
        in _audit(audit_log)
    )


def test_post_logout_sans_session_retour_login(client):
    reponse = client.post("/logout", data={}, follow_redirects=False)
    assert reponse.status_code == 303
    assert reponse.headers["location"] == "/login"


def _cookie_copie(client) -> str:
    valeur = client.cookies.get("session")
    assert valeur
    return valeur


def test_cookie_copie_refuse_apres_deconnexion(client, audit_log):
    """Une copie du cookie de session n'est plus acceptée après POST /logout
    (révocation côté serveur)."""
    connecter(client, "admin@exemple.fr")
    copie = _cookie_copie(client)
    autre_navigateur = _client_depuis(client, "203.0.113.5")
    autre_navigateur.cookies.set("session", copie)
    assert autre_navigateur.get("/admin", follow_redirects=False).status_code == 200

    csrf = extraire_csrf(client.get("/").text)
    assert client.post("/logout", data={"csrf_token": csrf},
                       follow_redirects=False).headers["location"] == "/login"

    vole = _client_depuis(client, "203.0.113.6")
    vole.cookies.set("session", copie)
    reponse = vole.get("/admin", follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    assert (
        f"SESSION_EXPIREE email={empreinte_email('admin@exemple.fr')} "
        "motif=session_revoquee" in _audit(audit_log)
    )


def test_deconnexion_ne_revoque_que_la_session_courante(client):
    """Un autre appareil du même compte (autre session) reste connecté."""
    connecter(client, "editeur@exemple.fr")
    autre_appareil = _client_depuis(client, "203.0.113.9")
    connecter(autre_appareil, "editeur@exemple.fr")
    csrf = extraire_csrf(client.get("/").text)
    client.post("/logout", data={"csrf_token": csrf})
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert autre_appareil.get("/", follow_redirects=False).status_code == 200


def test_session_sans_identifiant_exige_une_reconnexion(client, monkeypatch, audit_log):
    """Cookie ouvert avant la révocation à la déconnexion (pas de ``sid``) :
    une reconnexion unique est exigée, comme pour ``auth_at``."""
    import app.api.auth as routes
    from app.core import security

    def _sans_sid(request, email):
        security.open_user_session(request, email)
        request.session.pop(security.SESSION_SID)

    monkeypatch.setattr(routes, "open_user_session", _sans_sid)
    connecter(client, "editeur@exemple.fr")
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert any("motif=session_sans_identifiant" in m for m in _audit(audit_log))


def test_registre_illisible_au_redemarrage_echec_ferme(client, monkeypatch, audit_log):
    """Registre des révocations tronqué puis redémarrage : la copie du cookie
    d'une session déconnectée reste refusée (toute session ouverte avant le
    démarrage exige une reconnexion), le fichier illisible est mis de côté
    au lieu d'être écrasé, et une nouvelle connexion fonctionne."""
    import os
    from pathlib import Path

    from app.core import security

    class _IlYADeuxMinutes:
        @staticmethod
        def time() -> float:
            return time.time() - 120

    fichier = Path(os.environ["SESSIONS_REVOQUEES_FILE"])  # conftest : tmp_path
    with monkeypatch.context() as m:
        m.setattr(security, "time", _IlYADeuxMinutes)  # auth_at : avant le redémarrage
        connecter(client, "admin@exemple.fr")
    copie = _cookie_copie(client)
    csrf = extraire_csrf(client.get("/").text)
    client.post("/logout", data={"csrf_token": csrf})
    tronque = fichier.read_text(encoding="utf-8")[:-3]
    fichier.write_text(tronque, encoding="utf-8")
    dependencies.get_registre_revocations.cache_clear()  # « redémarrage »

    vole = _client_depuis(client, "203.0.113.6")
    vole.cookies.set("session", copie)
    reponse = vole.get("/admin", follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    assert any("motif=registre_illisible" in m for m in _audit(audit_log))
    mis_de_cote = list(fichier.parent.glob(f"{fichier.name}.illisible-*"))
    assert [p.read_text(encoding="utf-8") for p in mis_de_cote] == [tronque]

    connecter(client, "admin@exemple.fr")  # session ouverte après le démarrage
    assert client.get("/admin", follow_redirects=False).status_code == 200
    csrf = extraire_csrf(client.get("/").text)
    client.post("/logout", data={"csrf_token": csrf})
    assert mis_de_cote[0].read_text(encoding="utf-8") == tronque  # jamais écrasé
    assert len(json.loads(fichier.read_text(encoding="utf-8"))) == 1


@pytest.mark.parametrize("deconnexion_entre_deux", [False, True],
                         ids=["fichier_absent", "registre_reecrit"])
def test_registre_illisible_echec_ferme_survit_au_redemarrage_suivant(
    client, monkeypatch, deconnexion_entre_deux
):
    """Registre tronqué, premier redémarrage (copie refusée), puis second
    redémarrage : la copie du cookie de la session déconnectée reste refusée,
    que le registre ait été réécrit entre-temps ou non."""
    import os
    from pathlib import Path

    from app.core import security

    class _IlYADeuxMinutes:
        @staticmethod
        def time() -> float:
            return time.time() - 120

    fichier = Path(os.environ["SESSIONS_REVOQUEES_FILE"])  # conftest : tmp_path
    with monkeypatch.context() as m:
        m.setattr(security, "time", _IlYADeuxMinutes)  # auth_at : avant les redémarrages
        connecter(client, "admin@exemple.fr")
    copie = _cookie_copie(client)
    csrf = extraire_csrf(client.get("/").text)
    client.post("/logout", data={"csrf_token": csrf})
    fichier.write_text(fichier.read_text(encoding="utf-8")[:-3], encoding="utf-8")
    vole = _client_depuis(client, "203.0.113.6")
    vole.cookies.set("session", copie)

    dependencies.get_registre_revocations.cache_clear()  # premier redémarrage
    assert vole.get("/admin", follow_redirects=False).headers["location"] == "/login"
    if deconnexion_entre_deux:  # le registre est réécrit sans l'entrée perdue
        connecter(client, "editeur@exemple.fr")
        csrf = extraire_csrf(client.get("/").text)
        client.post("/logout", data={"csrf_token": csrf})
        assert len(json.loads(fichier.read_text(encoding="utf-8"))) == 1
    dependencies.get_registre_revocations.cache_clear()  # second redémarrage
    reponse = vole.get("/admin", follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    connecter(client, "admin@exemple.fr")  # session ouverte après la perte : acceptée
    assert client.get("/admin", follow_redirects=False).status_code == 200


def test_registre_des_revocations_charge_au_demarrage(client, caplog):
    """Le registre est lu au démarrage : un fichier illisible est signalé
    tout de suite, pas à la première requête qui porte une session."""
    import os
    from pathlib import Path

    from fastapi.testclient import TestClient

    from app.main import app

    Path(os.environ["SESSIONS_REVOQUEES_FILE"]).write_text("{tronqué", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="app.core.revocation"):
        with TestClient(app):
            pass
    assert any("illisible" in r.getMessage() for r in caplog.records
               if r.name == "app.core.revocation")


def test_registre_inaccessible_eacces_connexion_et_deconnexion(client, monkeypatch, caplog):
    """Dossier du registre non traversable (EACCES sur ``stat``) : l'application
    démarre en signalant le registre (ERROR), et une session ouverte après le
    démarrage fonctionne, déconnexion comprise — jamais de page 500. La copie
    du cookie déconnecté reste refusée (révocation en mémoire)."""
    import os
    from pathlib import Path

    from tests.conftest import refuser_acces_sous

    fichier = Path(os.environ["SESSIONS_REVOQUEES_FILE"])  # conftest : tmp_path
    fichier.write_text("{}", encoding="utf-8")
    refuser_acces_sous(monkeypatch, fichier.parent)
    with caplog.at_level(logging.WARNING), client:  # lifespan : registre chargé
        connecter(client, "admin@exemple.fr")
        assert client.get("/", follow_redirects=False).status_code == 200
        assert client.get("/admin", follow_redirects=False).status_code == 200
        assert client.get("/login", follow_redirects=False).headers["location"] == "/"
        copie = _cookie_copie(client)
        csrf = extraire_csrf(client.get("/").text)
        reponse = client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
        assert reponse.status_code == 303
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"
        vole = _client_depuis(client, "203.0.113.6")
        vole.cookies.set("session", copie)
        assert vole.get("/admin", follow_redirects=False).status_code == 303
    erreurs = [r.getMessage() for r in caplog.records
               if r.name == "app.core.revocation" and r.levelno == logging.ERROR]
    assert len(erreurs) == 1 and "illisible (PermissionError)" in erreurs[0]
    assert not any("Initialisation anticipée" in r.getMessage() for r in caplog.records)


def _deux_onglets_puis_reconnexion(client, email="editeur@exemple.fr") -> str:
    """Onglets A et B chargés ; déconnexion depuis A ; reconnexion. Renvoie
    le jeton (périmé) de l'onglet B."""
    connecter(client, email)
    jeton_a = extraire_csrf(client.get("/").text)
    jeton_b = extraire_csrf(client.get("/").text)
    client.post("/logout", data={"csrf_token": jeton_a})
    connecter(client, email)
    assert client.get("/", follow_redirects=False).status_code == 200
    return jeton_b


@pytest.mark.parametrize(
    "en_tetes",
    [{"Sec-Fetch-Site": "same-origin"}, {"Origin": "http://localhost:8000"},
     {"Origin": "http://LOCALHOST:8000"}],
)
def test_logout_jeton_perime_meme_origine_deconnecte(client, audit_log, en_tetes):
    jeton_b = _deux_onglets_puis_reconnexion(client)
    reponse = client.post("/logout", data={"csrf_token": jeton_b}, headers=en_tetes,
                          follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert (
        f"LOGOUT email={empreinte_email('editeur@exemple.fr')} ip=testclient jeton=perime"
        in _audit(audit_log)
    )


@pytest.mark.parametrize(
    "en_tetes",
    [{}, {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
     {"Sec-Fetch-Site": "none"}, {"Origin": "https://malveillant.exemple"},
     {"Origin": "null"}, {"Origin": "http://localhost:8000.malveillant.exemple"},
     {"Sec-Fetch-Site": "cross-site", "Origin": "http://localhost:8000"},
     {"Referer": "http://localhost:8000/"}],
)
def test_logout_jeton_perime_autre_origine_refuse(client, en_tetes):
    jeton_b = _deux_onglets_puis_reconnexion(client)
    reponse = client.post("/logout", data={"csrf_token": jeton_b}, headers=en_tetes,
                          follow_redirects=False)
    assert reponse.status_code == 403
    assert client.get("/", follow_redirects=False).status_code == 200  # toujours connecté


@pytest.mark.parametrize(
    "email, classes",
    [
        ("editeur@exemple.fr", "btn btn-secondary btn-sm"),  # menu principal
        ("attente@exemple.fr", "btn btn-secondary"),  # page « accès refusé »
    ],
)
def test_deconnexion_est_un_formulaire_post(client, email, classes):
    connecter(client, email)
    page = client.get("/").text
    assert 'href="/logout"' not in page
    debut = page.index('<form action="/logout" method="post"')
    formulaire = page[debut:page.index("</form>", debut)]
    assert 'name="csrf_token"' in formulaire
    assert f'<button type="submit" class="{classes}"' in formulaire
    assert "Se déconnecter" in formulaire


# --- 5. Clients vus depuis une autre adresse ---


def _client_depuis(client, ip: str):
    """Autre navigateur, vu depuis l'adresse ``ip`` (même double Grist)."""
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app, client=(ip, 50000))



# --- 7. Journal d'audit ---


def test_audit_connexion_oidc(client, audit_log, monkeypatch):
    connecter(client, "editeur@exemple.fr")

    class _Stub:
        enabled = True

        async def fetch_verified_email(self, request):
            return "inconnu@exemple.fr"

    monkeypatch.setattr("app.api.auth.get_oidc_service", lambda: _Stub())
    client.get("/auth/callback", follow_redirects=False)
    assert _audit(audit_log) == [
        f"LOGIN_OK email={empreinte_email('editeur@exemple.fr')} ip=testclient "
        "mode=oidc compte=2",
        f"LOGIN_ECHEC email={empreinte_email('inconnu@exemple.fr')} ip=testclient "
        "mode=oidc motif=compte_absent",
    ]


def test_audit_droits_modifies(client, audit_log):
    connecter(client, "admin@exemple.fr")
    csrf = extraire_csrf(client.get("/admin").text)
    reponse = client.post(
        "/admin/utilisateur/4",
        data={"droits": "Editeur", "collectivite": "5", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert reponse.status_code == 303
    messages = [m for m in _audit(audit_log) if m.startswith("DROITS_MODIFIES")]
    assert messages == ['DROITS_MODIFIES compte=4 droits="En attente -> Editeur" admin=1']
