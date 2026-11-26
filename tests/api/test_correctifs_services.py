"""Correctifs de l'audit — services métier et contrôles de données (routes).

- /projet/nouveau : pas de projet orphelin créé par un non-administrateur ;
- création d'un cas d'usage homonyme : liaison de l'existant, pas de doublon ;
- valeurs initiales d'un usage : historique v1 seulement si le projet n'a
  jamais eu de ligne d'usage ; sinon la dernière saisie (ligne orpheline) ;
- références inexistantes ignorées à l'écriture (projet, usage) ;
- géocodage à l'écriture de la fiche collectivité (décision sur la fiche
  relue dans Grist), et sur la carte pour toute collectivité sans
  coordonnées stockées.

Données synthétiques uniquement (voir conftest.py).
"""

import logging
from collections.abc import Callable
from functools import lru_cache
from typing import Any

import httpx

from app import dependencies
from app.repositories.base import extract_values
from app.repositories.types import (
    TABLE_CAS_USAGES,
    TABLE_COLLECTIVITES,
    TABLE_PROJETS,
    TABLE_USAGES_PROJETS,
)
from app.services.geocode_client import GeocodeClient
from tests.conftest import connecter, extraire_csrf

# ============================================================
# Outils
# ============================================================


def _feature(lat: float, lng: float, dep: str = "33") -> dict:
    return {
        "geometry": {"type": "Point", "coordinates": [lng, lat]},
        "properties": {"context": f"{dep}, Département, Région", "citycode": f"{dep}063"},
    }


def _geocodeur(repondre: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
    """Installe un client de géocodage simulé pour ce test (la fixture
    _geocodage_hors_ligne du conftest rétablit la fabrique d'origine) et
    renvoie la liste des requêtes reçues. À appeler avant la première requête
    qui construit les services."""
    recues: list[httpx.Request] = []

    def gerer(requete: httpx.Request) -> httpx.Response:
        recues.append(requete)
        return repondre(requete)

    transport = httpx.MockTransport(gerer)
    dependencies.get_geocode_client = lru_cache(  # type: ignore[assignment]
        lambda: GeocodeClient(transport=transport)
    )
    return recues


def _trouve(lat: float, lng: float, dep: str = "33"):
    return lambda requete: httpx.Response(200, json={"features": [_feature(lat, lng, dep)]})


def _en_panne(requete: httpx.Request) -> httpx.Response:
    return httpx.Response(503, text="indisponible")


def _record(fake, table: str, record_id: int) -> Any:
    return next(r for r in fake.records[table] if r["id"] == record_id)


def _usage(fake, projet_id: int, cas_id: int) -> Any:
    return next(
        (u for u in fake.records[TABLE_USAGES_PROJETS]
         if u["projet"] == projet_id and u["cas_usage"] == cas_id),
        None,
    )


# ============================================================
# 1. /projet/nouveau : pas de projet orphelin hors administrateurs
# ============================================================


def _poster_projet(client, csrf: str, collectivite_id: str, nom: str = "Projet Orphelin"):
    return client.post(
        "/projet/nouveau",
        data={"nom": nom, "collectivite_id": collectivite_id, "action": "save",
              "csrf_token": csrf},
        follow_redirects=False,
    )


def test_editeur_ne_peut_pas_ouvrir_la_creation_sans_collectivite(client):
    connecter(client, "editeur@exemple.fr")
    assert client.get("/projet/nouveau").status_code == 404
    assert client.get("/projet/nouveau?collectivite_id=0").status_code == 404
    assert client.get("/projet/nouveau?collectivite_id=5").status_code == 200


def test_editeur_ne_cree_pas_de_projet_orphelin(client):
    connecter(client, "editeur@exemple.fr")
    csrf = extraire_csrf(client.get("/projet/nouveau?collectivite_id=5").text)
    avant = len(client.fake_grist.records[TABLE_PROJETS])
    assert _poster_projet(client, csrf, "0").status_code == 404
    assert len(client.fake_grist.records[TABLE_PROJETS]) == avant


def test_editeur_sans_collectivite_rattachee_ne_cree_pas_de_projet_orphelin(client):
    """Faille d'origine : un compte sans collectivité (0) passait le contrôle
    de périmètre avec collectivite_id=0."""
    _record(client.fake_grist, "BDD_Utilisateurs", 2)["collectivite"] = 0
    connecter(client, "editeur@exemple.fr")
    csrf = extraire_csrf(client.get("/collectivite/nouveau").text)
    avant = len(client.fake_grist.records[TABLE_PROJETS])
    assert client.get("/projet/nouveau?collectivite_id=0").status_code == 404
    assert _poster_projet(client, csrf, "0").status_code == 404
    assert len(client.fake_grist.records[TABLE_PROJETS]) == avant


def test_administrateur_garde_la_creation_sans_collectivite(client):
    connecter(client, "admin@exemple.fr")
    page = client.get("/projet/nouveau")
    assert page.status_code == 200
    reponse = _poster_projet(client, extraire_csrf(page.text), "0", nom="Projet National")
    assert reponse.status_code == 303
    cree = next(r for r in client.fake_grist.records[TABLE_PROJETS]
                if r.get("nom") == "Projet National")
    assert "collectivites_porteuses" not in cree


def test_collectivite_cible_inexistante_404(client):
    connecter(client, "admin@exemple.fr")
    assert client.get("/projet/nouveau?collectivite_id=999").status_code == 404
    csrf = extraire_csrf(client.get("/projet/nouveau").text)
    avant = len(client.fake_grist.records[TABLE_PROJETS])
    assert _poster_projet(client, csrf, "999").status_code == 404
    assert len(client.fake_grist.records[TABLE_PROJETS]) == avant


# ============================================================
# 2. Cas d'usage homonyme : lié, jamais dupliqué
# ============================================================


def _creer_cas(client, nom: str, theme: str = "Autre thème"):
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5")
    return client.post(
        "/projet/10/cas-usage/nouveau",
        data={"mode": "create", "nouveau_nom": nom, "nouveau_theme": theme,
              "collectivite_id": "5", "action": "retour",
              "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )


def test_cas_homonyme_lie_au_lieu_d_etre_cree(client):
    connecter(client, "editeur@exemple.fr")
    fake = client.fake_grist
    avant = len(fake.records[TABLE_CAS_USAGES])
    reponse = _creer_cas(client, "  CAPTEURS de   Remplissage ")
    assert len(fake.records[TABLE_CAS_USAGES]) == avant  # aucun doublon
    cas21 = _record(fake, TABLE_CAS_USAGES, 21)
    assert cas21["projets"] == ["L", 10]
    assert cas21["nom"] == "Capteurs de remplissage"  # nom et thème conservés
    assert cas21["theme"] == ["L", "Gestion des déchets"]
    assert _usage(fake, 10, 21) is not None
    # Le formulaire du cas existant s'ouvre, comme pour un cas créé
    assert reponse.headers["location"].startswith("/projet/10/usage/21?")


def test_cas_homonyme_aux_accents_pres_deja_lie(client):
    connecter(client, "editeur@exemple.fr")
    fake = client.fake_grist
    avant = len(fake.records[TABLE_CAS_USAGES])
    reponse = _creer_cas(client, "eclairage INTELLIGENT")
    assert len(fake.records[TABLE_CAS_USAGES]) == avant
    assert _record(fake, TABLE_CAS_USAGES, 20)["projets"] == ["L", 10]  # pas de double lien
    lignes = [u for u in fake.records[TABLE_USAGES_PROJETS]
              if u["projet"] == 10 and u["cas_usage"] == 20]
    assert len(lignes) == 1  # usage existant conservé, pas recréé
    assert reponse.headers["location"].startswith("/projet/10/usage/20?")


def test_nom_nouveau_cree_toujours_un_cas(client):
    connecter(client, "editeur@exemple.fr")
    fake = client.fake_grist
    avant = len(fake.records[TABLE_CAS_USAGES])
    _creer_cas(client, "Capteurs de remplissage enterrés")
    assert len(fake.records[TABLE_CAS_USAGES]) == avant + 1


def test_cas_homonyme_sans_theme_recoit_le_theme_saisi(client):
    """Régression corrigée : un cas SANS thème (invisible dans la sélection
    par thème) recréé par son nom avec un thème est lié ET reçoit ce thème —
    il redevient sélectionnable et le projet reçoit ce thème."""
    fake = client.fake_grist
    fake.records[TABLE_CAS_USAGES].append(
        {"id": 25, "nom": "Comptage des fluides", "theme": ["L"], "projets": ["L"]}
    )
    connecter(client, "admin@exemple.fr")
    avant = len(fake.records[TABLE_CAS_USAGES])
    reponse = _creer_cas(client, "comptage des FLUIDES", theme="Gestion de l'eau")
    assert len(fake.records[TABLE_CAS_USAGES]) == avant  # aucun cas créé
    cas25 = _record(fake, TABLE_CAS_USAGES, 25)
    assert extract_values(cas25["theme"]) == ["Gestion de l'eau"]
    assert cas25["projets"] == ["L", 10]
    assert _usage(fake, 10, 25) is not None
    assert reponse.headers["location"].startswith("/projet/10/usage/25?")
    # De nouveau sélectionnable depuis un autre projet
    page = client.get("/projet/11/cas-usage/nouveau?collectivite_id=6").text
    assert 'value="25"' in page


def test_cas_homonyme_avec_theme_garde_le_sien(client):
    connecter(client, "editeur@exemple.fr")
    fake = client.fake_grist
    _creer_cas(client, "Capteurs de remplissage", theme="Gestion de l'eau")
    assert _record(fake, TABLE_CAS_USAGES, 21)["theme"] == ["L", "Gestion des déchets"]
    assert not [c for c in fake.calls
                if c[0] == "update_records" and c[1] == TABLE_CAS_USAGES
                and "theme" in c[2][0]]


# ============================================================
# 3. Valeurs initiales : retrait du dernier cas, puis ajout d'un nouveau
# ============================================================


def _retirer(client, projet_id: int = 10, cas_id: int = 20):
    page = client.get(f"/projet/{projet_id}?collectivite_id=5")
    return client.post(
        f"/projet/{projet_id}/usage/{cas_id}/retirer",
        data={"collectivite_id": "5", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )


def test_retrait_du_dernier_cas_puis_creation_reprend_la_derniere_saisie(client):
    """Les valeurs v1 figées ne ressuscitent pas après un retrait : la ligne
    d'usage du cas retiré est conservée, l'historique est donc périmé ; le
    nouvel usage reprend la dernière saisie (ligne orpheline)."""
    fake = client.fake_grist
    _record(fake, TABLE_PROJETS, 10).update(
        {"avancement": "Exploitation partielle", "connectivites": ["L", 71],
         "solutions": ["L", 90]}
    )
    connecter(client, "editeur@exemple.fr")
    assert _retirer(client).status_code == 303
    _creer_cas(client, "Stationnement intelligent", theme="Gestion des mobilités")
    cree = next(r for r in fake.records[TABLE_CAS_USAGES]
                if r.get("nom") == "Stationnement intelligent")
    usage = _usage(fake, 10, cree["id"])
    assert usage is not None
    assert usage["avancement"] == "Emergence"  # usage 100, pas « Exploitation partielle »
    assert usage["connectivites"] == ["L", 70]
    assert "departements" not in usage


def test_retrait_puis_formulaire_ne_propose_plus_l_historique(client):
    """Même règle à l'affichage : un cas lié sans ligne d'usage (création
    échouée) d'un projet qui a déjà eu des usages propose la dernière saisie,
    jamais l'historique v1."""
    fake = client.fake_grist
    _record(fake, TABLE_PROJETS, 10).update({"avancement": "Exploitation partielle"})
    _record(fake, TABLE_CAS_USAGES, 21)["projets"] = ["L", 10]  # lié, sans usage
    connecter(client, "editeur@exemple.fr")
    _retirer(client)
    page = client.get("/projet/10/usage/21?collectivite_id=5")
    assert page.status_code == 200
    assert 'id="avancement-valeur">Exploitation partielle<' not in page.text
    assert 'id="avancement-valeur">Emergence<' in page.text


def test_formulaire_vide_si_un_cas_lie_a_deja_son_usage(client):
    """Un usage d'un cas ENCORE lié existe : un autre cas lié sans usage
    (création échouée) part de valeurs vides (« à compléter »)."""
    fake = client.fake_grist
    _record(fake, TABLE_CAS_USAGES, 21)["projets"] = ["L", 10]  # lié, sans usage
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/21?collectivite_id=5")
    assert page.status_code == 200
    assert 'value="0" class="avancement-curseur niveau-0"' in page.text


def test_ajout_retrait_ajout_sur_un_projet_en_repli_garde_l_historique(client):
    """Régression corrigée : projet v1 sans usage (repli sur l'historique) ;
    un cas ajouté par mégarde puis retiré, puis le bon cas ajouté : le nouvel
    usage reprend les valeurs v1 (copiées dans l'usage orphelin) — rien ne
    disparaît du formulaire ni de la carte."""
    fake = client.fake_grist
    fake.records[TABLE_USAGES_PROJETS] = [
        u for u in fake.records[TABLE_USAGES_PROJETS] if u["projet"] != 10
    ]
    _record(fake, TABLE_CAS_USAGES, 20)["projets"] = []
    _record(fake, TABLE_PROJETS, 10).update(
        {"avancement": "Expérimentation", "connectivites": ["L", 71],
         "solutions": ["L", 90], "usages": [],
         "avancement_compile": "Expérimentation", "connectivites_compilees": ["L", 71]}
    )
    connecter(client, "editeur@exemple.fr")

    def _lier(cas_id: str):
        page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5")
        return client.post(
            "/projet/10/cas-usage/nouveau",
            data={"mode": "select", "cas_usage_ids": [cas_id], "collectivite_id": "5",
                  "action": "retour", "csrf_token": extraire_csrf(page.text)},
            follow_redirects=False,
        )

    assert _lier("21").status_code == 303  # ajouté par mégarde
    assert _usage(fake, 10, 21)["avancement"] == "Expérimentation"
    assert _retirer(client, cas_id=21).status_code == 303
    assert _lier("22").status_code == 303  # le bon cas
    usage = _usage(fake, 10, 22)
    assert usage["avancement"] == "Expérimentation"
    assert usage["connectivites"] == ["L", 71]
    assert usage["solutions"] == ["L", 90]
    page = client.get("/projet/10/usage/22?collectivite_id=5")
    assert 'id="avancement-valeur">Expérimentation<' in page.text
    assert 'value="2" class="avancement-curseur niveau-2"' in page.text


def test_premier_usage_reprend_l_historique_sans_reference_inexistante(client):
    """Projet qui n'a jamais eu d'usage : l'historique est repris, mais pas
    les références disparues des tables de référence."""
    fake = client.fake_grist
    fake.records[TABLE_USAGES_PROJETS] = [
        u for u in fake.records[TABLE_USAGES_PROJETS] if u["projet"] != 11
    ]
    _record(fake, TABLE_PROJETS, 11).update(
        {"avancement": "Exploitation partielle", "connectivites": ["L", 71, 888888],
         "solutions": ["L", 999999, 90]}
    )
    connecter(client, "admin@exemple.fr")
    page = client.get("/projet/11/cas-usage/nouveau?collectivite_id=6")
    client.post(
        "/projet/11/cas-usage/nouveau",
        data={"mode": "select", "cas_usage_ids": ["21"], "collectivite_id": "6",
              "action": "retour", "csrf_token": extraire_csrf(page.text)},
    )
    usage = _usage(fake, 11, 21)
    assert usage["avancement"] == "Exploitation partielle"
    assert usage["connectivites"] == ["L", 71]
    assert usage["solutions"] == ["L", 90]


# ============================================================
# 4. Références inexistantes ignorées à l'écriture
# ============================================================


def test_projet_modifie_sans_reference_inexistante(client, caplog):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10")
    with caplog.at_level(logging.WARNING):
        client.post(
            "/projet/10",
            data={"nom": "Projet Lampadaires", "collectivite_id": "5",
                  "contrats": ["80", "999999"], "departements": ["777777", "1"],
                  "csrf_token": extraire_csrf(page.text)},
        )
    record = _record(client.fake_grist, TABLE_PROJETS, 10)
    assert record["contrats"] == ["L", 80]
    assert record["departements"] == ["L", 1]
    assert "REFERENCES_INEXISTANTES_IGNOREES" in caplog.text
    assert "999999" in caplog.text and "777777" in caplog.text


def test_projet_cree_sans_reference_inexistante(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/nouveau?collectivite_id=5")
    client.post(
        "/projet/nouveau",
        data={"nom": "Projet Références", "collectivite_id": "5", "action": "save",
              "contrats": ["888"], "departements": ["2", "777777"],
              "csrf_token": extraire_csrf(page.text)},
    )
    cree = next(r for r in client.fake_grist.records[TABLE_PROJETS]
                if r.get("nom") == "Projet Références")
    assert cree["contrats"] == ["L"]
    assert cree["departements"] == ["L", 2]


def test_usage_enregistre_sans_reference_inexistante(client, caplog):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20?collectivite_id=5")
    with caplog.at_level(logging.WARNING):
        reponse = client.post(
            "/projet/10/usage/20",
            data={"avancement_niveau": "2", "collectivite_id": "5",
                  "solutions": ["999999", "90"], "connectivites": ["70", "888888"],
                  "departements": ["777777", "1"],
                  "nouvelle_solution_nom": "Passerelle Synthétique",
                  "csrf_token": extraire_csrf(page.text)},
            follow_redirects=False,
        )
    assert reponse.status_code == 303
    fake = client.fake_grist
    nouvelle = next(s for s in fake.records["BDD_Solutions"]
                    if s.get("nom") == "Passerelle Synthétique")
    usage = _usage(fake, 10, 20)
    assert usage["solutions"] == ["L", 90, nouvelle["id"]]  # créée : gardée
    assert usage["connectivites"] == ["L", 70]
    assert usage["departements"] == ["L", 1]
    for ignore in ("999999", "888888", "777777"):
        assert ignore in caplog.text
    assert "REFERENCES_INEXISTANTES_IGNOREES" in caplog.text


# ============================================================
# 5. Géocodage à l'écriture de la fiche collectivité
# ============================================================


def _poster_collectivite(client, url: str, page_url: str, **champs):
    page = client.get(page_url)
    donnees = {"nom": "Ville Exemple", "siren": "123456789", "statut": "EPCI",
               "couverture": "Communale", "departement": "1", "site_web": "",
               "adresse": "", "csrf_token": extraire_csrf(page.text)}
    donnees.update(champs)
    return client.post(url, data=donnees, follow_redirects=False)


def _creer_commune_geocodee(client) -> None:
    recues = _geocodeur(_trouve(44.837789, -0.57918))
    connecter(client, "admin@exemple.fr")
    reponse = _poster_collectivite(
        client, "/collectivite/nouveau", "/collectivite/nouveau",
        nom="Commune Géocodée", statut="Commune", adresse="1 place Synthétique",
    )
    assert reponse.status_code == 303
    cree = next(r for r in client.fake_grist.records[TABLE_COLLECTIVITES]
                if r.get("nom") == "Commune Géocodée")
    assert (cree["latitude"], cree["longitude"]) == ("44.837789", "-0.57918")
    assert recues and recues[0].url.params["q"] == "1 place Synthétique"


def test_creation_geocodee_et_coordonnees_stockees(client):
    _creer_commune_geocodee(client)


def test_geocodage_d_une_route_sur_la_boucle_de_l_application(client, monkeypatch):
    """Depuis une route, la coroutine tourne sur la boucle de l'application
    (client HTTP et sémaphore partagés), jamais dans une boucle jetable."""
    import app.services.collectivite_service as module

    def interdit(fonction):
        raise AssertionError("boucle dédiée utilisée depuis une route")

    monkeypatch.setattr(module, "_attendre", interdit)
    _creer_commune_geocodee(client)


def test_creation_maintenue_si_le_geocodage_echoue(client):
    _geocodeur(_en_panne)
    connecter(client, "admin@exemple.fr")
    reponse = _poster_collectivite(
        client, "/collectivite/nouveau", "/collectivite/nouveau",
        nom="Commune Hors Ligne", statut="Commune", adresse="2 rue Synthétique",
    )
    assert reponse.status_code == 303
    cree = next(r for r in client.fake_grist.records[TABLE_COLLECTIVITES]
                if r.get("nom") == "Commune Hors Ligne")
    assert "latitude" not in cree and "longitude" not in cree


def test_creation_sans_repli_prefecture_stocke(client):
    """Rien de trouvé : la préfecture n'est PAS figée sur la fiche (la carte
    la calcule à la volée et retentera le géocodage)."""
    _geocodeur(lambda requete: httpx.Response(200, json={"features": []}))
    connecter(client, "admin@exemple.fr")
    _poster_collectivite(client, "/collectivite/nouveau", "/collectivite/nouveau",
                         nom="Commune Introuvable", statut="Commune")
    cree = next(r for r in client.fake_grist.records[TABLE_COLLECTIVITES]
                if r.get("nom") == "Commune Introuvable")
    assert "latitude" not in cree


def test_changement_d_adresse_regeocode(client):
    recues = _geocodeur(_trouve(44.84, -0.58))
    connecter(client, "editeur@exemple.fr")
    _poster_collectivite(client, "/collectivite/5", "/collectivite/5",
                         adresse="3 cours Synthétique")
    record = _record(client.fake_grist, TABLE_COLLECTIVITES, 5)
    assert (record["latitude"], record["longitude"]) == ("44.84", "-0.58")
    assert len(recues) == 1


def test_changement_d_adresse_sans_resultat_vide_les_coordonnees(client):
    _geocodeur(_en_panne)
    connecter(client, "editeur@exemple.fr")
    reponse = _poster_collectivite(client, "/collectivite/5", "/collectivite/5",
                                   adresse="4 impasse Synthétique")
    assert reponse.status_code == 303
    record = _record(client.fake_grist, TABLE_COLLECTIVITES, 5)
    assert record["adresse"] == "4 impasse Synthétique"
    assert (record["latitude"], record["longitude"]) == ("", "")


def test_adresse_inchangee_coordonnees_conservees_sans_appel(client):
    """Une correction manuelle des coordonnées dans Grist n'est jamais écrasée."""
    recues = _geocodeur(_trouve(1.0, 1.0))
    connecter(client, "editeur@exemple.fr")
    _poster_collectivite(client, "/collectivite/5", "/collectivite/5",
                         nom="Ville Exemple Renommée", adresse="  ")
    record = _record(client.fake_grist, TABLE_COLLECTIVITES, 5)
    assert record["nom"] == "Ville Exemple Renommée"
    assert (record["latitude"], record["longitude"]) == ("44.85", "-0.58")
    assert recues == []


def test_coordonnees_absentes_completees_a_l_enregistrement(client):
    record = _record(client.fake_grist, TABLE_COLLECTIVITES, 5)
    record.update({"latitude": "", "longitude": "", "adresse": "5 allée Synthétique"})
    _geocodeur(_trouve(44.9, -0.6))
    connecter(client, "editeur@exemple.fr")
    _poster_collectivite(client, "/collectivite/5", "/collectivite/5",
                         adresse="5 allée Synthétique")
    assert (record["latitude"], record["longitude"]) == ("44.9", "-0.6")


# ============================================================
# 5 bis. Carte : géocodage des collectivités sans coordonnées stockées
# ============================================================


def test_carte_geocode_aussi_les_collectivites_sans_projet(client):
    """Régression corrigée : une collectivité SANS projet ni coordonnées
    stockées est géocodée (mini-carte « Ma Collectivité » centrée sur la
    commune), et non placée à la préfecture."""
    fake = client.fake_grist
    # Collectivité 6 (porteuse du projet 11) : plus de coordonnées stockées
    _record(fake, TABLE_COLLECTIVITES, 6).update(
        {"latitude": "", "longitude": "", "adresse": "6 rue Synthétique, Bourges"}
    )
    # Collectivité 7 : sans coordonnées ni projet
    fake.records[TABLE_COLLECTIVITES].append(
        {"id": 7, "nom": "Commune Sans Projet", "projets": [], "statut": ["L", "Commune"],
         "couverture": "", "departement": 2, "num_dep": "18",
         "region": "Centre-Val de Loire", "siren": 0, "site_web": "",
         "adresse": "7 rue Synthétique", "latitude": "", "longitude": "", "url_logo": ""}
    )

    def _repondre(requete: httpx.Request) -> httpx.Response:
        if requete.url.params["q"].startswith("7 rue"):
            return httpx.Response(200, json={"features": [_feature(47.2219, 2.0686, "18")]})
        return httpx.Response(200, json={"features": [_feature(47.08, 2.39, "18")]})

    recues = _geocodeur(_repondre)
    connecter(client, "visiteur@exemple.fr")
    data = client.get("/api/cartographie/donnees").json()
    assert sorted(r.url.params["q"] for r in recues) == [
        "6 rue Synthétique, Bourges", "7 rue Synthétique",
    ]
    par_id = {c["id"]: c for c in data["collectivites"]}
    assert (par_id[6]["lat"], par_id[6]["lng"]) == (47.08, 2.39)
    # Sans projet : point géocodé de la commune, pas la préfecture du Cher
    assert (par_id[7]["lat"], par_id[7]["lng"]) == (47.2219, 2.0686)
    assert (par_id[7]["lat"], par_id[7]["lng"]) != (47.0829, 2.4023)
    # Indicateurs inchangés
    assert data["stats"]["nb_collectivites"] == 3
    assert par_id[7]["nb_projets"] == 0


def test_carte_repli_prefecture_si_le_geocodage_echoue(client):
    """Géocodage en échec : repli préfecture (inchangé)."""
    fake = client.fake_grist
    fake.records[TABLE_COLLECTIVITES].append(
        {"id": 7, "nom": "Commune Sans Projet", "projets": [], "statut": ["L", "Commune"],
         "couverture": "", "departement": 2, "num_dep": "18",
         "region": "Centre-Val de Loire", "siren": 0, "site_web": "",
         "adresse": "7 rue Synthétique", "latitude": "", "longitude": "", "url_logo": ""}
    )
    _geocodeur(_en_panne)
    connecter(client, "visiteur@exemple.fr")
    data = client.get("/api/cartographie/donnees").json()
    par_id = {c["id"]: c for c in data["collectivites"]}
    assert (par_id[7]["lat"], par_id[7]["lng"]) == (47.0829, 2.4023)
