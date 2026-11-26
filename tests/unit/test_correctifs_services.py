"""Correctifs de l'audit — services métier (tests unitaires).

GeocodeClient (httpx.MockTransport, aucun appel réseau), GeoResolver sans
repli, géocodage à l'écriture de CollectiviteService, valeurs initiales d'un
usage (ProjetService) et normalisation des noms. Données synthétiques.
"""

import asyncio
import logging
import time
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.repositories.base import GristError
from app.repositories.cache import TableCache
from app.repositories.cas_usage_repository import GristCasUsageRepository
from app.repositories.collectivite_repository import GristCollectiviteRepository
from app.repositories.document_repository import GristDocumentRepository
from app.repositories.partenaire_repository import GristPartenaireRepository
from app.repositories.programme_repository import GristProgrammeRepository
from app.repositories.projet_repository import GristProjetRepository
from app.repositories.reference_repository import GristReferenceRepository
from app.repositories.solution_repository import GristSolutionRepository
from app.repositories.usage_projet_repository import GristUsageProjetRepository
from app.services.collectivite_service import CollectiviteService
from app.services.geo_service import GeoResolver
from app.services.geocode_client import GeocodeClient
from app.services.projet_service import ProjetService, _cle_nom
from app.services.types import (
    CasUsageCreationForm,
    CollectiviteForm,
    DocumentForm,
    InscriptionForm,
    PartenaireForm,
    ProgrammeForm,
    ProjetForm,
    SolutionCreationForm,
    UsageProjetForm,
)
from tests.conftest import (
    COLLECTIVITES_TEST,
    DEPARTEMENTS_TEST,
    PROJETS_TEST,
    FakeGristApi,
)

GIRONDE = {"geometry": {"type": "Point", "coordinates": [-0.58, 44.84]},
           "properties": {"context": "33, Gironde, Nouvelle-Aquitaine"}}
CHER = {"geometry": {"type": "Point", "coordinates": [2.39, 47.08]},
        "properties": {"context": "18, Cher, Centre-Val de Loire"}}


def _client(repondre, **options: Any) -> tuple[GeocodeClient, list[httpx.Request]]:
    recues: list[httpx.Request] = []

    def gerer(requete: httpx.Request) -> httpx.Response:
        recues.append(requete)
        return repondre(requete)

    return GeocodeClient(transport=httpx.MockTransport(gerer), **options), recues


def _json(donnees: Any):
    return lambda requete: httpx.Response(200, json=donnees)


# ============================================================
# GeocodeClient
# ============================================================


async def test_resultat_trouve_puis_servi_depuis_le_cache():
    client, recues = _client(_json({"features": [GIRONDE]}))
    assert await client.geocode("1 rue Synthétique") == (44.84, -0.58)
    assert await client.geocode("1 rue Synthétique") == (44.84, -0.58)
    assert len(recues) == 1


async def test_cache_negatif_de_dix_minutes():
    maintenant = [1000.0]
    client, recues = _client(lambda r: httpx.Response(503), horloge=lambda: maintenant[0])
    assert await client.geocode("adresse en panne") is None
    maintenant[0] += 9 * 60
    assert await client.geocode("adresse en panne") is None
    assert len(recues) == 1  # pas de nouvel appel pendant 10 min
    maintenant[0] += 61
    assert await client.geocode("adresse en panne") is None
    assert len(recues) == 2  # nouvel essai après expiration


async def test_absence_de_resultat_aussi_en_cache_negatif():
    maintenant = [0.0]
    client, recues = _client(_json({"features": []}), horloge=lambda: maintenant[0])
    await client.geocode("lieu inconnu")
    await client.geocode("lieu inconnu")
    assert len(recues) == 1
    maintenant[0] += 601
    await client.geocode("lieu inconnu")
    assert len(recues) == 2


@pytest.mark.parametrize(
    "reponse",
    [
        httpx.Response(200, text="<html>maintenance</html>"),  # non JSON
        httpx.Response(200, json=[1, 2, 3]),  # JSON hors contrat
        httpx.Response(200, json={"features": "aucune"}),
        httpx.Response(200, json={"features": [{"properties": {}}]}),  # sans geometry
        httpx.Response(200, json={"features": [{"geometry": {"coordinates": ["a"]}}]}),
        httpx.Response(200, json={"features": [{"geometry": {"coordinates": [999, 999]}}]}),
        httpx.Response(200, json={"features": [None, "x"]}),
        httpx.Response(429, text="trop de requêtes"),
    ],
)
async def test_reponse_inattendue_jamais_d_exception(reponse):
    client, _ = _client(lambda requete: reponse)
    assert await client.geocode("adresse") is None


async def test_feature_sans_geometrie_ignoree_au_profit_de_la_suivante():
    client, _ = _client(_json({"features": [{"properties": {}}, GIRONDE]}))
    assert await client.geocode("adresse") == (44.84, -0.58)


async def test_validation_departementale():
    client, _ = _client(_json({"features": [CHER, GIRONDE]}))
    assert await client.geocode("Saint-Synthétique", expected_dep="33") == (44.84, -0.58)
    assert await client.geocode("Autre requête", expected_dep="75") is None


async def test_delai_borne_par_wait_for():
    async def lent(requete: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"features": [GIRONDE]})

    client = GeocodeClient(timeout_seconds=0.05, transport=httpx.MockTransport(lent))
    debut = time.monotonic()
    assert await client.geocode("adresse lente") is None
    assert time.monotonic() - debut < 2


async def test_delai_compte_l_attente_d_un_creneau():
    """API muette, un seul créneau : la requête en file d'attente échoue aussi
    au bout du délai (pas d'empilement des délais entre chargements)."""
    async def muet(requete: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"features": []})

    client = GeocodeClient(timeout_seconds=0.1, parallelisme=1,
                           transport=httpx.MockTransport(muet))
    debut = time.monotonic()
    resultats = await asyncio.gather(*(client.geocode(f"adresse {i}") for i in range(4)))
    assert resultats == [None] * 4
    assert time.monotonic() - debut < 1


async def test_requetes_identiques_simultanees_partagent_un_appel():
    async def gerer(requete: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)
        return httpx.Response(200, json={"features": [GIRONDE]})

    recues: list[httpx.Request] = []

    async def compter(requete: httpx.Request) -> httpx.Response:
        recues.append(requete)
        return await gerer(requete)

    client = GeocodeClient(transport=httpx.MockTransport(compter))
    resultats = await asyncio.gather(*(client.geocode("1 rue Synthétique") for _ in range(10)))
    assert resultats == [(44.84, -0.58)] * 10
    assert len(recues) == 1


async def test_semaphore_et_client_partages():
    en_cours = 0
    maximum = 0

    async def gerer(requete: httpx.Request) -> httpx.Response:
        nonlocal en_cours, maximum
        en_cours += 1
        maximum = max(maximum, en_cours)
        await asyncio.sleep(0.02)
        en_cours -= 1
        return httpx.Response(200, json={"features": [GIRONDE]})

    client = GeocodeClient(transport=httpx.MockTransport(gerer), parallelisme=5)
    # Deux « chargements de carte » simultanés : un seul plafond pour les deux
    await asyncio.gather(
        asyncio.gather(*(client.geocode(f"adresse A{i}") for i in range(8))),
        asyncio.gather(*(client.geocode(f"adresse B{i}") for i in range(8))),
    )
    assert maximum == 5
    premier, _ = client._ressources()
    second, _ = client._ressources()
    assert premier is second


# ============================================================
# GeoResolver : sans repli (coordonnées à stocker)
# ============================================================


async def _aucun(query, expected_dep=None, municipality=False):
    return None


async def test_sans_repli_ni_prefecture_ni_chef_lieu():
    resolver = GeoResolver(DEPARTEMENTS_TEST)  # type: ignore[arg-type]
    fiche = {"nom": "Ville Synthétique", "num_dep": "33"}
    assert await resolver.resolve(fiche, _aucun) is not None  # préfecture
    assert await resolver.resolve(fiche, _aucun, avec_repli=False) is None
    region = {"nom": "Conseil régional Bretagne"}
    assert await resolver.resolve(region, _aucun) is not None  # chef-lieu
    assert await resolver.resolve(region, _aucun, avec_repli=False) is None


# ============================================================
# CollectiviteService : géocodage à l'écriture (hors route : boucle dédiée)
# ============================================================


def _fake_collectivites() -> FakeGristApi:
    return FakeGristApi({
        "BDD_Collectivites": COLLECTIVITES_TEST,
        "BDD_Departements": DEPARTEMENTS_TEST,
        "BDD_Projets": PROJETS_TEST,
    })


def _service_collectivites(fake: FakeGristApi, geocode: Any) -> CollectiviteService:
    cache = TableCache(ttl_seconds=300)
    return CollectiviteService(
        GristCollectiviteRepository(fake, cache),
        GristProjetRepository(fake, cache),
        GristReferenceRepository(fake, cache),
        geocode=geocode,
    )


def _formulaire(**champs: Any) -> CollectiviteForm:
    valeurs: dict[str, Any] = {"nom": "Commune Synthétique", "departement": 1}
    valeurs.update(champs)
    return CollectiviteForm(**valeurs)


def test_creation_stocke_les_coordonnees_en_texte():
    fake = _fake_collectivites()
    client, _ = _client(_json({"features": [GIRONDE]}))
    nouvel_id = _service_collectivites(fake, client).create(
        _formulaire(adresse="1 rue Synthétique")
    )
    cree = next(r for r in fake.records["BDD_Collectivites"] if r["id"] == nouvel_id)
    assert (cree["latitude"], cree["longitude"]) == ("44.84", "-0.58")
    for formule in ("num_dep", "region"):
        assert formule not in cree


def test_geocodeur_defaillant_n_empeche_pas_l_ecriture(caplog):
    class GeocodeurCasse:
        async def geocode(self, *args: Any, **kwargs: Any):
            raise RuntimeError("panne imprévue")

    fake = _fake_collectivites()
    with caplog.at_level(logging.WARNING):
        nouvel_id = _service_collectivites(fake, GeocodeurCasse()).create(
            _formulaire(adresse="2 rue Synthétique")
        )
    cree = next(r for r in fake.records["BDD_Collectivites"] if r["id"] == nouvel_id)
    assert "latitude" not in cree
    assert "GEOCODAGE_ECRITURE_IMPOSSIBLE" in caplog.text


def test_sans_client_de_geocodage_coordonnees_jamais_touchees():
    fake = _fake_collectivites()
    service = _service_collectivites(fake, None)
    service.update(5, _formulaire(nom="Ville Exemple", adresse="Nouvelle adresse"))
    record = next(r for r in fake.records["BDD_Collectivites"] if r["id"] == 5)
    assert (record["latitude"], record["longitude"]) == ("44.85", "-0.58")


def test_correction_manuelle_dans_grist_non_ecrasee_malgre_le_cache():
    """Régression corrigée : fiche sans coordonnées EN CACHE ; un
    administrateur les saisit à la main dans Grist ; un éditeur enregistre la
    fiche (adresse inchangée) moins de 5 min après : la décision se prend sur
    la fiche relue dans Grist, la correction manuelle est conservée."""
    fake = _fake_collectivites()
    record = next(r for r in fake.records["BDD_Collectivites"] if r["id"] == 5)
    record.update({"latitude": "", "longitude": "", "adresse": "1 rue Synthétique"})
    client, recues = _client(_json({"features": [GIRONDE]}))
    service = _service_collectivites(fake, client)
    service._collectivites.list_all()  # cache chaud : sans coordonnées
    record.update({"latitude": "45.123456", "longitude": "-1.654321"})  # saisie Grist
    service.update(5, _formulaire(nom="Ville Exemple", adresse="1 rue Synthétique"))
    assert (record["latitude"], record["longitude"]) == ("45.123456", "-1.654321")
    assert recues == []
    ecriture = [c for c in fake.calls if c[0] == "update_records"][-1][2][0]
    assert "latitude" not in ecriture and "longitude" not in ecriture


def test_relecture_impossible_enregistre_sans_toucher_aux_coordonnees(caplog):
    """Relecture fraîche en échec : la fiche est enregistrée, les
    coordonnées laissées telles quelles (un échec de géocodage n'empêche
    jamais l'enregistrement)."""
    fake = _fake_collectivites()
    client, recues = _client(_json({"features": [GIRONDE]}))
    service = _service_collectivites(fake, client)

    def relecture_en_panne(record_id: int):
        raise GristError("Échec lecture (503)", 503)

    service._collectivites.get_frais = relecture_en_panne  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        service.update(5, _formulaire(nom="Ville Renommée", adresse="Nouvelle adresse"))
    record = next(r for r in fake.records["BDD_Collectivites"] if r["id"] == 5)
    assert record["nom"] == "Ville Renommée"
    assert (record["latitude"], record["longitude"]) == ("44.85", "-0.58")
    assert recues == []
    assert "GEOCODAGE_ECRITURE_IMPOSSIBLE collectivite=5" in caplog.text


# ============================================================
# ProjetService : valeurs initiales d'un usage, noms
# ============================================================


def _service_projets(fake: FakeGristApi) -> ProjetService:
    cache = TableCache(ttl_seconds=300)
    return ProjetService(
        GristProjetRepository(fake, cache),
        GristCollectiviteRepository(fake, cache),
        GristReferenceRepository(fake, cache),
        GristCasUsageRepository(fake, cache),
        GristPartenaireRepository(fake, cache),
        GristProgrammeRepository(fake, cache),
        GristDocumentRepository(fake, cache),
        GristUsageProjetRepository(fake, cache),
        GristSolutionRepository(fake, cache),
    )


def _projet_fige() -> FakeGristApi:
    projet = {**PROJETS_TEST[1], "avancement": "Exploitation partielle",
              "connectivites": ["L", 71], "solutions": ["L", 90]}
    return FakeGristApi({
        "BDD_Projets": [projet],
        "BDD_UsagesProjets": [],
        "BDD_Connectivites": [{"id": 71, "nom": "5G"}],
        "BDD_Solutions": [{"id": 90, "nom": "Plateforme Synthétique"}],
    })


def test_valeurs_initiales_projet_sans_aucun_usage():
    service = _service_projets(_projet_fige())
    assert service._valeurs_initiales(11) == {
        "avancement": "Exploitation partielle",
        "solutions": ["L", 90],
        "connectivites": ["L", 71],
    }


def test_historique_perime_des_qu_une_ligne_d_usage_existe():
    """Une ligne d'usage « orpheline » (cas retiré du projet) SANS saisie : les
    valeurs v1 ne ressuscitent pas, l'usage part vide."""
    fake = _projet_fige()
    fake.records["BDD_UsagesProjets"] = [{"id": 300, "projet": 11, "cas_usage": 99}]
    assert _service_projets(fake)._valeurs_initiales(11) == {}


def test_valeurs_initiales_reprennent_l_orphelin_le_plus_recent():
    """Cas retirés du projet (lignes conservées) : le nouvel usage reprend la
    DERNIÈRE ligne (id le plus grand) — la dernière saisie, ou la copie des
    valeurs v1 d'un cas ajouté puis retiré par mégarde."""
    fake = _projet_fige()
    fake.records["BDD_Connectivites"].append({"id": 70, "nom": "LoRaWAN"})
    fake.records["BDD_UsagesProjets"] = [
        {"id": 300, "projet": 11, "cas_usage": 98, "avancement": "Emergence",
         "connectivites": ["L", 70], "solutions": [], "departements": ["L", 1]},
        {"id": 301, "projet": 11, "cas_usage": 99, "avancement": "Expérimentation",
         "connectivites": ["L", 71, 777777], "solutions": ["L", 90],
         "departements": ["L", 1]},
    ]
    assert _service_projets(fake)._valeurs_initiales(11) == {
        "avancement": "Expérimentation",
        "solutions": ["L", 90],
        "connectivites": ["L", 71],  # référence disparue écartée, pas de départements
    }


def test_valeurs_initiales_vides_si_un_cas_lie_a_son_usage():
    """Une ligne d'usage d'un cas ENCORE lié existe : usage vide (« à
    compléter »), quelles que soient les lignes orphelines."""
    fake = _projet_fige()
    fake.records["BDD_CasUsages"] = [{"id": 22, "nom": "Cas lié", "projets": ["L", 11]}]
    fake.records["BDD_UsagesProjets"] = [
        {"id": 300, "projet": 11, "cas_usage": 22, "avancement": "Emergence"},
        {"id": 301, "projet": 11, "cas_usage": 99, "avancement": "Expérimentation"},
    ]
    assert _service_projets(fake)._valeurs_initiales(11) == {}


def test_valeurs_initiales_lecture_impossible_journalisee(caplog):
    service = _service_projets(_projet_fige())

    def lecture_en_echec(projet_id: int):
        raise GristError("Échec lecture (504)", 504)

    service._usages.for_projet_frais = lecture_en_echec  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        assert service._valeurs_initiales(11) == {}
    assert "VALEURS_INITIALES_INDISPONIBLES projet=11" in caplog.text


def test_valeurs_initiales_n_avalent_plus_les_erreurs_de_programmation():
    service = _service_projets(_projet_fige())

    def bogue(projet_id: int):
        raise TypeError("bogue")

    service._usages.for_projet_frais = bogue  # type: ignore[method-assign]
    with pytest.raises(TypeError):
        service._valeurs_initiales(11)


@pytest.mark.parametrize(
    ("modele", "champ", "autres"),
    [
        (InscriptionForm, "prenom", {"nom": "N", "email": "a@exemple.fr"}),
        (CollectiviteForm, "nom", {}),
        (ProjetForm, "nom", {}),
        (CasUsageCreationForm, "nom", {}),
        (PartenaireForm, "nom", {}),
        (ProgrammeForm, "nom", {}),
        (DocumentForm, "titre", {}),
        (SolutionCreationForm, "nom", {}),
    ],
)
def test_validateur_de_nettoyage_partage(modele, champ, autres):
    """Un seul validateur (TexteNettoye / TexteCompacte) : espaces retirés
    avant validation, saisie blanche refusée pour un champ obligatoire."""
    assert getattr(modele(**{champ: "  Valeur  ", **autres}), champ) == "Valeur"
    with pytest.raises(ValidationError):
        modele(**{champ: "   ", **autres})


def test_nettoyage_des_champs_facultatifs_et_compaction():
    assert UsageProjetForm(nom=" a ", description=" b ", avancement=" Emergence ").model_dump(
        include={"nom", "description", "avancement"}
    ) == {"nom": "a", "description": "b", "avancement": "Emergence"}
    assert CollectiviteForm(nom="x", statut=" S ", adresse=" 1 rue ").adresse == "1 rue"
    assert SolutionCreationForm(nom="  Plate   forme ").nom == "Plate forme"


def test_cle_de_nom_ignore_casse_accents_et_espaces():
    assert _cle_nom("  Éclairage   INTELLIGENT ") == _cle_nom("eclairage intelligent")
    assert _cle_nom("Télérelève") == _cle_nom("telereleve")
    assert _cle_nom("Capteurs") != _cle_nom("Capteur")
    assert _cle_nom(None) == ""
