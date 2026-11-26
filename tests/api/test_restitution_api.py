"""Restitution : page, API JSON (structure v1), 401, absence de données sensibles."""

from tests.conftest import connecter


def test_page_restitution_accessible_aux_visiteurs(client):
    connecter(client, "visiteur@exemple.fr")
    page = client.get("/cartographie")
    assert page.status_code == 200
    assert "Ma Collectivité" in page.text
    assert "/static/vendor/leaflet/leaflet.js" in page.text  # auto-hébergé
    assert "unpkg.com" not in page.text  # plus de CDN


def test_page_admin_a_le_selecteur_ma_collectivite(client):
    connecter(client, "admin@exemple.fr")
    page = client.get("/cartographie")
    assert "select-ma-coll" in page.text
    assert "Ville Exemple" in page.text


def test_api_sans_session_401(client):
    reponse = client.get("/api/cartographie/donnees")
    assert reponse.status_code == 401
    assert reponse.json() == {"error": "Non autorisé"}


def test_api_en_attente_401(client):
    connecter(client, "attente@exemple.fr")
    assert client.get("/api/cartographie/donnees").status_code == 401


def test_api_structure_conforme_v1(client):
    connecter(client, "visiteur@exemple.fr")
    reponse = client.get("/api/cartographie/donnees")
    assert reponse.status_code == 200
    # Aucun cache partagé, revalidation à chaque usage ; pas de no-store (il
    # empêchait la restauration de la carte au retour arrière)
    assert reponse.headers["cache-control"] == "private, no-cache"
    data = reponse.json()

    assert set(data.keys()) == {"collectivites", "stats", "filtres"}
    assert set(data["stats"].keys()) == {
        "nb_collectivites", "nb_projets", "par_connectivite",
        "par_avancement", "par_domaine", "nb_cas_usages",
    }
    assert set(data["filtres"].keys()) == {
        "couvertures", "statuts", "domaines", "connectivites",
        "avancements", "cas_usages", "cas_usages_themes",
        "cas_usages_emojis", "echelle_avancement",
    }

    ville = next(c for c in data["collectivites"] if c["id"] == 5)
    assert set(ville.keys()) == {
        "id", "nom", "siren", "statut", "couverture", "dep", "num_dep", "reg",
        "site_web", "adresse", "url_logo", "lat", "lng", "nb_projets", "projets",
    }
    assert ville["statut"] == "EPCI"  # première valeur de la ChoiceList
    assert ville["dep"] == "Gironde"  # nom résolu depuis la référence
    assert ville["lat"] == 44.85  # coordonnées STOCKÉES (pas de géocodage)
    assert ville["nb_projets"] == 1

    projet = ville["projets"][0]
    assert set(projet.keys()) == {
        "id", "nom", "domaine", "avancement", "connectivite", "echelle",
        "description", "cas_usages", "partenaires", "programmes", "documents",
    }
    assert projet["connectivite"] == ["LoRaWAN"]
    assert projet["domaine"] == ["Gestion de l'éclairage public"]
    assert projet["cas_usages"][0]["nom"] == "Éclairage intelligent"
    assert projet["partenaires"][0]["nom"] == "Opérateur Réseau"


def test_api_stats_et_filtres(client):
    connecter(client, "visiteur@exemple.fr")
    data = client.get("/api/cartographie/donnees").json()
    assert data["stats"]["nb_collectivites"] == 2
    assert data["stats"]["nb_projets"] == 2  # dédupliqués
    assert data["stats"]["par_connectivite"] == {"LoRaWAN": 1}
    assert "Gestion de l'éclairage public" in data["filtres"]["domaines"]
    assert data["filtres"]["statuts"] == ["EPCI", "Syndicat"]


def _projets_par_id(data):
    return {p["id"]: p for c in data["collectivites"] for p in c["projets"]}


def test_api_valeurs_compilees_depuis_les_usages(client):
    connecter(client, "visiteur@exemple.fr")
    data = client.get("/api/cartographie/donnees").json()
    projets = _projets_par_id(data)
    # Projet 11 : avancement historique vide, compilé = celui de son usage
    assert projets[11]["avancement"] == "Expérimentation"
    assert data["stats"]["par_avancement"] == {"Emergence": 1, "Expérimentation": 1}
    # Chaque cas d'usage porte l'avancement de son usage dans CE projet
    assert projets[10]["cas_usages"][0]["avancement"] == "Emergence"
    assert projets[11]["cas_usages"][0]["avancement"] == "Expérimentation"


def test_api_repli_sur_colonnes_historiques_sans_migration(client):
    """Document pas encore migré : colonnes compilées absentes → historiques."""
    for projet in client.fake_grist.records["BDD_Projets"]:
        for cle in ("avancement_compile", "connectivites_compilees"):
            projet.pop(cle, None)
    connecter(client, "visiteur@exemple.fr")
    projets = _projets_par_id(client.get("/api/cartographie/donnees").json())
    assert projets[10]["avancement"] == "Emergence"
    assert projets[10]["connectivite"] == ["LoRaWAN"]
    assert projets[11]["avancement"] == ""


def test_api_themes_par_cas_usage_pour_filtre_en_cascade(client):
    """Chaque cas d'usage listé dans les filtres porte ses thèmes : la
    cartographie s'en sert pour restreindre la liste au thème choisi."""
    connecter(client, "visiteur@exemple.fr")
    filtres = client.get("/api/cartographie/donnees").json()["filtres"]
    assert filtres["cas_usages_themes"] == {
        "Télérelève des compteurs": ["Gestion de l'eau"],
        "Éclairage intelligent": ["Gestion de l'éclairage public"],
    }
    # Mêmes cas d'usage que la liste des cases à cocher (non liés exclus)
    assert sorted(filtres["cas_usages_themes"]) == filtres["cas_usages"]


def test_api_emojis_ordre_de_maturite_et_libelles_propres(client):
    """Emojis fournis par l'API (source unique), avancements dans l'ordre de
    maturité (curseur de la carte), rôles et types en texte simple."""
    fake = client.fake_grist
    next(p for p in fake.records["BDD_Partenaires"] if p["id"] == 30)["roles"] = [
        "L", "Opérateur", "Intégrateur"]
    connecter(client, "visiteur@exemple.fr")
    data = client.get("/api/cartographie/donnees").json()
    filtres = data["filtres"]
    assert filtres["avancements"] == ["Emergence", "Expérimentation"]
    assert filtres["echelle_avancement"][0] == "Emergence"
    assert filtres["cas_usages_emojis"]["Éclairage intelligent"] == "🔆"  # thème
    projet = next(p for c in data["collectivites"] for p in c["projets"] if p["id"] == 10)
    assert projet["cas_usages"][0]["emoji"] == "🔆"
    assert projet["partenaires"][0]["role"] == "Opérateur, Intégrateur"
    assert projet["documents"][0]["type"] == "CCTP"
