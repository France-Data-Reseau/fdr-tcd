"""Usages par projet : repository, formulaire, cohérence migration ↔ appli."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.emojis import EMOJI_PAR_DEFAUT, emoji_cas_usage, normaliser
from app.repositories.base import GristError
from app.repositories.types import AVANCEMENTS, TABLE_USAGES_PROJETS
from app.repositories.usage_projet_repository import GristUsageProjetRepository
from app.services.types import (
    SolutionCreationForm,
    UsageProjetForm,
    avancement_depuis_niveau,
    niveau_avancement,
)
from scripts.check_grist_schema import SCHEMA_ATTENDU
from scripts.migration_usages_projets import (
    COLONNES_PROJETS,
    COLONNES_USAGES,
    FORMULE_AVANCEMENT,
    ORDRE_AVANCEMENT,
    usages_a_creer,
)

# --- Repository -------------------------------------------------------------


@pytest.fixture
def repo(fake_grist, cache):
    fake_grist.records[TABLE_USAGES_PROJETS] = [
        {"id": 1, "projet": 10, "cas_usage": 20},
        {"id": 2, "projet": 11, "cas_usage": 20},
    ]
    return GristUsageProjetRepository(fake_grist, cache)


def test_find_par_couple_et_for_projet(repo):
    trouve = repo.find(10, 20)
    assert trouve is not None and trouve["id"] == 1
    assert repo.find(10, 21) is None
    assert [u["id"] for u in repo.for_projet(11)] == [2]


def test_table_absente_donne_une_liste_vide(fake_grist, cache):
    """Document pas encore migré : pas de plantage de la fiche ni de la carte."""
    fake_grist.statuts_forces["list_records"] = 404
    assert GristUsageProjetRepository(fake_grist, cache).list_all() == []


def test_autre_erreur_grist_remonte(fake_grist, cache):
    fake_grist.statuts_forces["list_records"] = 500
    with pytest.raises(GristError):
        GristUsageProjetRepository(fake_grist, cache).list_all()


# --- Formulaire ---------------------------------------------------------------


def test_avancement_hors_liste_refuse():
    with pytest.raises(ValidationError):
        UsageProjetForm(avancement="Abandonné")


def test_avancement_vide_accepte_et_nettoye():
    assert UsageProjetForm().avancement == ""
    assert UsageProjetForm(avancement="  Emergence ").avancement == "Emergence"


def test_ids_positifs_et_dedoublonnes():
    formulaire = UsageProjetForm(connectivites=[70, 0, -1, 70, 71])
    assert formulaire.connectivites == [70, 71]


def test_nom_et_description_nettoyes():
    formulaire = UsageProjetForm(nom="  Lampadaires ", description=" texte  ")
    assert (formulaire.nom, formulaire.description) == ("Lampadaires", "texte")
    with pytest.raises(ValidationError):
        UsageProjetForm(nom="x" * 201)


def test_curseur_d_avancement():
    assert avancement_depuis_niveau(0) == ""
    assert [avancement_depuis_niveau(n) for n in range(1, 6)] == list(AVANCEMENTS)
    for hors_bornes in (-1, 6):
        with pytest.raises(ValueError):
            avancement_depuis_niveau(hors_bornes)
    for n in range(6):
        assert niveau_avancement(avancement_depuis_niveau(n)) == n
    assert niveau_avancement("Abandonné") == 0


def test_nouvelle_solution_nettoyee_et_nom_obligatoire():
    formulaire = SolutionCreationForm(nom="  Supervision   LoRa ", type=" LNS ")
    assert (formulaire.nom, formulaire.type) == ("Supervision LoRa", "LNS")
    with pytest.raises(ValidationError):
        SolutionCreationForm(nom="   ")


# --- Emojis des cas d'usage ---------------------------------------------------


@pytest.mark.parametrize(
    ("cas", "attendu"),
    [
        # Table de référence, quelle que soit la typographie du nom Grist
        ({"nom": "Pilotage de l'éclairage public à l'armoire et/ou au point lumineux"}, "💡"),
        ({"nom": "Mesure du niveau de bruit et des nuisances sonores"}, "🔊"),  # pas 💧
        ({"nom": "Pilotage de la signalisation routière et des feux tricolores"}, "🚦"),
        ({"nom": "Valorisation du patrimoine culturel  "}, "🏰"),  # espaces en trop
        ({"nom": "Mesure de la qualité de l'air intérieur (température, humidité, CO2)"},
         "🌡️"),  # apostrophe droite au lieu de ’
        ({"nom": "MESURE DU NIVEAU DE REMPLISSAGE DES POUBELLES ET DES PAV"}, "🚮"),
        # Saisie Grist prioritaire sur la référence
        ({"nom": "Télérelève des compteurs individuels", "emoji": " 🔢 "}, "🔢"),
        # Saisie Grist trop longue (texte, pas un emoji) : ignorée
        ({"nom": "Télérelève des compteurs individuels", "emoji": "x" * 40}, "🚰"),
        # Saisie Grist qui n'est pas un emoji (mot, balise) : ignorée
        ({"nom": "Télérelève des compteurs individuels", "emoji": "<img src=x>"}, "🚰"),
        ({"nom": "Télérelève des compteurs individuels", "emoji": "eau"}, "🚰"),
        # Cas d'usage inconnu : emoji de son thème, sinon 📋
        ({"nom": "Nouveau cas", "theme": ["L", "Gestion des déchets"]}, "♻️"),
        ({"nom": "Nouveau cas", "theme": ["L", "Thème inconnu"]}, EMOJI_PAR_DEFAUT),
        ({"nom": ""}, EMOJI_PAR_DEFAUT),
        (None, EMOJI_PAR_DEFAUT),
    ],
)
def test_emoji_cas_usage(cas, attendu):
    assert emoji_cas_usage(cas) == attendu


def test_normalisation_des_noms():
    assert normaliser("  Évaluation  de l’Espace ") == "evaluation de l'espace"


def test_la_carte_n_a_plus_sa_propre_table_d_emojis():
    """Source unique : la carte reçoit les emojis de l'API (plus de table JS
    à garder synchronisée)."""
    js = (Path(__file__).resolve().parents[2] / "static/js/restitution.js").read_text(
        encoding="utf-8"
    )
    assert "CAS_EMOJI" not in js
    assert "cas_usages_emojis" in js


def test_script_emojis_ne_remplace_jamais_une_saisie():
    from scripts.emojis_cas_usages import a_remplir

    cas = [
        {"id": 1, "nom": "Télérelève des compteurs individuels", "emoji": "🔢"},
        {"id": 2, "nom": "Télérelève des compteurs individuels", "emoji": ""},
        {"id": 3, "nom": "Cas sans référence"},
        {"id": 4, "nom": ""},
    ]
    mises_a_jour, sans_reference = a_remplir(cas)
    assert mises_a_jour == [{"id": 2, "fields": {"emoji": "🚰"}}]
    assert sans_reference == ["Cas sans référence"]


# --- Migration : calcul des usages à créer -----------------------------------

_PROJETS = {
    1: {"id": 1, "avancement": "Emergence", "connectivites": ["L", 70],
        "solutions": ["L", 90], "departements": ["L", 33]},
    2: {"id": 2, "avancement": "Exploitation nominale", "connectivites": ["L", 71],
        "solutions": [], "departements": []},
}
_CAS = [
    {"id": 20, "projets": ["L", 1, 2]},
    {"id": 21, "projets": ["L", 2, 99]},  # 99 : projet inexistant
]


def test_premiere_migration_reprend_l_historique_sans_departements():
    a_creer = usages_a_creer(_PROJETS, _CAS, [])
    assert len(a_creer) == 3  # (1,20) (2,20) (2,21) ; projet 99 ignoré
    premier = next(u for u in a_creer if u["projet"] == 1)
    assert premier == {"projet": 1, "cas_usage": 20, "avancement": "Emergence",
                       "connectivites": ["L", 70], "solutions": ["L", 90]}
    assert all("departements" not in u for u in a_creer)


def test_relance_sur_projet_deja_migre_cree_un_usage_vide():
    """Le projet 2 a déjà un usage (édité depuis en V2) : ses colonnes
    historiques sont périmées, l'usage manquant est créé vide."""
    existants = [{"projet": 2, "cas_usage": 20, "avancement": "Emergence"}]
    a_creer = usages_a_creer(_PROJETS, _CAS, existants)
    manquant = next(u for u in a_creer if u["projet"] == 2)
    assert manquant == {"projet": 2, "cas_usage": 21}
    assert not [u for u in a_creer if u["projet"] == 2 and u["cas_usage"] == 20]


def test_avancement_hors_liste_non_repris():
    projets = {1: {**_PROJETS[1], "avancement": "Valeur v1 inconnue"}}
    (usage,) = usages_a_creer(projets, [{"id": 20, "projets": ["L", 1]}], [])
    assert usage["avancement"] == ""


def test_formules_ignorent_les_usages_orphelins():
    """Un usage dont le cas d'usage n'est plus lié au projet ne compte plus."""
    for cid, _, _, formule in COLONNES_PROJETS:
        if cid in ("connectivites_compilees", "solutions_compilees",
                   "departements_compiles", "avancement_compile"):
            assert "u.cas_usage.projets" in (formule or ""), cid


# --- Cohérence migration ↔ application ↔ contrôle de schéma -----------------


def test_ordre_de_maturite_identique_partout():
    assert tuple(ORDRE_AVANCEMENT) == AVANCEMENTS
    for valeur in AVANCEMENTS:
        assert valeur in FORMULE_AVANCEMENT


def test_controle_de_schema_couvre_la_migration():
    assert {c[0] for c in COLONNES_USAGES} == SCHEMA_ATTENDU[TABLE_USAGES_PROJETS]
    assert {c[0] for c in COLONNES_PROJETS} <= SCHEMA_ATTENDU["BDD_Projets"]
