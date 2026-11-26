"""Matrices de sécurité GÉNÉRÉES depuis les routes de l'application.

Chaque route POST de ``app.routes`` doit figurer dans les tables ci-dessous
(un test échoue sinon) : une nouvelle route ne peut pas échapper aux contrôles.

- CSRF : sans jeton, ou avec un jeton falsifié → 403, sans aucune écriture
  dans le double Grist ; contre-épreuve : avec le vrai jeton, pas de 403.
- Anti-IDOR : un Éditeur qui vise le projet d'une autre collectivité (ou un
  projet inexistant) reçoit 404, sans aucune écriture.
- Rôles : anonyme, « En attente », droit inconnu, « Lecteur », « Visiteur »
  (hérité), « Extention » (sic, valeur Grist), « Editeur », « Administrateur »,
  sur toutes les routes GET et POST.
- Taille : tout corps au-delà de la limite → 413 avant tout contrôle d'accès.

Données synthétiques uniquement (conftest.py + trois comptes ajoutés ici).
"""

import logging
import re
from copy import deepcopy

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import dependencies
from app.main import app
from tests.conftest import connecter, extraire_csrf


def _routes(methode: str) -> list[str]:
    return sorted(
        {r.path for r in app.routes if isinstance(r, APIRoute) and methode in r.methods}
    )


ROUTES_POST = _routes("POST")
ROUTES_GET = _routes("GET")

# --- Comptes (synthétiques) ---------------------------------------------------------

COMPTES_SUPPLEMENTAIRES = [
    {"id": 7, "email": "lecteur@exemple.fr", "droits": "Lecteur", "prenom": "Luc",
     "nom": "Lecteur", "organisation": "", "collectivite": 5},
    {"id": 8, "email": "extention@exemple.fr", "droits": "Extention", "prenom": "Xavier",
     "nom": "Extention", "organisation": "", "collectivite": 5},
    # Valeur inconnue : ramenée à « En attente » à la lecture
    {"id": 9, "email": "inconnu@exemple.fr", "droits": "Superviseur", "prenom": "Ines",
     "nom": "Inconnue", "organisation": "", "collectivite": 5},
]

ROLES = {
    "anonyme": None,
    "en_attente": "attente@exemple.fr",
    "droit_inconnu": "inconnu@exemple.fr",
    "lecteur": "lecteur@exemple.fr",
    "visiteur_herite": "visiteur@exemple.fr",
    "extention": "extention@exemple.fr",
    "editeur": "editeur@exemple.fr",
    "administrateur": "admin@exemple.fr",
}
SANS_ACCES = ("anonyme", "en_attente", "droit_inconnu")
LECTURE_SEULE = ("lecteur", "visiteur_herite", "extention")

# --- Routes POST : URL dans le périmètre, corps valide, compte ----------------------

URL_POST = {
    "/admin/utilisateur/{user_id}": "/admin/utilisateur/4",
    "/collectivite/{record_id}": "/collectivite/5",
    "/projet/{record_id}": "/projet/10",
    "/projet/{projet_id}/cas-usage/nouveau": "/projet/10/cas-usage/nouveau",
    "/projet/{projet_id}/usage/{cas_id}": "/projet/10/usage/20",
    "/projet/{projet_id}/usage/{cas_id}/retirer": "/projet/10/usage/20/retirer",
    "/projet/{projet_id}/partenaire/nouveau": "/projet/10/partenaire/nouveau",
    "/projet/{projet_id}/programme/nouveau": "/projet/10/programme/nouveau",
    "/projet/{projet_id}/document/nouveau": "/projet/10/document/nouveau",
}

CORPS_POST: dict[str, dict] = {
    "/inscription": {"prenom": "Ines", "nom": "Inscrite", "email": "ines@exemple.fr",
                     "organisation": "", "collectivite": "0"},
    "/demande-modification": {},
    "/logout": {},
    "/admin/utilisateur/{user_id}": {"droits": "Lecteur", "collectivite": "0"},
    "/collectivite/nouveau": {"nom": "Commune Nouvelle", "siren": "", "statut": "",
                              "couverture": "", "departement": "0", "site_web": "",
                              "adresse": ""},
    "/collectivite/{record_id}": {"nom": "Ville Exemple", "siren": "123456789",
                                  "statut": "EPCI", "couverture": "Communale",
                                  "departement": "1", "site_web": "", "adresse": ""},
    "/projet/nouveau": {"nom": "Projet Neuf", "collectivite_id": "5", "action": "save"},
    "/projet/{record_id}": {"nom": "Projet Lampadaires", "collectivite_id": "5"},
    "/projet/{projet_id}/cas-usage/nouveau": {"collectivite_id": "5", "mode": "select",
                                              "cas_usage_ids": "21"},
    "/projet/{projet_id}/usage/{cas_id}": {"collectivite_id": "5", "avancement_niveau": "2"},
    "/projet/{projet_id}/usage/{cas_id}/retirer": {"collectivite_id": "5"},
    "/projet/{projet_id}/partenaire/nouveau": {"collectivite_id": "5",
                                               "partenaire_existant_id": "31"},
    "/projet/{projet_id}/programme/nouveau": {"collectivite_id": "5",
                                              "programme_existant_id": "40"},
    "/projet/{projet_id}/document/nouveau": {"collectivite_id": "5", "titre": "Rapport",
                                             "lien": "", "type": ""},
}

# Compte qui a le droit d'appeler la route (None : route anonyme)
COMPTE_POST = {
    "/inscription": None,
    "/demande-modification": "lecteur@exemple.fr",
    "/logout": "editeur@exemple.fr",
    "/admin/utilisateur/{user_id}": "admin@exemple.fr",
}
# Niveau d'accès exigé par chaque route POST
NIVEAU_POST = {
    "/inscription": "public",
    "/demande-modification": "auth",
    "/logout": "public",
    "/admin/utilisateur/{user_id}": "admin",
}


def _niveau(route: str) -> str:
    return NIVEAU_POST.get(route, "editeur")


def _url(route: str) -> str:
    return URL_POST.get(route, route)


@pytest.fixture
def client_roles(client):
    client.fake_grist.records["BDD_Utilisateurs"].extend(deepcopy(COMPTES_SUPPLEMENTAIRES))
    return client


def _preparer(client: TestClient, monkeypatch, tmp_path, route: str) -> str:
    """Contexte de la route (inscription ouverte, session) ; renvoie le jeton
    CSRF de la session."""
    if route == "/inscription":
        monkeypatch.setenv("INSCRIPTION_OUVERTE", "true")
    dependencies.get_settings.cache_clear()
    compte = COMPTE_POST.get(route, "editeur@exemple.fr")
    if compte:
        connecter(client, compte)
    return _jeton(client)


def _jeton(client: TestClient) -> str:
    """Jeton CSRF de la session (la page d'accès refusé est publique et porte
    le formulaire de déconnexion, quel que soit le rôle)."""
    return extraire_csrf(client.get("/acces-refuse").text)


def _ecritures(client: TestClient) -> list[tuple]:
    return [c for c in client.fake_grist.calls if c[0] in ("add_records", "update_records")]


# --- Complétude : toute route est classée -----------------------------------------


def test_toutes_les_routes_post_sont_dans_la_matrice():
    assert ROUTES_POST, "aucune route POST trouvée"
    assert set(ROUTES_POST) == set(CORPS_POST)
    assert set(URL_POST) <= set(ROUTES_POST)


# --- CSRF ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES_POST)
def test_post_sans_jeton_csrf_refuse_sans_ecriture(client_roles, monkeypatch, tmp_path, route):
    jeton = _preparer(client_roles, monkeypatch, tmp_path, route)
    assert jeton  # la session a un jeton : c'est son ABSENCE qui est refusée
    client_roles.fake_grist.calls.clear()
    reponse = client_roles.post(_url(route), data=CORPS_POST[route], follow_redirects=False)
    assert reponse.status_code == 403
    assert "Jeton CSRF invalide" in reponse.text
    assert _ecritures(client_roles) == []


FALSIFICATIONS = {
    "inventé": lambda vrai, autre: "jeton-falsifie",
    "non_ascii": lambda vrai, autre: "jeton-é-falsifié",
    "tronqué": lambda vrai, autre: vrai[:-1],
    "modifié": lambda vrai, autre: vrai[:-1] + ("A" if vrai[-1] != "A" else "B"),
    "autre_session": lambda vrai, autre: autre,
}


@pytest.mark.parametrize("falsification", FALSIFICATIONS)
@pytest.mark.parametrize("route", ROUTES_POST)
def test_post_jeton_csrf_falsifie_refuse_sans_ecriture(
    client_roles, monkeypatch, tmp_path, route, falsification
):
    jeton = _preparer(client_roles, monkeypatch, tmp_path, route)
    # Jeton valide… d'une autre session (autre navigateur)
    autre = _jeton(TestClient(app))
    assert autre != jeton
    faux = FALSIFICATIONS[falsification](jeton, autre)
    client_roles.fake_grist.calls.clear()
    reponse = client_roles.post(
        _url(route), data={**CORPS_POST[route], "csrf_token": faux}, follow_redirects=False
    )
    assert reponse.status_code == 403
    assert _ecritures(client_roles) == []


@pytest.mark.parametrize("route", ROUTES_POST)
def test_contre_epreuve_jeton_valide_accepte(client_roles, monkeypatch, tmp_path, route):
    """Le 403 ci-dessus vient bien du jeton : le même appel, avec le vrai jeton,
    passe le contrôle CSRF (redirection après traitement)."""
    jeton = _preparer(client_roles, monkeypatch, tmp_path, route)
    reponse = client_roles.post(
        _url(route), data={**CORPS_POST[route], "csrf_token": jeton}, follow_redirects=False
    )
    assert reponse.status_code == 303, (route, reponse.status_code)


# --- Anti-IDOR en écriture ------------------------------------------------------------

# Le projet 11 appartient à la collectivité 6 (hors du périmètre de l'Éditeur,
# rattaché à la 5) ; le cas d'usage 22 lui est lié.
ATTAQUES_IDOR_PROJET = [
    ("/projet/{record_id}", {"nom": "Piratage"}),
    ("/projet/{projet_id}/cas-usage/nouveau", {"mode": "select", "cas_usage_ids": "21"}),
    ("/projet/{projet_id}/cas-usage/nouveau", {"mode": "create", "nouveau_nom": "Cas Pirate",
                                               "nouveau_theme": "Gestion de l'eau"}),
    ("/projet/{projet_id}/usage/{cas_id}", {"nom": "Pirate", "avancement_niveau": "5",
                                            "solutions": "90",
                                            "nouvelle_solution_nom": "Solution Pirate"}),
    ("/projet/{projet_id}/usage/{cas_id}/retirer", {}),
    ("/projet/{projet_id}/partenaire/nouveau", {"partenaire_existant_id": "31"}),
    ("/projet/{projet_id}/partenaire/nouveau", {"nom": "Partenaire Pirate", "roles": "",
                                                "url": ""}),
    ("/projet/{projet_id}/programme/nouveau", {"programme_existant_id": "40"}),
    ("/projet/{projet_id}/programme/nouveau", {"nom": "Programme Pirate", "info_web": "",
                                               "echelle": ""}),
    ("/projet/{projet_id}/document/nouveau", {"titre": "Document Pirate", "lien": "",
                                              "type": ""}),
]


def test_idor_couvre_toutes_les_routes_post_d_un_projet():
    routes_projet = {r for r in ROUTES_POST if re.match(r"^/projet/\{(projet_id|record_id)\}", r)}
    assert routes_projet == {route for route, _ in ATTAQUES_IDOR_PROJET}


@pytest.mark.parametrize("projet_cible", [11, 999], ids=["projet_d_autrui", "inexistant"])
@pytest.mark.parametrize(
    ("route", "corps"), ATTAQUES_IDOR_PROJET,
    ids=[f"{r}:{'+'.join(sorted(c)) or 'vide'}" for r, c in ATTAQUES_IDOR_PROJET],
)
def test_idor_post_sur_le_projet_d_autrui_404_sans_ecriture(
    client, caplog, route, corps, projet_cible
):
    connecter(client, "editeur@exemple.fr")
    jeton = _jeton(client)
    avant = deepcopy(client.fake_grist.records)
    client.fake_grist.calls.clear()
    url = route.format(projet_id=projet_cible, record_id=projet_cible, cas_id=22)
    reponse = client.post(
        url, data={"collectivite_id": "6", **corps, "csrf_token": jeton},
        follow_redirects=False,
    )
    assert reponse.status_code == 404
    assert "Page introuvable" in reponse.text
    assert _ecritures(client) == []
    assert client.fake_grist.records == avant
    if projet_cible == 11:  # projet existant : tentative signalée côté serveur
        assert "TENTATIVE_IDOR projet=11" in caplog.text
    # Jamais d'email en clair dans les journaux : l'id du compte suffit
    assert not any("@" in r.getMessage() for r in caplog.records
                   if "TENTATIVE_IDOR" in r.getMessage())


@pytest.mark.parametrize("url", ["/collectivite/6", "/projet/11"])
def test_idor_get_journalise_l_id_du_compte_jamais_l_email(client, caplog, url):
    connecter(client, "editeur@exemple.fr")
    with caplog.at_level(logging.WARNING):
        reponse = client.get(url, follow_redirects=False)
    assert reponse.status_code == 404
    alertes = [r.getMessage() for r in caplog.records if "TENTATIVE_IDOR" in r.getMessage()]
    assert alertes and alertes[0].endswith("par utilisateur=2")
    assert not any("@" in r.getMessage() for r in caplog.records)
    assert "editeur@exemple.fr" not in caplog.text


@pytest.mark.parametrize(
    ("url", "corps"),
    [
        ("/collectivite/6", CORPS_POST["/collectivite/{record_id}"]),
        ("/collectivite/999", CORPS_POST["/collectivite/{record_id}"]),
        ("/projet/nouveau", {"nom": "Projet Pirate", "collectivite_id": "6"}),
        ("/projet/nouveau", {"nom": "Projet Orphelin", "collectivite_id": "0"}),
    ],
)
def test_idor_post_sur_une_collectivite_d_autrui_404_sans_ecriture(client, url, corps):
    connecter(client, "editeur@exemple.fr")
    jeton = _jeton(client)
    avant = deepcopy(client.fake_grist.records)
    client.fake_grist.calls.clear()
    reponse = client.post(url, data={**corps, "csrf_token": jeton}, follow_redirects=False)
    assert reponse.status_code == 404
    assert _ecritures(client) == []
    assert client.fake_grist.records == avant


# --- Matrice rôle × route ---------------------------------------------------------------

# GET : URL dans le périmètre de l'Éditeur (collectivité 5, projet 10) et niveau
ROUTES_GET_CLASSEES = {
    "/": ("auth", "/"),
    "/cartographie": ("auth", "/cartographie"),
    "/api/cartographie/donnees": ("api", "/api/cartographie/donnees"),
    "/contribution": ("editeur", "/contribution"),
    "/collectivite/nouveau": ("editeur", "/collectivite/nouveau"),
    "/collectivite/{record_id}": ("editeur", "/collectivite/5"),
    "/projet/nouveau": ("editeur", "/projet/nouveau?collectivite_id=5"),
    "/projet/{record_id}": ("editeur", "/projet/10"),
    "/projet/{projet_id}/cas-usage/nouveau": ("editeur", "/projet/10/cas-usage/nouveau"),
    "/projet/{projet_id}/usage/{cas_id}": ("editeur", "/projet/10/usage/20"),
    "/projet/{projet_id}/partenaire/nouveau": ("editeur", "/projet/10/partenaire/nouveau"),
    "/projet/{projet_id}/programme/nouveau": ("editeur", "/projet/10/programme/nouveau"),
    "/projet/{projet_id}/document/nouveau": ("editeur", "/projet/10/document/nouveau"),
    "/admin": ("admin", "/admin"),
}
# Routes publiques : contrôlées par leurs propres tests (connexion, SSO,
# inscription fermée, supervision, page d'accès refusé)
ROUTES_GET_PUBLIQUES = {
    "/health", "/login", "/auth/sso", "/auth/callback", "/inscription", "/logout",
    "/acces-refuse", "/favicon.ico",
}
# Succès propre à un rôle (sinon 200)
SUCCES_PARTICULIER = {("/contribution", "editeur"): (303, "/collectivite/5")}


def _attendu(niveau: str, role: str) -> tuple[int, str | None]:
    """(statut, redirection) attendus pour ce niveau d'accès et ce rôle."""
    if niveau == "api":
        return (401, None) if role in SANS_ACCES else (200, None)
    if role == "anonyme":
        return 303, "/login"
    if role in SANS_ACCES:
        return 303, "/acces-refuse"
    rang = {"lecteur": 1, "visiteur_herite": 1, "extention": 1, "editeur": 2,
            "administrateur": 3}[role]
    exige = {"auth": 1, "editeur": 2, "admin": 3}[niveau]
    return (200, None) if rang >= exige else (303, "/")


def test_toutes_les_routes_get_sont_classees():
    assert set(ROUTES_GET) == set(ROUTES_GET_CLASSEES) | ROUTES_GET_PUBLIQUES


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("route", sorted(ROUTES_GET_CLASSEES))
def test_matrice_roles_routes_get(client_roles, route, role):
    if ROLES[role]:
        connecter(client_roles, ROLES[role])
    niveau, url = ROUTES_GET_CLASSEES[route]
    statut, redirection = SUCCES_PARTICULIER.get((route, role), _attendu(niveau, role))
    reponse = client_roles.get(url, follow_redirects=False)
    assert reponse.status_code == statut, (route, role)
    if redirection is not None:
        assert reponse.headers["location"] == redirection
    if niveau == "api" and statut == 401:
        assert reponse.json() == {"error": "Non autorisé"}


# Rôles insuffisants pour chaque route POST protégée (les rôles autorisés sont
# couverts par la contre-épreuve CSRF)
REFUS_POST = [
    (route, role)
    for route in ROUTES_POST if _niveau(route) in ("editeur", "admin")
    for role in ROLES if _attendu(_niveau(route), role)[0] != 200
]


@pytest.mark.parametrize(("route", "role"), REFUS_POST)
def test_matrice_roles_routes_post_sans_ecriture(client_roles, route, role):
    """Un rôle insuffisant est renvoyé AVANT tout traitement, même muni d'un
    jeton CSRF valide : aucune écriture."""
    statut, redirection = _attendu(_niveau(route), role)
    if ROLES[role]:
        connecter(client_roles, ROLES[role])
    jeton = _jeton(client_roles)
    client_roles.fake_grist.calls.clear()
    reponse = client_roles.post(
        _url(route), data={**CORPS_POST[route], "csrf_token": jeton}, follow_redirects=False
    )
    assert (reponse.status_code, reponse.headers.get("location")) == (statut, redirection)
    assert _ecritures(client_roles) == []


# Demande d'élévation : seul un Lecteur (ou « Visiteur » hérité) passe en Extention
ELEVATION = {
    "anonyme": ("/login", None),
    "en_attente": ("/acces-refuse", None),
    "droit_inconnu": ("/acces-refuse", None),
    "lecteur": ("/", 7),
    "visiteur_herite": ("/", 3),
    "extention": ("/", None),
    "editeur": ("/", None),
    "administrateur": ("/", None),
}


@pytest.mark.parametrize("role", ROLES)
def test_matrice_demande_de_modification(client_roles, role):
    if ROLES[role]:
        connecter(client_roles, ROLES[role])
    jeton = _jeton(client_roles)
    client_roles.fake_grist.calls.clear()
    reponse = client_roles.post(
        "/demande-modification", data={"csrf_token": jeton}, follow_redirects=False
    )
    redirection, compte_eleve = ELEVATION[role]
    assert reponse.status_code == 303
    assert reponse.headers["location"] == redirection
    ecritures = _ecritures(client_roles)
    if compte_eleve is None:
        assert ecritures == []
    else:
        # « Extention » (sic) : valeur de données Grist, écrite telle quelle
        assert ecritures == [
            ("update_records", "BDD_Utilisateurs",
             [{"id": compte_eleve, "droits": "Extention"}])
        ]


@pytest.mark.parametrize("role", [r for r in ROLES if r != "anonyme"])
def test_deconnexion_post_pour_tous_les_roles(client_roles, role):
    connecter(client_roles, ROLES[role] or "")
    jeton = _jeton(client_roles)
    reponse = client_roles.post("/logout", data={"csrf_token": jeton}, follow_redirects=False)
    assert (reponse.status_code, reponse.headers["location"]) == (303, "/login")
    suite = client_roles.get("/", follow_redirects=False)
    assert suite.headers["location"] == "/login"


# --- Taille des corps -------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES_POST)
def test_corps_trop_volumineux_413_sur_toute_route_post(client, route):
    """Refus AVANT tout contrôle d'accès ou de jeton, même pour un anonyme
    (route fermée comprise) : rien n'est lu ni écrit."""
    limite = dependencies.get_settings().MAX_REQUEST_BYTES
    client.fake_grist.calls.clear()
    reponse = client.post(
        _url(route), content=b"a" * (limite + 1),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert reponse.status_code == 413
    assert "Requête trop volumineuse" in reponse.text
    assert client.fake_grist.calls == []
