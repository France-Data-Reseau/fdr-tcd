"""Écriture en échec pendant une panne : la copie de secours est gardée
(relecture tour 2).

Avant : create, update et update_many invalidaient le cache dans un
``finally``, même quand rien n'avait été écrit (connexion refusée, 502 d'un
proxy) — la copie de secours de la table et de ses tables dépendantes
disparaissait, et la carte passait en 503 pour tous les utilisateurs.
Désormais : écriture confirmée → invalidation ; écriture en échec → copie
« périmée » (relue dès que possible, servie en mode dégradé).

Doubles uniquement (FakeGristApi), données synthétiques.
"""

import threading
from typing import Any

import pytest
import requests

from app.repositories.base import BaseGristRepository, GristError
from app.repositories.cache import TableCache
from app.repositories.types import TABLE_PROJETS, TABLE_USAGES_PROJETS
from app.repositories.usage_projet_repository import GristUsageProjetRepository
from tests.conftest import FakeGristApi


class RepoTest(BaseGristRepository[dict]):
    table_id = "BDD_Test"


class Horloge:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class GristEnPanne(FakeGristApi):
    """Double dont lectures et écritures peuvent échouer : statut HTTP forcé
    (``statuts_forces``) ou connexion refusée (``coupe``)."""

    coupe = False

    def list_records(self, table_id, **kwargs):
        if self.coupe:
            raise requests.ConnectionError("connexion refusée")
        return super().list_records(table_id, **kwargs)

    def add_records(self, table_id, records, **kwargs):
        if self.coupe:
            raise requests.ConnectionError("connexion refusée")
        return super().add_records(table_id, records, **kwargs)

    def update_records(self, table_id, records, **kwargs):
        if self.coupe:
            raise requests.ConnectionError("connexion refusée")
        return super().update_records(table_id, records, **kwargs)


@pytest.fixture
def horloge() -> Horloge:
    return Horloge()


@pytest.fixture
def cache(horloge) -> TableCache:
    return TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)


def _panne(grist: GristEnPanne, nature: str) -> None:
    if nature == "reseau":
        grist.coupe = True
    else:
        grist.statuts_forces["list_records"] = 502
        grist.statuts_forces["add_records"] = 502
        grist.statuts_forces["update_records"] = 502


def _retablir(grist: GristEnPanne) -> None:
    grist.coupe = False
    grist.statuts_forces.clear()


ECRITURES = {
    "create": lambda repo: repo.create({"nom": "Gamma"}),
    "update": lambda repo: repo.update(1, {"nom": "Alpha2"}),
    "update_many": lambda repo: repo.update_many(
        [{"id": 1, "nom": "Alpha2"}, {"id": 2, "nom": "Beta2"}]
    ),
}


@pytest.mark.parametrize("nature", ["reseau", "502"])
@pytest.mark.parametrize("ecriture", sorted(ECRITURES))
def test_ecriture_en_echec_garde_la_copie_de_secours(cache, horloge, nature, ecriture):
    grist = GristEnPanne({"BDD_Test": [{"id": 1, "nom": "Alpha"}, {"id": 2, "nom": "Beta"}]})
    repo = RepoTest(grist, cache)
    copie = repo.list_all()
    horloge.t = 320  # TTL dépassé pendant la panne
    _panne(grist, nature)
    with pytest.raises(GristError):
        ECRITURES[ecriture](repo)
    # Plus fraîche (relecture forcée), mais gardée comme copie de secours
    assert cache.get("BDD_Test") is None
    garde = cache.get_perime("BDD_Test")
    assert garde is not None and garde[0] == copie
    assert repo.list_all() == copie  # mode dégradé intact
    # Grist rétabli : relu aussitôt
    _retablir(grist)
    grist.records["BDD_Test"][0]["nom"] = "Relu"
    assert repo.list_all()[0]["nom"] == "Relu"


@pytest.mark.parametrize("ecriture", sorted(ECRITURES))
def test_ecriture_en_echec_force_la_relecture_meme_avant_le_ttl(cache, ecriture):
    """Une écriture en délai dépassé a pu être appliquée : la copie n'est
    plus servie comme fraîche, Grist est relu au prochain accès."""
    grist = GristEnPanne({"BDD_Test": [{"id": 1, "nom": "Alpha"}, {"id": 2, "nom": "Beta"}]})
    repo = RepoTest(grist, cache)
    repo.list_all()
    grist.statuts_forces["add_records"] = 504
    grist.statuts_forces["update_records"] = 504
    with pytest.raises(GristError):
        ECRITURES[ecriture](repo)
    grist.records["BDD_Test"][0]["nom"] = "Ecrit malgre le 504"
    lectures = len([c for c in grist.calls if c[0] == "list_records"])
    assert repo.list_all()[0]["nom"] == "Ecrit malgre le 504"
    assert len([c for c in grist.calls if c[0] == "list_records"]) == lectures + 1


def test_ecriture_confirmee_supprime_toujours_la_copie(cache, horloge):
    grist = GristEnPanne({"BDD_Test": [{"id": 1, "nom": "Alpha"}]})
    repo = RepoTest(grist, cache)
    repo.list_all()
    repo.update(1, {"nom": "Alpha2"})
    assert cache.get_perime("BDD_Test") is None
    _panne(grist, "502")
    with pytest.raises(GristError):
        repo.list_all()  # jamais la version antérieure à l'écriture confirmée


def test_creation_2xx_a_corps_hors_contrat_compte_comme_ecrite(cache):
    class CreationSansIds(GristEnPanne):
        def add_records(self, table_id, records, **kwargs):
            super().add_records(table_id, records, **kwargs)
            return 200, {"inattendu": "oui"}

    grist = CreationSansIds({"BDD_Test": [{"id": 1}]})
    repo = RepoTest(grist, cache)
    repo.list_all()
    with pytest.raises(GristError):
        repo.create({"nom": "x"})
    assert cache.get_perime("BDD_Test") is None


def test_update_many_succes_partiel_invalide_completement(cache, horloge):
    """Un premier lot écrit puis un second en échec : la table a changé, la
    copie de secours ne doit plus être servie."""

    class SecondLotEnEchec(GristEnPanne):
        lots = 0

        def update_records(self, table_id, records, **kwargs):
            self.lots += 1
            if self.lots == 2:
                return 502, {"error": "proxy"}
            return super().update_records(table_id, records, **kwargs)

    grist = SecondLotEnEchec({"BDD_Test": [{"id": 1, "nom": "A"}, {"id": 2}]})
    repo = RepoTest(grist, cache)
    repo.list_all()
    with pytest.raises(GristError):
        # Deux jeux de champs différents : deux lots
        repo.update_many([{"id": 1, "nom": "A2"}, {"id": 2, "autre": "x"}])
    assert cache.get_perime("BDD_Test") is None


def test_lecture_en_vol_anterieure_a_une_ecriture_en_echec_non_mise_en_cache(cache):
    """Une lecture commencée AVANT l'écriture (peut-être appliquée) ne
    repeuple pas le cache après coup."""
    debut_lecture = threading.Event()
    fin_ecriture = threading.Event()

    class LectureLente(GristEnPanne):
        lente = False

        def list_records(self, table_id, **kwargs):
            reponse = super().list_records(table_id, **kwargs)
            if self.lente:
                debut_lecture.set()
                fin_ecriture.wait(5)
            return reponse

    grist = LectureLente({"BDD_Test": [{"id": 1, "nom": "Avant"}]})
    repo = RepoTest(grist, cache)
    grist.lente = True
    resultat: list[Any] = []
    lecteur = threading.Thread(target=lambda: resultat.append(repo.list_all()))
    lecteur.start()
    assert debut_lecture.wait(5)
    grist.statuts_forces["update_records"] = 504
    with pytest.raises(GristError):
        repo.update(1, {"nom": "Peut-etre ecrit"})
    fin_ecriture.set()
    lecteur.join(5)
    assert resultat == [[{"id": 1, "nom": "Avant"}]]
    assert cache.get("BDD_Test") is None
    assert cache.get_perime("BDD_Test") is None  # rien n'était en cache avant


def test_tables_dependantes_gardent_aussi_leur_copie(cache, horloge):
    """Une saisie d'usage refusée pendant une panne ne supprime pas la copie
    de BDD_Projets (colonnes compilées, dépendante de BDD_UsagesProjets)."""
    grist = GristEnPanne({
        TABLE_USAGES_PROJETS: [{"id": 100, "projet": 10, "cas_usage": 20}],
        TABLE_PROJETS: [{"id": 10, "nom": "Projet"}],
    })
    usages = GristUsageProjetRepository(grist, cache)

    class Projets(BaseGristRepository[dict]):
        table_id = TABLE_PROJETS

    projets = Projets(grist, cache)
    usages.list_all()
    projets.list_all()
    horloge.t = 320
    _panne(grist, "reseau")
    with pytest.raises(GristError):
        usages.update(100, {"avancement": "Emergence"})
    assert cache.get(TABLE_PROJETS) is None
    assert projets.list_all() == [{"id": 10, "nom": "Projet"}]


def test_perimer_puis_stocker_rend_la_copie_fraiche(horloge):
    cache = TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)
    cache.set("T", [{"id": 1}])
    cache.perimer("T")
    assert cache.get("T") is None
    assert cache.get_perime("T") == ([{"id": 1}], 0.0)
    cache.set("T", [{"id": 2}])
    assert cache.get("T") == [{"id": 2}]
    cache.perimer("T")
    cache.invalidate("T")
    assert cache.get_perime("T") is None
    cache.set("T", [{"id": 3}])
    assert cache.get("T") == [{"id": 3}]


def test_perimer_une_table_absente_ne_cree_rien(horloge):
    cache = TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)
    generation = cache.generation("T")
    cache.perimer("T")
    assert cache.get_perime("T") is None
    assert cache.generation("T") != generation
    cache.set("T", [{"id": 1}])
    assert cache.get("T") == [{"id": 1}]
