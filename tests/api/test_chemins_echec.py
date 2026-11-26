"""Chemins d'échec par les routes (double Grist en panne ciblée).

- Écritures multi-tables sans transaction Grist : l'état atteint est
  journalisé avec une étiquette stable (RECORD_ORPHELIN, USAGE_MANQUANT,
  SOLUTION_NON_RATTACHEE) — voir AGENTS.md, « Pas de transactions Grist ».
- GristError (statut d'erreur, panne réseau) → 503 sobre : ni doc ID, ni URL
  Grist, ni clé API, ni trace, dans la réponse comme dans les journaux.
- Page d'accès refusé (GET /acces-refuse), 422 sobre sur un formulaire.

Données synthétiques uniquement (conftest.py).
"""

import logging
from copy import deepcopy

import pytest
import requests

from tests.conftest import FakeGristApi, connecter, extraire_csrf

# Valeurs factices de conftest.py qui ne doivent JAMAIS fuiter
SECRETS_FACTICES = ("doc-factice", "grist.exemple.test", "cle-factice-pour-tests")
TRACES = ("Traceback", "GristError", "requests.", "File \"")


class GristEnPanne(FakeGristApi):
    """Double Grist dont certaines opérations échouent, table par table.

    ``pannes`` : {(méthode, table): statut HTTP | exception à lever}.
    """

    def __init__(self, records=None):
        super().__init__(records)
        self.pannes: dict[tuple[str, str], int | Exception] = {}

    def _panne(self, methode: str, table_id: str):
        panne = self.pannes.get((methode, table_id))
        if isinstance(panne, Exception):
            raise panne
        return panne

    def list_records(self, table_id, **kwargs):
        statut = self._panne("list_records", table_id)
        if statut:
            self.calls.append(("list_records", table_id))
            return statut, {"error": "panne simulée"}
        return super().list_records(table_id, **kwargs)

    def add_records(self, table_id, records, **kwargs):
        statut = self._panne("add_records", table_id)
        if statut:
            self.calls.append(("add_records_refuse", table_id, deepcopy(records)))
            return statut, {"error": "panne simulée"}
        return super().add_records(table_id, records, **kwargs)

    def update_records(self, table_id, records, **kwargs):
        statut = self._panne("update_records", table_id)
        if statut:
            self.calls.append(("update_records_refuse", table_id, deepcopy(records)))
            return statut, {"error": "panne simulée"}
        return super().update_records(table_id, records, **kwargs)


@pytest.fixture
def fake_grist():
    """Remplace le double de conftest.py pour ce module (même interface)."""
    return GristEnPanne()


def _jeton(client) -> str:
    return extraire_csrf(client.get("/acces-refuse").text)


def _record(client, table: str, record_id: int) -> dict:
    return next(r for r in client.fake_grist.records[table] if r["id"] == record_id)


def _sans_fuite(texte: str) -> None:
    """Réponse : ni secret factice, ni trace, ni nom d'exception."""
    for interdit in SECRETS_FACTICES + TRACES:
        assert interdit not in texte, interdit


def _journal_sobre(texte: str) -> None:
    """Journal d'exploitation : le TYPE d'exception est permis (diagnostic),
    jamais le doc ID, l'URL Grist, la clé API ni une trace."""
    for interdit in (*SECRETS_FACTICES, "Traceback"):
        assert interdit not in texte, interdit


# --- Écritures multi-tables : état atteint journalisé ----------------------------


def test_record_orphelin_journalise_si_la_liaison_inverse_echoue(client, caplog):
    """Projet créé, mais la collectivité n'a pas pu être liée : CRITICAL
    RECORD_ORPHELIN, et l'utilisateur arrive tout de même sur son projet."""
    connecter(client, "editeur@exemple.fr")
    jeton = _jeton(client)
    client.fake_grist.pannes[("update_records", "BDD_Collectivites")] = 500
    with caplog.at_level(logging.CRITICAL, logger="app.services.projet_service"):
        reponse = client.post(
            "/projet/nouveau",
            data={"nom": "Projet Orphelin", "collectivite_id": "5", "action": "save",
                  "csrf_token": jeton},
            follow_redirects=False,
        )
    projet = next(p for p in client.fake_grist.records["BDD_Projets"]
                  if p["nom"] == "Projet Orphelin")
    assert reponse.status_code == 303
    assert reponse.headers["location"] == f"/projet/{projet['id']}?collectivite_id=5"
    assert projet["collectivites_porteuses"] == ["L", 5]
    assert _record(client, "BDD_Collectivites", 5)["projets"] == ["L", 10]  # non liée
    critiques = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert [r.getMessage() for r in critiques] == [
        f"RECORD_ORPHELIN projet={projet['id']} collectivite=5 liaison projets échouée "
        "(GristError)"
    ]
    _journal_sobre(caplog.text)


def test_usage_manquant_journalise_si_la_creation_de_l_usage_echoue(client, caplog):
    """Cas d'usage lié au projet, mais sa ligne d'usage n'a pas pu être créée :
    CRITICAL USAGE_MANQUANT ; la liaison reste (elle sera complétée à
    l'enregistrement du formulaire d'usage)."""
    connecter(client, "editeur@exemple.fr")
    jeton = _jeton(client)
    client.fake_grist.pannes[("add_records", "BDD_UsagesProjets")] = 503
    with caplog.at_level(logging.CRITICAL, logger="app.services.projet_service"):
        reponse = client.post(
            "/projet/10/cas-usage/nouveau",
            data={"collectivite_id": "5", "mode": "select", "cas_usage_ids": "21",
                  "csrf_token": jeton},
            follow_redirects=False,
        )
    assert reponse.status_code == 303
    assert reponse.headers["location"].startswith("/projet/10/usage/21?")
    assert _record(client, "BDD_CasUsages", 21)["projets"] == ["L", 10]
    usages = client.fake_grist.records["BDD_UsagesProjets"]
    assert not [u for u in usages if (u["projet"], u["cas_usage"]) == (10, 21)]
    assert "USAGE_MANQUANT projet=10 cas_usage=21 création échouée (GristError)" in caplog.text
    _journal_sobre(caplog.text)


def test_solution_non_rattachee_journalisee_puis_503_sobre(client, caplog):
    """La nouvelle solution est créée, puis l'écriture de l'usage échoue :
    CRITICAL SOLUTION_NON_RATTACHEE (id de la solution), erreur 503 sobre."""
    connecter(client, "editeur@exemple.fr")
    jeton = _jeton(client)
    client.fake_grist.pannes[("update_records", "BDD_UsagesProjets")] = 500
    with caplog.at_level(logging.INFO):
        reponse = client.post(
            "/projet/10/usage/20",
            data={"collectivite_id": "5", "avancement_niveau": "2",
                  "nouvelle_solution_nom": "Capteur Inédit", "csrf_token": jeton},
            follow_redirects=False,
        )
    solution = next(s for s in client.fake_grist.records["BDD_Solutions"]
                    if s["nom"] == "Capteur Inédit")
    assert reponse.status_code == 503
    assert "Service indisponible" in reponse.text
    assert (
        f"SOLUTION_NON_RATTACHEE solution={solution['id']} projet=10 cas_usage=20 "
        "écriture de l'usage échouée (GristError)"
    ) in caplog.text
    assert _record(client, "BDD_UsagesProjets", 100)["solutions"] == ["L", 90]  # inchangé
    _sans_fuite(reponse.text)
    _journal_sobre(caplog.text)


# --- GristError → 503 sobre ---------------------------------------------------------

PANNES = {
    "erreur_serveur": 500,
    "passerelle": 502,
    "cle_refusee": 401,
    "droits": 403,
    "connexion_impossible": requests.ConnectionError(
        "HTTPSConnectionPool(host='grist.exemple.test'): /api/docs/doc-factice/tables"
    ),
    "delai_depasse": requests.ReadTimeout("grist.exemple.test doc-factice"),
}


@pytest.mark.parametrize("panne", PANNES)
def test_echec_d_ecriture_503_page_sobre(client, caplog, panne):
    caplog.set_level(logging.INFO)  # tout le journal est contrôlé
    connecter(client, "editeur@exemple.fr")
    jeton = _jeton(client)
    client.fake_grist.pannes[("update_records", "BDD_Projets")] = PANNES[panne]
    reponse = client.post(
        "/projet/10",
        data={"nom": "Projet Lampadaires", "collectivite_id": "5", "csrf_token": jeton},
        follow_redirects=False,
    )
    assert reponse.status_code == 503
    assert "text/html" in reponse.headers["content-type"]
    assert "Le service de données est momentanément indisponible" in reponse.text
    assert "Erreur Grist remontée à l'utilisateur" in caplog.text
    _sans_fuite(reponse.text)
    _journal_sobre(caplog.text)


@pytest.mark.parametrize("panne", PANNES)
def test_echec_de_lecture_api_503_json_sobre(client, caplog, panne):
    caplog.set_level(logging.INFO)
    connecter(client, "editeur@exemple.fr")
    client.fake_grist.pannes[("list_records", "BDD_Collectivites")] = PANNES[panne]
    reponse = client.get("/api/cartographie/donnees")
    assert reponse.status_code == 503
    assert reponse.json() == {
        "error": "Service de données momentanément indisponible",
        "detail": "Service de données momentanément indisponible",
    }
    _sans_fuite(reponse.text)
    _journal_sobre(caplog.text)


# --- Page d'accès refusé ----------------------------------------------------------


def test_acces_refuse_anonyme_page_d_attente(client):
    reponse = client.get("/acces-refuse")
    assert reponse.status_code == 200
    assert "Demande en attente" in reponse.text
    assert 'action="/logout"' in reponse.text
    extraire_csrf(reponse.text)  # déconnexion en POST, jeton présent


def test_acces_refuse_compte_en_attente(client):
    connecter(client, "attente@exemple.fr")
    reponse = client.get("/acces-refuse")
    assert reponse.status_code == 200
    assert "Demande en attente" in reponse.text
    assert "en cours de validation par un administrateur" in reponse.text
    assert "attente@exemple.fr" not in reponse.text


def test_acces_refuse_compte_valide_message_generique(client):
    connecter(client, "visiteur@exemple.fr")
    reponse = client.get("/acces-refuse")
    assert reponse.status_code == 200
    assert "Accès refusé" in reponse.text
    assert "Demande en attente" not in reponse.text


def test_compte_en_attente_renvoye_vers_acces_refuse(client):
    connecter(client, "attente@exemple.fr")
    for url in ("/", "/cartographie", "/contribution", "/admin"):
        reponse = client.get(url, follow_redirects=False)
        assert reponse.headers["location"] == "/acces-refuse", url
    page = client.get("/")
    assert page.status_code == 200 and "Demande en attente" in page.text


# --- 422 sobre sur un formulaire -----------------------------------------------------


@pytest.mark.parametrize(
    ("url", "corps"),
    [
        ("/projet/10", {"nom": "Projet", "collectivite_id": "zzqx"}),
        ("/projet/10/usage/20", {"avancement_niveau": "zzqx"}),
        ("/projet/10/cas-usage/nouveau", {"mode": "select", "cas_usage_ids": "zzqx"}),
    ],
)
def test_formulaire_invalide_422_sobre(client, caplog, url, corps):
    caplog.set_level(logging.INFO)
    connecter(client, "editeur@exemple.fr")
    jeton = _jeton(client)
    client.fake_grist.calls.clear()
    reponse = client.post(url, data={**corps, "csrf_token": jeton}, follow_redirects=False)
    assert reponse.status_code == 422
    assert "Requête invalide" in reponse.text
    # Ni la valeur saisie ni le nom du champ, dans la page comme dans le journal
    for interdit in ("zzqx", "collectivite_id", "avancement_niveau", "cas_usage_ids",
                     "int_parsing"):
        assert interdit not in reponse.text, interdit
        assert interdit not in caplog.text, interdit
    assert "Requête invalide (422) : POST" in caplog.text
    # Rejet avant le traitement : seules les lectures du contrôle d'accès
    assert not [c for c in client.fake_grist.calls if c[0] != "list_records"]
