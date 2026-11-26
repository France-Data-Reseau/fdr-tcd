"""SSO de bout en bout : routes réelles, ``OidcService`` réel, IdP simulé.

Contrairement aux tests qui remplacent le service OIDC par un bouchon, ici
seul le réseau est simulé (``tests/idp_simule.py``) : le parcours complet
/login -> /auth/sso -> IdP -> /auth/callback -> session passe par la
découverte, le JWKS, l'échange du code (PKCE) et la validation réelle de
l'id_token, comme avec l'IdP de France Data Réseau.

Couvre : connexion par rôle (dont « Extention » et « En attente »), liste
fermée, email non vérifié, state / nonce / code falsifiés ou rejoués, jetons
expirés ou forgés, rotation des clés, IdP injoignable ou lent (délai borné),
réponses hors contrat (JSON trop imbriqué, point d'accès mal formé),
déconnexion puis rejeu du cookie, jeton CSRF périmé.

Données synthétiques uniquement ; aucun appel réseau.
"""

import time
from copy import deepcopy
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from app import dependencies
from app.core.config import Settings
from app.services import oidc_service
from app.services.oidc_service import OidcService
from scripts.check_sso_keycloak import verifier
from tests.conftest import UTILISATEURS_TEST, connecter, extraire_csrf
from tests.idp_simule import IdpSimule, RefusAutorisation

ISSUER = "https://idp.exemple.test/realms/fdr"
APP_PUBLIQUE = "http://localhost:8000"  # APP_PUBLIC_URL des tests (conftest)
REDIRECT_URI = f"{APP_PUBLIQUE}/auth/callback"

ECHEC = "La connexion via France Data Réseau a échoué. Réessayez."
INDISPONIBLE = "Le service d&#39;authentification est momentanément indisponible."
NON_AUTORISE = "Votre compte n&#39;est pas encore autorisé sur la plateforme."

UTILISATEURS = deepcopy(UTILISATEURS_TEST) + [
    {"id": 5, "email": "extention@exemple.fr", "droits": "Extention",
     "prenom": "Xavier", "nom": "Extension", "organisation": "", "collectivite": 5},
    # Compte ADMINISTRATEUR dont l'email n'est pas vérifié par l'IdP
    {"id": 6, "email": "non-verifie@exemple.fr", "droits": "Administrateur",
     "prenom": "Nina", "nom": "NonVerifie", "organisation": "", "collectivite": 0},
    # Email saisi avec des majuscules dans Grist (l'IdP l'émet en minuscules)
    {"id": 7, "email": "Casse.Mixte@Exemple.fr", "droits": "Editeur",
     "prenom": "Camille", "nom": "Casse", "organisation": "", "collectivite": 5},
]


@pytest.fixture
def idp(client, monkeypatch):
    """SSO configuré vers l'IdP simulé ; un seul OidcService (caches de la
    découverte et du JWKS partagés par les requêtes, comme en production)."""
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "tcd")
    dependencies.get_settings.cache_clear()
    dependencies.get_oidc_service.cache_clear()
    simule = IdpSimule(ISSUER, "tcd", [REDIRECT_URI])
    for compte in UTILISATEURS:
        simule.ajouter_compte(str(compte["email"]).lower(),
                              email_verified=compte["email"] != "non-verifie@exemple.fr")
    simule.ajouter_compte("inconnu@exemple.fr")  # connu de l'IdP, absent de Grist
    client.fake_grist.records["BDD_Utilisateurs"] = deepcopy(UTILISATEURS)
    service = OidcService(dependencies.get_settings(), transport=simule.transport())
    monkeypatch.setattr("app.api.auth.get_oidc_service", lambda: service)
    return simule


def _autre_navigateur():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def demarrer(client) -> str:
    """Clic sur « Se connecter avec France Data Réseau » : URL d'autorisation."""
    reponse = client.get("/auth/sso", follow_redirects=False)
    assert reponse.status_code == 303
    return reponse.headers["location"]


def revenir(client, url_retour: str):
    """Le navigateur suit la redirection de l'IdP vers l'application."""
    parties = urlsplit(url_retour)
    assert f"{parties.scheme}://{parties.netloc}{parties.path}" == REDIRECT_URI
    return client.get(f"{parties.path}?{parties.query}", follow_redirects=False)


def connexion(client, idp: IdpSimule, email: str):
    return revenir(client, idp.connexion_navigateur(demarrer(client), email))


def _avec(url: str, **remplacements: str) -> str:
    parties = urlsplit(url)
    query = {k: v[0] for k, v in parse_qs(parties.query).items()}
    query.update(remplacements)
    return parties._replace(query=urlencode(query)).geturl()


def _appels(idp: IdpSimule, point: str) -> list[str]:
    return [issue for nom, issue in idp.appels if nom == point]


def _sans_session(client) -> bool:
    return client.get("/", follow_redirects=False).headers.get("location") == "/login"


# --- Parcours nominal ---


def test_demande_d_autorisation_conforme(client, idp):
    url = demarrer(client)
    parties = urlsplit(url)
    assert f"{parties.scheme}://{parties.netloc}{parties.path}" == f"{ISSUER}/authorize"
    params = {k: v[0] for k, v in parse_qs(parties.query).items()}
    assert params["client_id"] == "tcd"
    assert params["redirect_uri"] == REDIRECT_URI  # APP_PUBLIC_URL, jamais le Host
    assert params["response_type"] == "code"
    assert set(params["scope"].split()) >= {"openid", "email"}
    assert params["code_challenge_method"] == "S256" and len(params["code_challenge"]) >= 43
    assert len(params["state"]) >= 24 and len(params["nonce"]) >= 24


@pytest.mark.parametrize(
    "email, destination, attendu",
    [
        ("admin@exemple.fr", "/", ["Bienvenue, Alice", ">Administrateur<", 'href="/admin"']),
        ("editeur@exemple.fr", "/", ["Bienvenue, Eric", ">Editeur<"]),
        # « Visiteur » (valeur héritée) est lu « Lecteur »
        ("visiteur@exemple.fr", "/", ["Bienvenue, Vera", ">Lecteur<",
                                      'action="/demande-modification"']),
        ("extention@exemple.fr", "/", ["Bienvenue, Xavier", ">Extention<",
                                       "Demande de modification en cours"]),
        ("attente@exemple.fr", "/acces-refuse", ["Demande en attente"]),
        # Casse différente entre l'IdP et Grist
        ("casse.mixte@exemple.fr", "/", ["Bienvenue, Camille"]),
    ],
)
def test_connexion_complete_par_role(client, idp, email, destination, attendu):
    reponse = connexion(client, idp, email)
    assert reponse.status_code == 303
    assert reponse.headers["location"] == destination
    page = client.get(destination)
    for fragment in attendu:
        assert fragment in page.text, fragment
    # Code échangé une fois, avec le verifier PKCE attendu
    assert _appels(idp, "token") == ["ok"]


def test_en_attente_ne_voit_que_la_page_d_attente(client, idp):
    connexion(client, idp, "attente@exemple.fr")
    assert client.get("/", follow_redirects=False).headers["location"] == "/acces-refuse"
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/acces-refuse"


# --- Refus d'identité ---


def test_email_inconnu_de_grist_retour_login(client, idp):
    reponse = connexion(client, idp, "inconnu@exemple.fr")
    assert reponse.headers["location"] == "/login"
    assert NON_AUTORISE in client.get("/login").text
    assert _sans_session(client)


def test_email_non_verifie_refuse_meme_administrateur(client, idp):
    reponse = connexion(client, idp, "non-verifie@exemple.fr")
    assert reponse.headers["location"] == "/login"
    assert ECHEC in client.get("/login").text
    assert _sans_session(client)


def test_annulation_sur_l_idp(client, idp):
    url = demarrer(client)
    retour = idp.connexion_navigateur(url, "personne@exemple.fr")  # error=access_denied
    assert "error=access_denied" in retour
    assert revenir(client, retour).headers["location"] == "/login"
    assert _appels(idp, "token") == []
    assert _sans_session(client)


@pytest.mark.parametrize(
    "falsification",
    ["exp_passe", "aud", "iss", "alg_none", "hs256_cle_publique", "nonce_faux",
     "sans_nonce", "cle_inconnue", "signature_autre_cle", "sans_id_token",
     # Corps JSON qui n'est pas un objet : refus sobre, jamais d'erreur 500
     "reponse_liste"],
)
def test_reponse_falsifiee_de_l_idp_refusee(client, idp, falsification):
    url = demarrer(client)
    idp.falsifier(falsification)
    reponse = revenir(client, idp.connexion_navigateur(url, "admin@exemple.fr"))
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    assert ECHEC in client.get("/login").text
    assert _sans_session(client)


# --- state, nonce, code ---


def test_state_falsifie_refuse_sans_echange_du_code(client, idp):
    retour = idp.connexion_navigateur(demarrer(client), "admin@exemple.fr")
    reponse = revenir(client, _avec(retour, state="etat-falsifie"))
    assert reponse.headers["location"] == "/login"
    assert _appels(idp, "token") == []  # le code n'est même pas présenté
    assert _sans_session(client)


def test_nonce_rejoue_refuse(client, idp):
    """L'IdP (ou un intermédiaire) rend l'id_token, valide et signé, d'un
    parcours précédent : son nonce n'est pas celui de ce parcours."""
    assert connexion(client, idp, "admin@exemple.fr").headers["location"] == "/"
    autre = _autre_navigateur()
    idp.falsifier("rejeu_id_token")
    assert connexion(autre, idp, "admin@exemple.fr").headers["location"] == "/login"
    assert _sans_session(autre)


def test_url_de_retour_rejouee_refusee(client, idp):
    retour = idp.connexion_navigateur(demarrer(client), "editeur@exemple.fr")
    assert revenir(client, retour).headers["location"] == "/"
    autre = _autre_navigateur()
    assert revenir(autre, retour).headers["location"] == "/login"
    assert _appels(idp, "token") == ["ok"]  # rejeu : aucun échange tenté
    assert _sans_session(autre)


def test_code_intercepte_presente_par_un_autre_navigateur(client, idp):
    """Le code de la victime, présenté avec le state de l'attaquant, échoue
    (PKCE) et devient inutilisable (usage unique), même pour la victime."""
    retour_victime = idp.connexion_navigateur(demarrer(client), "admin@exemple.fr")
    code = parse_qs(urlsplit(retour_victime).query)["code"][0]
    attaquant = _autre_navigateur()
    state_attaquant = parse_qs(urlsplit(demarrer(attaquant)).query)["state"][0]
    retour_forge = f"{REDIRECT_URI}?{urlencode({'code': code, 'state': state_attaquant})}"
    reponse = revenir(attaquant, retour_forge)
    assert reponse.headers["location"] == "/login"
    assert _sans_session(attaquant)
    assert revenir(client, retour_victime).headers["location"] == "/login"
    assert _appels(idp, "token") == ["invalid_grant", "invalid_grant"]


# --- Clés de signature ---


class _Horloge:
    """Horloge monotone du module OIDC (caches, intervalle de rechargement)."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t


def test_rotation_des_cles_acceptee(client, idp, monkeypatch):
    horloge = _Horloge()
    monkeypatch.setattr(oidc_service, "time", horloge)
    assert connexion(client, idp, "admin@exemple.fr").headers["location"] == "/"
    horloge.t += 60  # clés encore en cache (300 s), rechargement permis (10 s)
    idp.tourner_cles(retirer_ancienne=True)
    autre = _autre_navigateur()
    assert connexion(autre, idp, "editeur@exemple.fr").headers["location"] == "/"
    # Un rechargement du JWKS (kid inconnu), pas un par requête
    assert _appels(idp, "jwks") == ["ok", "ok"]
    assert _appels(idp, "decouverte") == ["ok"]  # découverte en cache


# --- IdP injoignable ou lent ---


def test_idp_injoignable_au_demarrage(client, idp):
    idp.injoignables.add("decouverte")
    reponse = client.get("/auth/sso", follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    assert INDISPONIBLE in client.get("/login").text


def test_idp_injoignable_a_l_echange_du_code(client, idp):
    url = demarrer(client)
    idp.injoignables.add("token")
    reponse = revenir(client, idp.connexion_navigateur(url, "admin@exemple.fr"))
    assert reponse.headers["location"] == "/login"
    assert ECHEC in client.get("/login").text


@pytest.mark.parametrize("point", ["token", "jwks"])
def test_idp_lent_delai_borne(client, idp, monkeypatch, point):
    """Réponse retenue bien au-delà de l'échéance : la connexion échoue
    proprement à l'échéance (réduite ici à 0,3 s), sans attendre l'IdP."""
    monkeypatch.setattr(oidc_service, "_ECHEANCE_IDP_S", 0.3)
    url = demarrer(client)
    idp.lenteur[point] = 30.0
    debut = time.monotonic()
    reponse = revenir(client, idp.connexion_navigateur(url, "admin@exemple.fr"))
    assert time.monotonic() - debut < 5
    assert reponse.headers["location"] == "/login"
    assert ECHEC in client.get("/login").text


# --- Réponses de l'IdP hors contrat : refus sobre, jamais d'erreur 500 ---

# JSON valide, imbriqué au-delà de la limite de récursion du décodeur
IMBRIQUE = b"[" * 5000 + b"]" * 5000


def test_decouverte_imbriquee_refus_sobre(client, idp):
    idp.corps_bruts["decouverte"] = IMBRIQUE
    reponse = client.get("/auth/sso", follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    assert INDISPONIBLE in client.get("/login").text


@pytest.mark.parametrize("point", ["token", "jwks"])
def test_reponse_imbriquee_de_l_idp_refus_sobre(client, idp, point):
    url = demarrer(client)
    idp.corps_bruts[point] = IMBRIQUE
    reponse = revenir(client, idp.connexion_navigateur(url, "admin@exemple.fr"))
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    assert _appels(idp, point)[-1] == "hors_contrat"
    assert ECHEC in client.get("/login").text
    assert _sans_session(client)


@pytest.mark.parametrize("point", ["authorization_endpoint", "token_endpoint", "jwks_uri"])
@pytest.mark.parametrize("valeur", ["https://[::1/token", "pas-une-url", "ftp://idp.exemple.test/x",
                                    "https:///sans-hote"])
def test_decouverte_avec_un_point_d_acces_mal_forme_refus_sobre(client, idp, monkeypatch,
                                                                 point, valeur):
    """Point d'accès mal formé annoncé par la découverte : rejeté dès la
    découverte (« momentanément indisponible »), jamais une erreur 500 au
    retour de l'IdP."""
    decouverte = idp.decouverte()
    monkeypatch.setattr(idp, "decouverte", lambda: {**decouverte, point: valeur})
    reponse = client.get("/auth/sso", follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/login"
    assert INDISPONIBLE in client.get("/login").text


# --- Après la connexion : déconnexion, CSRF ---


def test_deconnexion_puis_rejeu_du_cookie_refuse(client, idp):
    connexion(client, idp, "admin@exemple.fr")
    copie = client.cookies.get("session")
    csrf = extraire_csrf(client.get("/").text)
    reponse = client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    assert reponse.headers["location"] == "/login"
    assert reponse.headers["clear-site-data"] == '"cache"'
    vole = _autre_navigateur()
    vole.cookies.set("session", copie or "")
    assert vole.get("/admin", follow_redirects=False).headers["location"] == "/login"


def test_sso_avec_une_session_valide_ne_relance_pas_de_flux(client, idp):
    """Une page tierce qui envoie le navigateur sur /auth/sso (navigation de
    premier niveau : le cookie SameSite=Lax part) ne provoque plus de
    reconnexion silencieuse : retour à l'accueil, aucun appel à l'IdP, même
    session (même jeton CSRF : les formulaires des autres onglets restent
    valides)."""
    connexion(client, idp, "admin@exemple.fr")
    jeton = extraire_csrf(client.get("/").text)
    appels = list(idp.appels)
    reponse = client.get("/auth/sso", follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/"
    assert idp.appels == appels
    assert extraire_csrf(client.get("/").text) == jeton


def test_reconnexion_revoque_la_session_precedente(client, idp):
    """Nouvelle session ouverte par le retour de l'IdP alors que la
    précédente est encore valide : la précédente est révoquée. Une copie de
    son cookie n'est plus acceptée, ni aussitôt ni après la déconnexion."""
    connexion(client, idp, "admin@exemple.fr")
    copie = client.cookies.get("session") or ""
    connecter(client, "admin@exemple.fr")  # retour de l'IdP, session 1 valide
    vole = _autre_navigateur()
    vole.cookies.set("session", copie)
    assert vole.get("/admin", follow_redirects=False).headers["location"] == "/login"
    csrf = extraire_csrf(client.get("/").text)
    client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
    vole = _autre_navigateur()
    vole.cookies.set("session", copie)
    assert vole.get("/admin", follow_redirects=False).headers["location"] == "/login"


def test_jeton_csrf_perime_apres_reconnexion(client, idp):
    connexion(client, idp, "visiteur@exemple.fr")
    jeton_onglet_1 = extraire_csrf(client.get("/").text)
    # 2e onglet : déconnexion puis nouvelle connexion (nouvelle session, donc
    # nouveau jeton ; l'onglet 1 garde l'ancien)
    client.post("/logout", data={"csrf_token": jeton_onglet_1}, follow_redirects=False)
    connexion(client, idp, "visiteur@exemple.fr")
    refus = client.post("/demande-modification", data={"csrf_token": jeton_onglet_1},
                        follow_redirects=False)
    assert refus.status_code == 403
    assert "Jeton CSRF invalide" in refus.text
    # Déconnexion depuis l'onglet resté ouvert : acceptée si même origine
    reponse = client.post("/logout", data={"csrf_token": jeton_onglet_1},
                          headers={"Sec-Fetch-Site": "same-origin"}, follow_redirects=False)
    assert reponse.headers["location"] == "/login"
    assert _sans_session(client)


def test_idp_simule_refuse_client_et_redirect_uri_inconnus():
    """Garde-fou du double : comme un IdP réel, il ne rappelle jamais une
    redirect URI non déclarée (sinon les tests ci-dessus seraient complaisants)."""
    simule = IdpSimule(ISSUER, "tcd", [REDIRECT_URI])
    simule.ajouter_compte("admin@exemple.fr")
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        GRIST_API_KEY="x", GRIST_DOC_ID="y", GRIST_SERVER_URL="https://grist.exemple.test",
        OIDC_ISSUER=ISSUER, OIDC_CLIENT_ID="tcd",
    )
    base = {"client_id": "tcd", "redirect_uri": REDIRECT_URI, "response_type": "code",
            "scope": "openid email", "code_challenge": "x" * 43,
            "code_challenge_method": "S256", "state": "s", "nonce": "n"}
    with pytest.raises(RefusAutorisation):
        simule.autoriser({**base, "redirect_uri": "https://pirate.exemple/cb"}, "admin@exemple.fr")
    with pytest.raises(RefusAutorisation):
        simule.autoriser({**base, "client_id": "autre"}, "admin@exemple.fr")
    sans_pkce = {k: v for k, v in base.items() if not k.startswith("code_challenge")}
    assert "error=invalid_request" in simule.autoriser(sans_pkce, "admin@exemple.fr")
    assert OidcService(settings).redirect_uri == REDIRECT_URI


# --- Script de vérification du SSO local (scripts/check_sso_keycloak.py) ---


def _reseau(client, idp: IdpSimule) -> httpx.Client:
    """Réseau vu par le script : l'IdP simulé, dont le point d'autorisation
    répond comme un IdP réel (page de connexion, ou page d'erreur pour un
    client ou une redirect URI non déclarés) ; toute autre adresse est
    l'application (TestClient)."""

    def gerer(requete: httpx.Request) -> httpx.Response:
        url = requete.url
        origine = f"{url.scheme}://{url.netloc.decode()}"
        if url.host != urlsplit(ISSUER).hostname:
            reponse = client.request(requete.method, url.raw_path.decode(),
                                     follow_redirects=False)
            return httpx.Response(reponse.status_code, headers=reponse.headers,
                                  content=reponse.content)
        if f"{origine}{url.path}" == idp.url("authorize"):
            try:
                idp.verifier_demande(dict(url.params))
            except RefusAutorisation as exc:
                return httpx.Response(400, text=str(exc))
            return httpx.Response(200, text='<form method="post"></form>')
        statut, corps = idp.reponse(requete.method, url.path, requete.content)
        return httpx.Response(statut, json=corps)

    return httpx.Client(transport=httpx.MockTransport(gerer))


def test_script_sso_local_conforme(client, idp, capsys):
    assert verifier(_reseau(client, idp), APP_PUBLIQUE, ISSUER, ISSUER, "tcd") == []
    sortie = capsys.readouterr().out
    assert "OK : émetteur" in sortie and "OK : Keycloak accepte la demande" in sortie


def test_script_sso_local_signale_les_ecarts(client, idp):
    # Émetteur attendu par l'application différent de celui de l'IdP
    ecarts = verifier(_reseau(client, idp), APP_PUBLIQUE, ISSUER,
                      "http://keycloak.localhost:8080/realms/fdr", "tcd")
    assert len(ecarts) == 1 and "émetteur annoncé" in ecarts[0]
    # Redirect URI de l'application non déclarée dans l'IdP
    idp.redirect_uris = ["http://localhost:8001/auth/callback"]
    ecarts = verifier(_reseau(client, idp), APP_PUBLIQUE, ISSUER, ISSUER, "tcd")
    assert len(ecarts) == 1 and "refuse la demande" in ecarts[0]
    # Adresse vérifiée différente de APP_PUBLIC_URL
    idp.redirect_uris = [REDIRECT_URI]
    ecarts = verifier(_reseau(client, idp), "http://localhost:8001", ISSUER, ISSUER, "tcd")
    assert any("redirect_uri" in e and "APP_PUBLIC_URL" in e for e in ecarts)
