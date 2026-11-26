"""Usages : un cas d'usage mis en œuvre dans un projet (BDD_UsagesProjets).

Fixtures : usage 100 = (projet 10, cas 20) ; usage 101 = (projet 11, cas 22).
L'Éditeur a pour périmètre la collectivité 5 (projet 10 uniquement).
"""

from typing import Any

from app.repositories.types import TABLE_USAGES_PROJETS
from tests.conftest import connecter, extraire_csrf


def _usage(fake, projet_id, cas_id) -> Any:
    return next(
        (u for u in fake.records[TABLE_USAGES_PROJETS]
         if u["projet"] == projet_id and u["cas_usage"] == cas_id),
        None,
    )


def test_formulaire_affiche_les_valeurs_de_l_usage(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20?collectivite_id=5")
    assert page.status_code == 200
    assert "Éclairage intelligent" in page.text
    assert "Projet Lampadaires" in page.text
    # Curseur d'avancement positionné sur l'usage (Emergence = cran 1)
    assert 'value="1" class="avancement-curseur niveau-1"' in page.text
    assert 'id="avancement-valeur">Emergence<' in page.text
    assert '<option value="70" selected>' in page.text  # LoRaWAN
    # Repères dans l'ordre de maturité
    assert page.text.index('data-niveau="1"') < page.text.index('data-niveau="5"')
    assert page.text.index(">Emergence</button>") < page.text.index(
        ">Exploitation nominale</button>"
    )
    assert "🔆" in page.text  # emoji du thème (cas absent de la table de référence)


def test_enregistrement_de_l_usage(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20?collectivite_id=5")
    reponse = client.post(
        "/projet/10/usage/20",
        data={
            "avancement_niveau": "5",
            "connectivites": ["70", "71", "70"], "solutions": ["90"],
            "departements": ["1", "2"], "collectivite_id": "5",
            "csrf_token": extraire_csrf(page.text),
        },
        follow_redirects=False,
    )
    assert reponse.status_code == 303
    assert reponse.headers["location"] == "/projet/10?collectivite_id=5"
    fake = client.fake_grist
    usage = _usage(fake, 10, 20)
    assert usage["avancement"] == "Exploitation nominale"
    assert usage["connectivites"] == ["L", 70, 71]  # dédoublonné
    assert usage["solutions"] == ["L", 90]
    assert usage["departements"] == ["L", 1, 2]
    # Seuls les champs saisis sont écrits (jamais la formule « intitule »)
    ecrits = [c for c in fake.calls if c[0] == "update_records" and c[1] == TABLE_USAGES_PROJETS]
    assert ecrits and "intitule" not in ecrits[-1][2][0]


def test_avancement_hors_liste_refuse(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20?collectivite_id=5")
    reponse = client.post(
        "/projet/10/usage/20",
        data={"avancement_niveau": "6", "collectivite_id": "5",
              "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert reponse.headers["location"].startswith("/projet/10/usage/20")
    reponse = client.post(
        "/projet/10/usage/20",
        data={"avancement_niveau": "-1", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert reponse.headers["location"].startswith("/projet/10/usage/20")
    assert _usage(client.fake_grist, 10, 20)["avancement"] == "Emergence"  # intact


def test_usage_absent_cree_a_l_enregistrement(client):
    """Cas d'usage lié sans ligne d'usage (ex. lien posé par la v1) :
    signalé « à compléter », créé à l'enregistrement de son formulaire."""
    fake = client.fake_grist
    cas21 = next(r for r in fake.records["BDD_CasUsages"] if r["id"] == 21)
    cas21["projets"] = ["L", 10]
    connecter(client, "editeur@exemple.fr")
    assert "À compléter" in client.get("/projet/10").text
    formulaire = client.get("/projet/10/usage/21?collectivite_id=5")
    assert formulaire.status_code == 200
    client.post(
        "/projet/10/usage/21",
        data={"avancement_niveau": "2", "collectivite_id": "5",
              "csrf_token": extraire_csrf(formulaire.text)},
    )
    usage = _usage(fake, 10, 21)
    assert usage is not None
    assert usage["avancement"] == "Expérimentation"


def test_cas_non_lie_au_projet_404(client):
    connecter(client, "editeur@exemple.fr")
    assert client.get("/projet/10/usage/21").status_code == 404  # 21 non lié à 10
    page = client.get("/projet/10/usage/20")
    reponse = client.post(
        "/projet/10/usage/21",
        data={"avancement_niveau": "1", "csrf_token": extraire_csrf(page.text)},
    )
    assert reponse.status_code == 404
    assert _usage(client.fake_grist, 10, 21) is None


def test_usage_d_un_projet_d_autrui_404(client):
    connecter(client, "editeur@exemple.fr")  # périmètre = collectivité 5
    assert client.get("/projet/11/usage/22").status_code == 404
    page = client.get("/projet/10/usage/20")
    reponse = client.post(
        "/projet/11/usage/22",
        data={"avancement_niveau": "5",
              "csrf_token": extraire_csrf(page.text)},
    )
    assert reponse.status_code == 404
    assert _usage(client.fake_grist, 11, 22)["avancement"] == "Expérimentation"


def test_csrf_obligatoire(client):
    connecter(client, "editeur@exemple.fr")
    reponse = client.post("/projet/10/usage/20", data={"avancement_niveau": "1"})
    assert reponse.status_code == 403


def test_lecteur_ne_modifie_pas(client):
    connecter(client, "visiteur@exemple.fr")  # « Visiteur » normalisé en Lecteur
    reponse = client.get("/projet/10/usage/20", follow_redirects=False)
    assert reponse.status_code == 303
    assert reponse.headers["location"] == "/"


def test_liaison_de_cas_cree_des_usages_a_completer(client):
    """Projet qui a déjà des usages : les nouveaux usages sont vides (« à
    compléter ») — ni valeurs historiques, ni recopie des départements du
    projet (la compilation les réunit déjà)."""
    fake = client.fake_grist
    projet = next(r for r in fake.records["BDD_Projets"] if r["id"] == 10)
    projet["departements"] = ["L", 1]
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5")
    client.post(
        "/projet/10/cas-usage/nouveau",
        data={"mode": "select", "cas_usage_ids": ["21", "22"],
              "collectivite_id": "5", "action": "retour",
              "csrf_token": extraire_csrf(page.text)},
    )
    for cas_id in (21, 22):
        usage = _usage(fake, 10, cas_id)
        assert usage is not None, cas_id
        assert set(usage) == {"id", "projet", "cas_usage"}  # rien d'autre écrit
    # Le couple déjà présent n'est pas dupliqué
    assert sum(
        1 for u in fake.records[TABLE_USAGES_PROJETS]
        if u["projet"] == 10 and u["cas_usage"] == 20
    ) == 1


def _projet_11_en_repli(fake):
    """Projet 11 sans aucun usage, avec des valeurs historiques (cas des 70
    projets « figés » de la PROD)."""
    fake.records[TABLE_USAGES_PROJETS] = [
        u for u in fake.records[TABLE_USAGES_PROJETS] if u["projet"] != 11
    ]
    projet = next(r for r in fake.records["BDD_Projets"] if r["id"] == 11)
    projet.update({"avancement": "Exploitation partielle",
                   "connectivites": ["L", 71], "solutions": ["L", 90]})


def test_premier_usage_d_un_projet_fige_reprend_ses_valeurs(client):
    """Sinon l'avancement, les connectivités et les solutions affichés en repli
    disparaîtraient dès le premier cas d'usage ajouté."""
    fake = client.fake_grist
    _projet_11_en_repli(fake)
    connecter(client, "admin@exemple.fr")
    page = client.get("/projet/11/cas-usage/nouveau?collectivite_id=6")
    client.post(
        "/projet/11/cas-usage/nouveau",
        data={"mode": "select", "cas_usage_ids": ["20", "21"],
              "collectivite_id": "6", "action": "retour",
              "csrf_token": extraire_csrf(page.text)},
    )
    for cas_id in (20, 21):  # TOUS les usages du premier lot en héritent
        usage = _usage(fake, 11, cas_id)
        assert usage["avancement"] == "Exploitation partielle", cas_id
        assert usage["connectivites"] == ["L", 71]
        assert usage["solutions"] == ["L", 90]
        assert "departements" not in usage


def test_formulaire_d_un_projet_fige_propose_ses_valeurs(client):
    fake = client.fake_grist
    _projet_11_en_repli(fake)
    connecter(client, "admin@exemple.fr")
    page = client.get("/projet/11/usage/22?collectivite_id=6")  # cas 22 lié, sans usage
    assert page.status_code == 200
    assert 'id="avancement-valeur">Exploitation partielle<' in page.text
    assert '<option value="71" selected>' in page.text


def test_doublon_de_couple_toutes_les_lignes_mises_a_jour(client):
    fake = client.fake_grist
    fake.records[TABLE_USAGES_PROJETS].append(
        {"id": 102, "projet": 10, "cas_usage": 20, "avancement": "Expérimentation"}
    )
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20?collectivite_id=5")
    # La ligne la plus récente fait foi à l'affichage
    assert 'id="avancement-valeur">Expérimentation<' in page.text
    client.post(
        "/projet/10/usage/20",
        data={"avancement_niveau": "5", "collectivite_id": "5",
              "csrf_token": extraire_csrf(page.text)},
    )
    lignes = [u for u in fake.records[TABLE_USAGES_PROJETS]
              if u["projet"] == 10 and u["cas_usage"] == 20]
    assert len(lignes) == 2
    assert {u["avancement"] for u in lignes} == {"Exploitation nominale"}


def test_fiche_relue_a_jour_apres_enregistrement_d_un_usage(client):
    """Les colonnes compilées sont des formules de BDD_Projets : l'écriture
    d'un usage doit invalider aussi le cache des projets (sinon la fiche
    afficherait l'ancienne valeur compilée jusqu'à 5 minutes)."""
    fake = client.fake_grist
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10?collectivite_id=5")  # met BDD_Projets en cache
    # Grist recalcule la formule côté serveur (simulé dans le double)
    projet = next(r for r in fake.records["BDD_Projets"] if r["id"] == 10)
    projet["avancement_compile"] = "Exploitation partielle"
    formulaire = client.get("/projet/10/usage/20?collectivite_id=5")
    client.post(
        "/projet/10/usage/20",
        data={"avancement_niveau": "2", "collectivite_id": "5",
              "csrf_token": extraire_csrf(formulaire.text)},
    )
    assert "Exploitation partielle" not in page.text
    assert "Exploitation partielle" in client.get("/projet/10?collectivite_id=5").text


def test_creation_de_cas_cree_son_usage(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5")
    client.post(
        "/projet/10/cas-usage/nouveau",
        data={"mode": "create", "nouveau_nom": "Stationnement intelligent",
              "nouveau_theme": "Gestion des mobilités", "collectivite_id": "5",
              "action": "retour", "csrf_token": extraire_csrf(page.text)},
    )
    fake = client.fake_grist
    cree = next(r for r in fake.records["BDD_CasUsages"]
                if r.get("nom") == "Stationnement intelligent")
    assert _usage(fake, 10, cree["id"]) is not None


def test_fiche_projet_liste_les_usages(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10").text
    assert "Éclairage intelligent" in page
    assert "Emergence" in page
    assert ">Modifier<" in page


# ============================================================
# Nom propre au projet, description, ajout de solution, fiche projet
# ============================================================


def _enregistrer(client, cas_id=20, **donnees):
    page = client.get(f"/projet/10/usage/{cas_id}?collectivite_id=5")
    return client.post(
        f"/projet/10/usage/{cas_id}",
        data={"collectivite_id": "5", "csrf_token": extraire_csrf(page.text),
              **donnees},
        follow_redirects=False,
    )


def test_nom_propre_et_description(client):
    connecter(client, "editeur@exemple.fr")
    _enregistrer(client, nom="  Lampadaires du centre-ville ",
                 description="Pilotage à distance des 300 points lumineux.",
                 avancement_niveau="1")
    usage = _usage(client.fake_grist, 10, 20)
    assert usage["nom"] == "Lampadaires du centre-ville"
    assert usage["description"] == "Pilotage à distance des 300 points lumineux."
    # Formulaire : valeurs relues ; titre = nom propre
    page = client.get("/projet/10/usage/20?collectivite_id=5").text
    assert 'value="Lampadaires du centre-ville"' in page
    assert "Pilotage à distance des 300 points lumineux.</textarea>" in page
    # Fiche projet : nom propre, nom du cas d'usage en rappel
    fiche = client.get("/projet/10?collectivite_id=5").text
    assert "<strong>Lampadaires du centre-ville</strong>" in fiche
    assert "(Éclairage intelligent)" in fiche


def test_nom_vide_ou_identique_garde_le_nom_du_cas(client):
    connecter(client, "editeur@exemple.fr")
    _enregistrer(client, nom="Éclairage intelligent", avancement_niveau="1")
    assert _usage(client.fake_grist, 10, 20)["nom"] == ""
    fiche = client.get("/projet/10?collectivite_id=5").text
    assert "<strong>Éclairage intelligent</strong>" in fiche
    assert "(Éclairage intelligent)" not in fiche


def test_cartographie_affiche_le_nom_propre(client):
    connecter(client, "editeur@exemple.fr")
    _enregistrer(client, nom="Lampadaires du centre-ville", avancement_niveau="1")
    data = client.get("/api/cartographie/donnees").json()
    cas = [cu for c in data["collectivites"] for p in c["projets"] if p["id"] == 10
           for cu in p["cas_usages"]]
    assert cas[0]["nom"] == "Éclairage intelligent"  # les filtres restent par cas
    assert cas[0]["nom_usage"] == "Lampadaires du centre-ville"


def test_ajout_d_une_solution_depuis_le_cas_d_usage(client):
    connecter(client, "editeur@exemple.fr")
    reponse = _enregistrer(
        client, action="solution", avancement_niveau="3", solutions=["90"],
        nouvelle_solution_nom="  Supervision   LoRa ", nouvelle_solution_type="Plateforme",
        nouvelle_solution_partenaire="31",
    )
    # On reste sur le cas d'usage pour voir la solution ajoutée
    assert reponse.headers["location"] == "/projet/10/usage/20?collectivite_id=5"
    fake = client.fake_grist
    creee = next(s for s in fake.records["BDD_Solutions"] if s["nom"] == "Supervision LoRa")
    assert creee["type"] == "Plateforme"
    assert creee["partenaire"] == 31
    usage = _usage(fake, 10, 20)
    assert usage["solutions"] == ["L", 90, creee["id"]]
    # Le reste de la saisie est enregistré en même temps
    assert usage["avancement"] == "Déploiement - Passage à l'échelle"
    page = client.get(reponse.headers["location"]).text
    assert "Solution « Supervision LoRa » ajoutée" in page
    assert f'<option value="{creee["id"]}" selected>' in page


def test_solution_existante_reutilisee(client):
    connecter(client, "editeur@exemple.fr")
    _enregistrer(client, action="solution",
                 nouvelle_solution_nom="plateforme  HYPERVISION")
    fake = client.fake_grist
    assert len(fake.records["BDD_Solutions"]) == 1  # pas de doublon
    assert _usage(fake, 10, 20)["solutions"] == ["L", 90]


def test_type_et_partenaire_inconnus_ignores(client):
    connecter(client, "editeur@exemple.fr")
    _enregistrer(client, action="solution", nouvelle_solution_nom="Outil maison",
                 nouvelle_solution_type="Inventé", nouvelle_solution_partenaire="999")
    creee = next(s for s in client.fake_grist.records["BDD_Solutions"]
                 if s["nom"] == "Outil maison")
    assert "type" not in creee and "partenaire" not in creee


def test_solution_saisie_puis_enregistrer_n_est_pas_perdue(client):
    connecter(client, "editeur@exemple.fr")
    reponse = _enregistrer(client, avancement_niveau="1",
                           nouvelle_solution_nom="Jumeau numérique")
    assert reponse.headers["location"] == "/projet/10?collectivite_id=5"
    fake = client.fake_grist
    creee = next(s for s in fake.records["BDD_Solutions"] if s["nom"] == "Jumeau numérique")
    assert creee["id"] in _usage(fake, 10, 20)["solutions"]


def test_ajout_de_solution_sans_nom(client):
    connecter(client, "editeur@exemple.fr")
    reponse = _enregistrer(client, action="solution", avancement_niveau="4")
    assert reponse.headers["location"] == "/projet/10/usage/20?collectivite_id=5"
    assert "Indiquez le nom de la solution" in client.get(reponse.headers["location"]).text
    fake = client.fake_grist
    assert len(fake.records["BDD_Solutions"]) == 1
    assert _usage(fake, 10, 20)["avancement"] == "Exploitation partielle"  # saisie gardée


def test_pas_de_solution_creee_pour_un_cas_non_lie(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20")
    reponse = client.post(
        "/projet/10/usage/21",
        data={"action": "solution", "nouvelle_solution_nom": "Fantôme",
              "csrf_token": extraire_csrf(page.text)},
    )
    assert reponse.status_code == 404
    assert len(client.fake_grist.records["BDD_Solutions"]) == 1


def test_fiche_projet_cas_d_usage_en_haut_avec_bouton_d_ajout(client):
    connecter(client, "editeur@exemple.fr")
    fiche = client.get("/projet/10?collectivite_id=5").text
    # Juste après la description, avant les champs compilés et le reste
    assert fiche.index('id="description"') < fiche.index("Cas d'usage du projet (1)")
    assert fiche.index("Cas d'usage du projet (1)") < fiche.index(">Avancement<")
    assert (
        'href="/projet/10/cas-usage/nouveau?collectivite_id=5" '
        "class=\"btn btn-accent btn-sm\">+ Ajouter un cas d'usage<"
    ) in fiche
    assert "🔆" in fiche
    assert 'class="avancement-jauge niveau-1"' in fiche


def test_fiche_projet_sans_cas_d_usage_propose_l_ajout(client):
    fake = client.fake_grist
    next(r for r in fake.records["BDD_CasUsages"] if r["id"] == 20)["projets"] = []
    connecter(client, "editeur@exemple.fr")
    fiche = client.get("/projet/10?collectivite_id=5").text
    assert "Cas d'usage du projet (0)" in fiche
    assert "Aucun cas d'usage pour l'instant." in fiche
    assert "+ Ajouter un cas d'usage" in fiche


def test_page_d_ajout_affiche_les_emojis(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5").text
    assert '<span aria-hidden="true">♻️</span> Capteurs de remplissage' in page


# ============================================================
# Après un ajout : le formulaire du cas d'usage s'ouvre (enchaînement)
# ============================================================


def _ajouter(client, **donnees):
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5")
    return client.post(
        "/projet/10/cas-usage/nouveau",
        data={"collectivite_id": "5", "csrf_token": extraire_csrf(page.text), **donnees},
        follow_redirects=False,
    )


def test_ajout_ouvre_le_formulaire_du_cas_ajoute(client):
    connecter(client, "editeur@exemple.fr")
    reponse = _ajouter(client, mode="select", cas_usage_ids=["21"], action="retour")
    assert reponse.headers["location"] == "/projet/10/usage/21?collectivite_id=5&ajout=1"
    page = client.get(reponse.headers["location"]).text
    assert "complétez ses informations" in page
    assert "Compléter plus tard" in page


def test_ajout_de_plusieurs_cas_enchaine_les_formulaires(client):
    connecter(client, "editeur@exemple.fr")
    reponse = _ajouter(client, mode="select", cas_usage_ids=["21", "22"], action="retour")
    assert reponse.headers["location"] == (
        "/projet/10/usage/21?collectivite_id=5&ajout=1&suite=22"
    )
    page = client.get(reponse.headers["location"])
    assert "Encore 1 cas d'usage à compléter ensuite." in page.text
    assert "Enregistrer et passer au suivant" in page.text
    # « Plus tard » mène au suivant sans rien enregistrer
    assert 'href="/projet/10/usage/22?collectivite_id=5&amp;ajout=1"' in page.text
    suite = client.post(
        "/projet/10/usage/21",
        data={"avancement_niveau": "2", "collectivite_id": "5", "suite": "22", "ajout": "1",
              "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert suite.headers["location"] == "/projet/10/usage/22?collectivite_id=5&ajout=1"
    dernier = client.post(
        "/projet/10/usage/22",
        data={"avancement_niveau": "1", "collectivite_id": "5", "ajout": "1",
              "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert dernier.headers["location"] == "/projet/10?collectivite_id=5"


def test_creation_d_un_cas_ouvre_son_formulaire(client):
    connecter(client, "editeur@exemple.fr")
    reponse = _ajouter(client, mode="create", nouveau_nom="Jauge de silos",
                       nouveau_theme="Gestion des déchets", action="retour")
    cree = next(r for r in client.fake_grist.records["BDD_CasUsages"]
                if r.get("nom") == "Jauge de silos")
    assert reponse.headers["location"] == (
        f"/projet/10/usage/{cree['id']}?collectivite_id=5&ajout=1"
    )


def test_ajouter_et_continuer_garde_les_cas_a_completer(client):
    connecter(client, "editeur@exemple.fr")
    reponse = _ajouter(client, mode="select", cas_usage_ids=["21"], action="autre",
                       nouveau_theme="Gestion des déchets")
    assert reponse.headers["location"] == (
        "/projet/10/cas-usage/nouveau?collectivite_id=5"
        "&theme=Gestion+des+d%C3%A9chets&a_completer=21"
    )
    page = client.get(reponse.headers["location"]).text
    assert 'name="a_completer" value="21"' in page
    fin = client.post(
        "/projet/10/cas-usage/nouveau",
        data={"mode": "select", "cas_usage_ids": ["22"], "action": "retour",
              "a_completer": "21", "collectivite_id": "5",
              "csrf_token": extraire_csrf(page)},
        follow_redirects=False,
    )
    assert fin.headers["location"] == "/projet/10/usage/21?collectivite_id=5&ajout=1&suite=22"


def test_suite_filtree_sur_les_cas_lies(client):
    """La liste qui circule dans l'URL n'est jamais crue sur parole."""
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20?collectivite_id=5&ajout=1&suite=22,abc,-1,999")
    assert page.status_code == 200
    assert 'name="suite" value=""' in page.text  # 22 n'est pas lié au projet 10
    reponse = client.post(
        "/projet/10/usage/20",
        data={"avancement_niveau": "1", "suite": "22,999", "collectivite_id": "5",
              "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert reponse.headers["location"] == "/projet/10?collectivite_id=5"


# ============================================================
# Retirer un cas d'usage ajouté par mégarde
# ============================================================


def _retirer(client, projet_id=10, cas_id=20):
    page = client.get("/projet/10?collectivite_id=5")
    return client.post(
        f"/projet/{projet_id}/usage/{cas_id}/retirer",
        data={"collectivite_id": "5", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )


def test_retirer_un_cas_d_usage(client):
    connecter(client, "editeur@exemple.fr")
    fiche = client.get("/projet/10?collectivite_id=5").text
    assert 'action="/projet/10/usage/20/retirer" id="retirer-20"' in fiche
    assert 'form="retirer-20"' in fiche and "data-confirmer=" in fiche
    reponse = _retirer(client)
    assert reponse.headers["location"] == "/projet/10?collectivite_id=5"
    fake = client.fake_grist
    cas20 = next(r for r in fake.records["BDD_CasUsages"] if r["id"] == 20)
    assert 10 not in cas20["projets"][1:]
    # Rien n'est supprimé : le cas d'usage et la ligne d'usage restent
    assert _usage(fake, 10, 20)["avancement"] == "Emergence"
    fiche = client.get("/projet/10?collectivite_id=5").text
    assert "« Éclairage intelligent » retiré du projet." in fiche
    assert "Cas d'usage du projet (0)" in fiche


def test_retirer_puis_rajouter_retrouve_les_informations(client):
    connecter(client, "editeur@exemple.fr")
    _retirer(client)
    _ajouter(client, mode="select", cas_usage_ids=["20"], action="retour")
    lignes = [u for u in client.fake_grist.records[TABLE_USAGES_PROJETS]
              if u["projet"] == 10 and u["cas_usage"] == 20]
    assert len(lignes) == 1 and lignes[0]["avancement"] == "Emergence"


def test_retirer_garde_les_autres_projets_du_cas(client):
    fake = client.fake_grist
    next(r for r in fake.records["BDD_CasUsages"] if r["id"] == 20)["projets"] = ["L", 11, 10]
    connecter(client, "editeur@exemple.fr")
    _retirer(client)
    assert next(r for r in fake.records["BDD_CasUsages"] if r["id"] == 20)["projets"] == [
        "L", 11]


def test_retirer_controles(client):
    connecter(client, "editeur@exemple.fr")
    assert _retirer(client, cas_id=21).status_code == 404  # non lié
    assert _retirer(client, projet_id=11, cas_id=22).status_code == 404  # hors périmètre
    assert next(r for r in client.fake_grist.records["BDD_CasUsages"]
                if r["id"] == 22)["projets"] == ["L", 11]
    assert client.post("/projet/10/usage/20/retirer", data={}).status_code == 403  # CSRF


def test_lecteur_ne_retire_pas(client):
    connecter(client, "visiteur@exemple.fr")
    reponse = client.post("/projet/10/usage/20/retirer", follow_redirects=False)
    assert reponse.status_code == 303 and reponse.headers["location"] == "/"


def test_usage_orphelin_empeche_la_reprise_de_l_historique(client):
    """Projet dont le seul cas d'usage a été retiré : sa ligne d'usage est
    conservée, donc les valeurs historiques v1 sont périmées — le prochain cas
    ajouté reprend la DERNIÈRE saisie (ligne orpheline), sans ressusciter les
    valeurs v1."""
    fake = client.fake_grist
    projet = next(r for r in fake.records["BDD_Projets"] if r["id"] == 10)
    projet.update({"avancement": "Exploitation partielle", "connectivites": ["L", 71]})
    connecter(client, "editeur@exemple.fr")
    _retirer(client)
    _ajouter(client, mode="select", cas_usage_ids=["21"], action="retour")
    usage = _usage(fake, 10, 21)
    # Valeurs de l'usage 100 (cas 20 retiré), pas l'historique v1
    assert usage["avancement"] == "Emergence"
    assert usage["connectivites"] == ["L", 70]
    assert usage["solutions"] == ["L", 90]
    assert "departements" not in usage


def test_formulaire_propose_le_retrait(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20?collectivite_id=5").text
    assert 'action="/projet/10/usage/20/retirer"' in page
    assert "Retirer ce cas d'usage du projet" in page


# ============================================================
# Correctifs de la relecture (enchaînement, entrées forgées)
# ============================================================


def test_suite_forgee_ignoree_sans_erreur(client):
    """« ² » passe isdigit() mais pas int() ; un nombre de 5000 chiffres non
    plus : ignorés, jamais de 500."""
    connecter(client, "editeur@exemple.fr")
    for suite in ("%C2%B2", "9" * 5000, "٣", ",,,"):
        page = client.get(f"/projet/10/usage/20?collectivite_id=5&suite={suite}")
        assert page.status_code == 200, suite
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5&a_completer=%C2%B2")
    assert page.status_code == 200


def test_retirer_pendant_l_enchainement_passe_au_suivant(client):
    connecter(client, "editeur@exemple.fr")
    _ajouter(client, mode="select", cas_usage_ids=["21", "22"], action="retour")
    page = client.get("/projet/10/usage/21?collectivite_id=5&ajout=1&suite=22")
    assert '<input type="hidden" name="suite" value="22">' in page.text
    reponse = client.post(
        "/projet/10/usage/21/retirer",
        data={"collectivite_id": "5", "suite": "22", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert reponse.headers["location"] == "/projet/10/usage/22?collectivite_id=5&ajout=1"


def test_terminer_sans_nouvelle_selection_ouvre_les_cas_deja_ajoutes(client):
    """Après « … et continuer », « Enregistrer et retourner » sans rien
    cocher ouvre les formulaires des cas déjà ajoutés (au lieu d'une erreur)."""
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5")
    client.post(
        "/projet/10/cas-usage/nouveau",
        data={"mode": "select", "cas_usage_ids": ["21"], "action": "autre",
              "collectivite_id": "5", "csrf_token": extraire_csrf(page.text)},
    )
    fin = client.post(
        "/projet/10/cas-usage/nouveau",
        data={"mode": "select", "action": "retour", "a_completer": "21",
              "collectivite_id": "5", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert fin.headers["location"] == "/projet/10/usage/21?collectivite_id=5&ajout=1"


def test_le_filtre_de_theme_est_transmis(client):
    """Le thème choisi doit être envoyé pour être conservé après « … et
    continuer » (le select n'avait pas de name)."""
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5").text
    assert '<select id="theme_filter" name="nouveau_theme"' in page
