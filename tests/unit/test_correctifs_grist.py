"""Robustesse de l'accès Grist (audit du 2026-11-25) — tests de non-régression.

- RefList : relecture fraîche et verrou par table (aucune liaison écrasée) ;
- lecture unique par table, générations du cache ;
- forme des réponses contrôlée avant mise en cache ;
- mode dégradé (copie de secours sur panne réseau ou 5xx) ;
- session HTTP : pas de relance sur délai de lecture, attente du pool bornée ;
- client pygrister et fabriques thread-safe.

Doubles uniquement : FakeGristApi (conftest) ou serveur HTTP local sur
127.0.0.1. Données synthétiques.
"""

import logging
import socket
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import requests
from pygrister.config import Configurator
from requests.adapters import BaseAdapter
from requests.models import Response

from app import dependencies
from app.core.config import Settings
from app.repositories.base import BaseGristRepository, EnregistrementIntrouvable, GristError
from app.repositories.cache import TableCache
from app.repositories.cas_usage_repository import GristCasUsageRepository
from app.repositories.grist_session import (
    AdaptateurPoolBorne,
    ApiCallerParThread,
    RetrySansDelaiDeLecture,
    build_grist_api,
)
from app.repositories.partenaire_repository import GristPartenaireRepository
from app.repositories.programme_repository import GristProgrammeRepository
from app.repositories.reference_repository import _TableReader
from app.repositories.usage_projet_repository import GristUsageProjetRepository
from tests.conftest import (
    CAS_USAGES_TEST,
    PARTENAIRES_TEST,
    PROGRAMMES_TEST,
    USAGES_PROJETS_TEST,
    FakeGristApi,
)


class RepoTest(BaseGristRepository[dict]):
    table_id = "BDD_Test"


class FausseHorloge:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _projets(fake: FakeGristApi, table: str, record_id: int) -> Any:
    return next(r for r in fake.records[table] if r["id"] == record_id)["projets"]


@contextmanager
def _commutation_rapide() -> Iterator[None]:
    """Commutation de threads très fréquente : rend les courses visibles."""
    precedent = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    try:
        yield
    finally:
        sys.setswitchinterval(precedent)


# ---------------------------------------------------------------------------
# 1. RefList : relecture fraîche + verrou par table
# ---------------------------------------------------------------------------


@pytest.fixture
def repo(fake_grist, cache):
    fake_grist.records["BDD_Test"] = [
        {"id": 1, "nom": "Alpha", "refs": ["L", 2, 3]},
        {"id": 2, "nom": "Beta"},
    ]
    return RepoTest(fake_grist, cache)


def test_add_to_reflist_relit_sans_cache_et_garde_l_ajout_externe(repo, fake_grist):
    """Calqué sur remove_from_reflist : un ajout fait HORS de l'application
    (v1, interface Grist) pendant que le cache est chaud n'est pas écrasé."""
    repo.list_all()  # version en cache : refs = [2, 3]
    fake_grist.records["BDD_Test"][0]["refs"] = ["L", 2, 3, 77]
    assert repo.add_to_reflist(1, "refs", 9) is True
    assert fake_grist.records["BDD_Test"][0]["refs"] == ["L", 2, 3, 77, 9]


def test_add_to_reflist_ne_ressuscite_pas_un_retrait_externe(repo, fake_grist):
    repo.list_all()  # refs = [2, 3] en cache
    fake_grist.records["BDD_Test"][0]["refs"] = ["L", 2]  # 3 retiré hors application
    repo.add_to_reflist(1, "refs", 9)
    assert fake_grist.records["BDD_Test"][0]["refs"] == ["L", 2, 9]


def test_add_to_reflist_deja_present_renvoie_false(repo, fake_grist):
    assert repo.add_to_reflist(1, "refs", 2) is False
    assert not [c for c in fake_grist.calls if c[0] == "update_records"]


def test_reflist_record_introuvable(repo):
    with pytest.raises(EnregistrementIntrouvable) as excinfo:
        repo.add_to_reflist(42, "refs", 2)
    assert excinfo.value.status == 404
    assert isinstance(excinfo.value, GristError)  # contrat inchangé pour les appelants


@pytest.fixture
def fake_liaisons():
    return FakeGristApi({
        "BDD_CasUsages": CAS_USAGES_TEST,
        "BDD_Partenaires": PARTENAIRES_TEST,
        "BDD_Programmes": PROGRAMMES_TEST,
    })


def test_link_cas_usage_decide_sur_une_relecture_fraiche(fake_liaisons, cache):
    """Pré-contrôle frais : le cache dit « déjà lié » mais le lien a été
    retiré hors de l'application → la liaison est bien refaite."""
    cas = GristCasUsageRepository(fake_liaisons, cache)
    cas.list_all()  # cache : cas 20 lié au projet 10
    next(r for r in fake_liaisons.records["BDD_CasUsages"] if r["id"] == 20)["projets"] = ["L"]
    assert cas.link_to_projet(20, 10) is True
    assert _projets(fake_liaisons, "BDD_CasUsages", 20) == ["L", 10]
    # Déjà lié (donnée fraîche) : pas d'écriture
    assert cas.link_to_projet(20, 10) is False
    # Cas inconnu, même absent du cache
    assert cas.link_to_projet(999, 10) is False


def test_link_cas_usage_cree_hors_application_apres_mise_en_cache(fake_liaisons, cache):
    cas = GristCasUsageRepository(fake_liaisons, cache)
    cas.list_all()
    fake_liaisons.records["BDD_CasUsages"].append({"id": 23, "nom": "Nouveau", "projets": []})
    assert cas.link_to_projet(23, 10) is True


def test_unlink_cas_usage_inconnu_ou_non_lie(fake_liaisons, cache):
    cas = GristCasUsageRepository(fake_liaisons, cache)
    assert cas.unlink_from_projet(999, 10) is False
    assert cas.unlink_from_projet(21, 10) is False


@pytest.mark.parametrize(
    ("repository", "table", "record_id", "initial"),
    [
        (GristPartenaireRepository, "BDD_Partenaires", 30, ["L", 10]),
        (GristProgrammeRepository, "BDD_Programmes", 40, ["L"]),
        (GristCasUsageRepository, "BDD_CasUsages", 22, ["L", 11]),
    ],
)
def test_liaisons_gardent_les_ajouts_externes(
    fake_liaisons, cache, repository, table, record_id, initial
):
    """Sonde 6 : la v1 (ou l'interface Grist) ajoute le projet 99, puis la V2
    lie le projet 12 avec un cache chaud → le 99 n'est plus effacé."""
    repo = repository(fake_liaisons, cache)
    repo.list_all()
    externe = [*initial, 99]
    next(r for r in fake_liaisons.records[table] if r["id"] == record_id)["projets"] = externe
    assert repo.link_to_projet(record_id, 12) is True
    assert _projets(fake_liaisons, table, record_id) == [*externe, 12]


@pytest.mark.parametrize("repository", [GristPartenaireRepository, GristProgrammeRepository])
def test_liaison_partenaire_programme_inconnu(fake_liaisons, cache, repository):
    assert repository(fake_liaisons, cache).link_to_projet(999, 10) is False


class GristPatchLent(FakeGristApi):
    """PATCH lent : sans verrou, deux liaisons concurrentes partent du même état."""

    def update_records(self, table_id, records, **kwargs):
        time.sleep(0.1)
        return super().update_records(table_id, records, **kwargs)


def test_liaisons_concurrentes_ne_s_ecrasent_pas(cache):
    """Sonde 5 : deux éditeurs lient le même cas à deux projets en même temps."""
    fake = GristPatchLent({"BDD_CasUsages": CAS_USAGES_TEST})
    cas = GristCasUsageRepository(fake, cache)
    cas.list_all()
    depart = threading.Barrier(2)

    def lier(projet_id: int) -> None:
        depart.wait()
        cas.link_to_projet(20, projet_id)

    fils = [threading.Thread(target=lier, args=(p,)) for p in (11, 12)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    projets = _projets(fake, "BDD_CasUsages", 20)
    assert projets[0] == "L" and sorted(projets[1:]) == [10, 11, 12]


class GristLecturePausable(FakeGristApi):
    """La lecture du thread « lecteur » prend son instantané puis attend :
    sa réponse arrive APRÈS une écriture concurrente."""

    def __init__(self, records):
        super().__init__(records)
        self.lecteur: threading.Thread | None = None
        self.reprendre = threading.Event()
        self.instantane_pris = threading.Event()

    def list_records(self, table_id, **kwargs):
        resultat = super().list_records(table_id, **kwargs)
        if threading.current_thread() is self.lecteur:
            self.instantane_pris.set()
            self.reprendre.wait(5)
        return resultat


def test_lecture_lente_anterieure_a_une_ecriture_ne_repeuple_pas_le_cache(cache):
    """Sonde 4 : une lecture commencée avant une liaison et terminée après ne
    doit pas remettre en cache l'état antérieur (sinon la liaison suivante,
    faite depuis ce cache, effacerait la première)."""
    fake = GristLecturePausable({"BDD_CasUsages": CAS_USAGES_TEST})
    cas = GristCasUsageRepository(fake, cache)
    lecteur = threading.Thread(target=cas.list_all)
    fake.lecteur = lecteur
    lecteur.start()
    assert fake.instantane_pris.wait(5)
    assert cas.link_to_projet(21, 10) is True  # éditeur A
    fake.reprendre.set()
    lecteur.join()
    cas_21 = cas.get(21)
    assert cas_21 is not None and cas_21.get("projets") == ["L", 10]  # pas l'état périmé
    assert cas.link_to_projet(21, 11) is True  # éditeur B
    assert _projets(fake, "BDD_CasUsages", 21) == ["L", 10, 11]


# ---------------------------------------------------------------------------
# 2. Cache : générations, lecture unique par table, copie de secours
# ---------------------------------------------------------------------------


def test_set_refuse_une_generation_perimee():
    cache = TableCache(ttl_seconds=300)
    jeton = cache.generation("T")
    cache.invalidate("T")
    assert cache.set("T", [{"id": 1}], generation=jeton) is False
    assert cache.get("T") is None
    assert cache.set("T", [{"id": 2}], generation=cache.generation("T")) is True
    cache.invalidate_all()
    assert cache.generation("T") != jeton


def test_copie_de_secours_apres_expiration():
    horloge = FausseHorloge()
    cache = TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)
    cache.set("T", [{"id": 1}])
    horloge.t = 301
    assert cache.get("T") is None  # plus fraîche
    assert cache.get_perime("T") == ([{"id": 1}], 301)
    horloge.t = 3600
    assert cache.get_perime("T") is None  # trop vieille
    horloge.t = 10
    cache.invalidate("T")  # une écriture supprime aussi la copie de secours
    assert cache.get_perime("T") is None


def test_copie_de_secours_desactivee_par_defaut():
    horloge = FausseHorloge()
    cache = TableCache(ttl_seconds=300, clock=horloge)
    cache.set("T", [{"id": 1}])
    horloge.t = 301
    assert cache.get_perime("T") is None


def test_obtenir_une_seule_lecture_pour_les_appels_concurrents():
    cache = TableCache(ttl_seconds=300)
    appels = []

    def charger() -> list[dict]:
        appels.append(1)
        time.sleep(0.2)
        return [{"id": 1}]

    depart = threading.Barrier(20)
    resultats: list[list[dict]] = []

    def lire() -> None:
        depart.wait()
        resultats.append(cache.obtenir("T", charger))

    fils = [threading.Thread(target=lire) for _ in range(20)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    assert len(appels) == 1
    assert len(resultats) == 20 and all(r == [{"id": 1}] for r in resultats)
    assert cache.get("T") == [{"id": 1}]


def test_obtenir_partage_l_erreur_sans_rejouer_la_panne():
    """Grist muet : les appels en attente reçoivent l'erreur du meneur au lieu
    de rejouer chacun le délai, en série."""
    cache = TableCache(ttl_seconds=300)
    appels = []

    def charger() -> list[dict]:
        appels.append(1)
        time.sleep(0.2)
        raise GristError("Service de données indisponible (lecture)", reseau=True)

    depart = threading.Barrier(10)
    erreurs: list[BaseException] = []

    def lire() -> None:
        depart.wait()
        try:
            cache.obtenir("T", charger)
        except GristError as exc:
            erreurs.append(exc)

    debut = time.monotonic()
    fils = [threading.Thread(target=lire) for _ in range(10)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    assert len(appels) == 1
    assert len(erreurs) == 10
    assert all(isinstance(e, GristError) and e.reseau for e in erreurs)
    assert time.monotonic() - debut < 1.5  # pas 10 × 0,2 s
    assert cache.get("T") is None


def test_obtenir_ne_rejoint_pas_une_lecture_anterieure_a_l_invalidation():
    cache = TableCache(ttl_seconds=300)
    lecture_lancee = threading.Event()
    liberer = threading.Event()

    def charger_ancien() -> list[dict]:
        lecture_lancee.set()
        liberer.wait(5)
        return [{"id": 1, "v": "ancien"}]

    fil = threading.Thread(target=cache.obtenir, args=("T", charger_ancien))
    fil.start()
    assert lecture_lancee.wait(5)
    cache.invalidate("T")  # écriture pendant la lecture
    # Un appel postérieur à l'invalidation mène sa propre lecture
    assert cache.obtenir("T", lambda: [{"id": 1, "v": "nouveau"}]) == [{"id": 1, "v": "nouveau"}]
    liberer.set()
    fil.join()
    assert cache.get("T") == [{"id": 1, "v": "nouveau"}]  # l'ancienne n'a pas écrasé


def test_attente_bornee_d_une_lecture_concurrente():
    """Garde-fou : un appel en attente n'attend pas indéfiniment le meneur."""
    cache = TableCache(ttl_seconds=300, attente_lecture_seconds=0.2)
    liberer = threading.Event()

    class GristBloque(FakeGristApi):
        def list_records(self, table_id, **kwargs):
            liberer.wait(5)
            return super().list_records(table_id, **kwargs)

    grist = GristBloque({"BDD_Test": [{"id": 1}]})
    meneur = threading.Thread(target=RepoTest(grist, cache).list_all)
    meneur.start()
    time.sleep(0.05)
    try:
        with pytest.raises(GristError) as excinfo:
            RepoTest(grist, cache).list_all()
        assert excinfo.value.reseau
    finally:
        liberer.set()
        meneur.join()


class GristLent(FakeGristApi):
    def __init__(self, records):
        super().__init__(records)
        self._verrou = threading.Lock()

    def list_records(self, table_id, **kwargs):
        time.sleep(0.2)
        with self._verrou:
            return super().list_records(table_id, **kwargs)


def test_list_all_coalesce_les_lectures_d_une_meme_table(cache):
    """Sonde 3 : 30 requêtes sur cache froid → UNE lecture Grist par table."""
    grist = GristLent({"BDD_Test": [{"id": 1}], "BDD_Autre": [{"id": 2}]})
    depart = threading.Barrier(30)

    def lire(table: str) -> None:
        depart.wait()
        _TableReader[dict](table, grist, cache).list_all()

    fils = [
        threading.Thread(target=lire, args=("BDD_Test" if i % 2 else "BDD_Autre",))
        for i in range(30)
    ]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    lectures = sorted(c[1] for c in grist.calls if c[0] == "list_records")
    assert lectures == ["BDD_Autre", "BDD_Test"]


# ---------------------------------------------------------------------------
# 3. Forme des réponses (sonde 7)
# ---------------------------------------------------------------------------


class GristHorsContrat(FakeGristApi):
    def __init__(self, records, reponse):
        super().__init__(records)
        self.reponse = reponse

    def list_records(self, table_id, **kwargs):
        self.calls.append(("list_records", table_id))
        if isinstance(self.reponse, Exception):
            raise self.reponse
        return 200, self.reponse


@pytest.mark.parametrize(
    "reponse",
    [
        {"error": "pas de records"},  # dict sans « records » (pygrister le renvoie tel quel)
        "<html><body>Connexion requise</body></html>",  # page HTML en 200
        [1, 2, 3],  # liste d'éléments qui ne sont pas des records
        [{"nom": "sans id"}],
        TypeError("string indices must be integers"),  # pygrister sur une réponse texte
        ValueError("JSON invalide"),
    ],
)
def test_reponse_hors_contrat_donne_grist_error_sans_mise_en_cache(cache, reponse):
    grist = GristHorsContrat({}, reponse)
    repo = RepoTest(grist, cache)
    with pytest.raises(GristError) as excinfo:
        repo.list_all()
    assert "doc-factice" not in str(excinfo.value)
    assert not excinfo.value.transitoire  # jamais de copie de secours sur ce cas
    assert cache.get("BDD_Test") is None
    assert cache.get_perime("BDD_Test") is None


def test_creation_hors_contrat_donne_grist_error(cache):
    class GristCreationBizarre(FakeGristApi):
        def add_records(self, table_id, records, **kwargs):
            return 200, {"records": "?"}

    with pytest.raises(GristError):
        RepoTest(GristCreationBizarre({"BDD_Test": []}), cache).create({"nom": "x"})


def test_erreur_imprevue_du_client_convertie(cache):
    class GristKeyError(FakeGristApi):
        def add_records(self, table_id, records, **kwargs):
            raise KeyError("records")

    with pytest.raises(GristError):
        RepoTest(GristKeyError({"BDD_Test": []}), cache).create({"nom": "x"})


# ---------------------------------------------------------------------------
# 4. Mode dégradé (sonde 12)
# ---------------------------------------------------------------------------


@pytest.fixture
def horloge():
    return FausseHorloge()


@pytest.fixture
def cache_degrade(horloge):
    return TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)


def test_panne_5xx_sert_la_copie_perimee(fake_grist, cache_degrade, horloge, caplog):
    fake_grist.records["BDD_Test"] = [{"id": 1, "nom": "Alpha"}]
    repo = RepoTest(fake_grist, cache_degrade)
    repo.list_all()
    fake_grist.statuts_forces["list_records"] = 502
    horloge.t = 320  # TTL expiré pendant la panne
    with caplog.at_level(logging.WARNING):
        assert repo.list_all() == [{"id": 1, "nom": "Alpha"}]
    assert "CACHE_PERIME_SERVI" in caplog.text
    assert "BDD_Test" in caplog.text
    # Grist rétabli : relecture normale
    del fake_grist.statuts_forces["list_records"]
    fake_grist.records["BDD_Test"][0]["nom"] = "Alpha2"
    assert repo.list_all()[0]["nom"] == "Alpha2"


def test_panne_reseau_sert_la_copie_perimee(cache_degrade, horloge):
    class GristCoupe(FakeGristApi):
        coupe = False

        def list_records(self, table_id, **kwargs):
            if self.coupe:
                raise requests.ConnectionError("injoignable")
            return super().list_records(table_id, **kwargs)

    grist = GristCoupe({"BDD_Test": [{"id": 1}]})
    repo = RepoTest(grist, cache_degrade)
    repo.list_all()
    grist.coupe = True
    horloge.t = 600
    assert repo.list_all() == [{"id": 1}]


@pytest.mark.parametrize("statut", [401, 403, 404])
def test_jamais_de_copie_sur_401_403_404(fake_grist, cache_degrade, horloge, statut):
    fake_grist.records["BDD_Test"] = [{"id": 1}]
    repo = RepoTest(fake_grist, cache_degrade)
    repo.list_all()
    fake_grist.statuts_forces["list_records"] = statut
    horloge.t = 320
    with pytest.raises(GristError):
        repo.list_all()


def test_copie_trop_vieille_non_servie(fake_grist, cache_degrade, horloge):
    fake_grist.records["BDD_Test"] = [{"id": 1}]
    repo = RepoTest(fake_grist, cache_degrade)
    repo.list_all()
    fake_grist.statuts_forces["list_records"] = 503
    horloge.t = 3601
    with pytest.raises(GristError):
        repo.list_all()


def test_une_ecriture_supprime_la_copie_de_secours(fake_grist, cache_degrade, horloge):
    fake_grist.records["BDD_Test"] = [{"id": 1, "nom": "Alpha"}]
    repo = RepoTest(fake_grist, cache_degrade)
    repo.list_all()
    repo.update(1, {"nom": "Alpha2"})
    fake_grist.statuts_forces["list_records"] = 502
    with pytest.raises(GristError):
        repo.list_all()  # jamais la version antérieure à l'écriture


def test_relecture_fraiche_d_une_reflist_n_utilise_jamais_la_copie(
    fake_grist, cache_degrade, horloge
):
    fake_grist.records["BDD_Test"] = [{"id": 1, "refs": ["L", 2]}]
    repo = RepoTest(fake_grist, cache_degrade)
    repo.list_all()
    fake_grist.statuts_forces["list_records"] = 502
    with pytest.raises(GristError):
        repo.add_to_reflist(1, "refs", 3)
    assert not [c for c in fake_grist.calls if c[0] == "update_records"]


class _GristCoupable(FakeGristApi):
    coupe = False

    def list_records(self, table_id, **kwargs):
        if self.coupe:
            raise requests.ConnectionError("injoignable")
        return super().list_records(table_id, **kwargs)


@pytest.mark.parametrize("panne", ["503", "reseau"])
@pytest.mark.parametrize("operation", ["ajout", "retrait"])
def test_liaison_en_echec_pendant_une_panne_garde_la_copie_de_secours(
    cache_degrade, horloge, panne, operation
):
    """Régression corrigée : une liaison tentée pendant une panne (relecture
    fraîche en échec, RIEN d'écrit) ne supprime plus la copie de secours de
    la table — les lectures de tous les utilisateurs restent servies."""
    grist = _GristCoupable({"BDD_Test": [{"id": 1, "refs": ["L", 2]}]})
    repo = RepoTest(grist, cache_degrade)
    repo.list_all()
    horloge.t = 400  # TTL dépassé, copie de moins d'une heure
    if panne == "503":
        grist.statuts_forces["list_records"] = 503
    else:
        grist.coupe = True
    with pytest.raises(GristError):
        if operation == "ajout":
            repo.add_to_reflist(1, "refs", 3)
        else:
            repo.remove_from_reflist(1, "refs", 2)
    assert not [c for c in grist.calls if c[0] == "update_records"]
    assert cache_degrade.get_perime("BDD_Test") is not None
    assert repo.list_all() == [{"id": 1, "refs": ["L", 2]}]


def test_liaison_reussie_invalide_toujours_le_cache(fake_grist, cache_degrade):
    fake_grist.records["BDD_Test"] = [{"id": 1, "refs": ["L", 2]}]
    repo = RepoTest(fake_grist, cache_degrade)
    repo.list_all()
    assert repo.add_to_reflist(1, "refs", 3) is True
    assert repo.list_all() == [{"id": 1, "refs": ["L", 2, 3]}]


def test_get_frais_ignore_le_cache_sans_le_toucher(fake_grist, cache):
    fake_grist.records["BDD_Test"] = [{"id": 1, "nom": "Alpha"}]
    repo = RepoTest(fake_grist, cache)
    repo.list_all()
    fake_grist.records["BDD_Test"][0]["nom"] = "Corrigé dans Grist"
    assert repo.get_frais(1) == {"id": 1, "nom": "Corrigé dans Grist"}
    assert repo.get_frais(42) is None
    assert repo.get(1) == {"id": 1, "nom": "Alpha"}  # cache ni vidé ni rempli


def test_theme_ecrit_seulement_sur_un_cas_sans_theme(fake_liaisons, cache):
    fake_liaisons.records["BDD_CasUsages"].append(
        {"id": 25, "nom": "Sans thème", "theme": ["L"], "projets": ["L"]}
    )
    cas = GristCasUsageRepository(fake_liaisons, cache)
    cas.list_all()
    assert cas.definir_theme_si_vide(21, "Autre thème") is False  # a déjà un thème
    assert cas.definir_theme_si_vide(999, "Autre thème") is False  # inconnu
    assert not [c for c in fake_liaisons.calls if c[0] == "update_records"]
    assert cas.definir_theme_si_vide(25, "Gestion de l'eau") is True
    assert 25 in [c["id"] for c in cas.by_theme()["Gestion de l'eau"]]  # cache invalidé
    # Décidé sur une relecture fraîche : un thème posé dans Grist entre-temps
    # n'est pas écrasé
    fake_liaisons.records["BDD_CasUsages"].append(
        {"id": 26, "nom": "Autre", "theme": ["L"], "projets": ["L"]}
    )
    cas.list_all()
    next(r for r in fake_liaisons.records["BDD_CasUsages"] if r["id"] == 26)["theme"] = [
        "L", "Thème posé dans Grist"
    ]
    assert cas.definir_theme_si_vide(26, "Gestion de l'eau") is False


# ---------------------------------------------------------------------------
# 5. Lecture fraîche filtrée (usages par projet)
# ---------------------------------------------------------------------------


class GristFiltrant(FakeGristApi):
    """Double qui applique le paramètre ``filter`` de l'API Grist."""

    def __init__(self, records):
        super().__init__(records)
        self.filtres: list[tuple[str, dict | None]] = []

    def list_records(self, table_id, filter=None, **kwargs) -> Any:
        self.filtres.append((table_id, filter))
        statut, lignes = super().list_records(table_id, **kwargs)
        if filter and isinstance(lignes, list):
            lignes = [r for r in lignes if all(r.get(c) in v for c, v in filter.items())]
        return statut, lignes


def test_couple_frais_lit_seulement_les_lignes_du_couple(cache):
    grist = GristFiltrant({"BDD_UsagesProjets": USAGES_PROJETS_TEST})
    usages = GristUsageProjetRepository(grist, cache)
    usages.list_all()  # cache chaud
    grist.records["BDD_UsagesProjets"].append({"id": 102, "projet": 10, "cas_usage": 20})
    lignes = usages.for_couple_frais(10, 20)
    assert sorted(r["id"] for r in lignes) == [100, 102]  # frais : voit la ligne 102
    assert grist.filtres[-1] == ("BDD_UsagesProjets", {"projet": [10], "cas_usage": [20]})
    # Le cache de la table complète n'est ni vidé ni remplacé par la lecture partielle
    en_cache = cache.get("BDD_UsagesProjets")
    assert en_cache is not None and len(en_cache) == 2


def test_projet_frais_filtre_sur_le_projet(cache):
    grist = GristFiltrant({"BDD_UsagesProjets": USAGES_PROJETS_TEST})
    lignes = GristUsageProjetRepository(grist, cache).for_projet_frais(11)
    assert [r["id"] for r in lignes] == [101]
    assert grist.filtres[-1] == ("BDD_UsagesProjets", {"projet": [11]})


def test_filtre_reapplique_si_le_serveur_l_ignore(fake_grist, cache):
    fake_grist.records["BDD_UsagesProjets"] = list(USAGES_PROJETS_TEST)
    lignes = GristUsageProjetRepository(fake_grist, cache).for_couple_frais(11, 22)
    assert [r["id"] for r in lignes] == [101]


def test_lecture_filtree_table_absente(fake_grist, cache):
    fake_grist.statuts_forces["list_records"] = 404
    assert GristUsageProjetRepository(fake_grist, cache).for_couple_frais(10, 20) == []


# ---------------------------------------------------------------------------
# 6. Session HTTP : délais, relances, pool (sondes 2 et 3)
# ---------------------------------------------------------------------------


def _reglages(url: str, **kwargs: Any) -> Settings:
    valeurs: dict[str, Any] = {
        "GRIST_API_KEY": "cle-factice",
        "GRIST_DOC_ID": "doc-factice",
        "GRIST_SERVER_URL": url,
        "ENVIRONMENT": "test",
        "GRIST_TIMEOUT_CONNECT": 1.0,
        "GRIST_TIMEOUT_READ": 0.5,
        "GRIST_POOL_TIMEOUT": 0.3,
    }
    valeurs.update(kwargs)
    return Settings(**valeurs)


@pytest.fixture
def serveur_muet() -> Iterator[tuple[str, list[socket.socket]]]:
    """Grist joignable mais qui ne répond jamais (socket accepté, aucune réponse)."""
    serveur = socket.socket()
    serveur.bind(("127.0.0.1", 0))
    serveur.listen(50)
    serveur.settimeout(0.1)
    connexions: list[socket.socket] = []
    arret = threading.Event()

    def accepter() -> None:
        while not arret.is_set():
            try:
                connexion, _ = serveur.accept()
            except OSError:
                continue
            connexions.append(connexion)

    fil = threading.Thread(target=accepter, daemon=True)
    fil.start()
    yield f"http://127.0.0.1:{serveur.getsockname()[1]}", connexions
    arret.set()
    fil.join()
    for connexion in connexions:
        connexion.close()
    serveur.close()


def test_reglages_par_defaut():
    champs = Settings.model_fields
    assert champs["GRIST_TIMEOUT_READ"].default == 10.0
    assert champs["GRIST_POOL_TIMEOUT"].default == 10.0
    assert champs["CACHE_STALE_MAX_SECONDS"].default == 3600


def test_session_relance_la_connexion_jamais_le_delai_de_lecture():
    api = build_grist_api(_reglages("http://127.0.0.1:9"))
    session = api.apicaller.session
    assert session is not None
    adaptateur = session.get_adapter("http://127.0.0.1:9/")
    assert isinstance(adaptateur, AdaptateurPoolBorne)
    retry = adaptateur.max_retries
    assert isinstance(retry, RetrySansDelaiDeLecture)
    assert retry.connect == 2 and retry.total == 2


def test_grist_muet_un_seul_essai_borne_par_le_delai_de_lecture(serveur_muet):
    """Sonde 2 : un GET sans réponse échoue après UN délai de lecture
    (avant : 3 essais, soit 3 × 30 s + attente en production)."""
    url, connexions = serveur_muet
    repo = RepoTest(build_grist_api(_reglages(url)), TableCache())
    debut = time.monotonic()
    with pytest.raises(GristError) as excinfo:
        repo.list_all()
    duree = time.monotonic() - debut
    assert excinfo.value.reseau
    assert duree < 1.4
    time.sleep(0.2)  # laisser le serveur enregistrer d'éventuelles relances
    assert len(connexions) == 1


class _ServeurCoupeUneFois(BaseHTTPRequestHandler):
    """Première requête : connexion fermée sans réponse ; ensuite : réponse."""

    compteur = 0

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        type(self).compteur += 1
        if type(self).compteur == 1:
            self.close_connection = True
            return
        corps = b'{"records": [{"id": 1, "fields": {"nom": "Alpha"}}]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(corps)))
        self.end_headers()
        self.wfile.write(corps)


def test_connexion_coupee_avant_reponse_relancee_sur_un_get():
    _ServeurCoupeUneFois.compteur = 0
    serveur = ThreadingHTTPServer(("127.0.0.1", 0), _ServeurCoupeUneFois)
    fil = threading.Thread(target=serveur.serve_forever, daemon=True)
    fil.start()
    try:
        url = f"http://127.0.0.1:{serveur.server_address[1]}"
        repo = RepoTest(build_grist_api(_reglages(url)), TableCache())
        assert repo.list_all() == [{"id": 1, "nom": "Alpha"}]
        assert _ServeurCoupeUneFois.compteur == 2
    finally:
        serveur.shutdown()
        serveur.server_close()


def test_pool_plein_attente_bornee(serveur_muet):
    """Pool saturé : l'attente d'une connexion libre est plafonnée
    (GRIST_POOL_TIMEOUT) au lieu d'être infinie → GristError sobre."""
    url, _ = serveur_muet
    api = build_grist_api(_reglages(url, GRIST_TIMEOUT_READ=2.0), pool_maxsize=1)
    cache = TableCache()
    occupant = threading.Thread(
        target=_lire_sans_erreur, args=(_TableReader[dict]("BDD_A", api, cache),)
    )
    occupant.start()
    time.sleep(0.3)  # l'occupant tient l'unique connexion (lecture de 2 s)
    debut = time.monotonic()
    with pytest.raises(GristError) as excinfo:
        _TableReader[dict]("BDD_B", api, cache).list_all()
    duree = time.monotonic() - debut
    occupant.join()
    assert excinfo.value.reseau
    assert duree < 1.2  # ~0,3 s d'attente du pool, pas les 2 s de l'occupant
    assert "doc-factice" not in str(excinfo.value)


def _lire_sans_erreur(repo: BaseGristRepository) -> None:
    try:
        repo.list_all()
    except GristError:
        pass


class _ServeurScenario(BaseHTTPRequestHandler):
    """Double HTTP de Grist : chaque GET consomme la réponse suivante de
    ``reponses`` (statut, type, corps, en-têtes) ; la dernière se répète."""

    reponses: list[tuple[int, str, bytes, dict[str, str]]] = []
    recues = 0

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        classe = type(self)
        index = min(classe.recues, len(classe.reponses) - 1)
        classe.recues += 1
        statut, type_contenu, corps, entetes = classe.reponses[index]
        self.send_response(statut)
        self.send_header("Content-Type", type_contenu)
        self.send_header("Content-Length", str(len(corps)))
        for nom, valeur in entetes.items():
            self.send_header(nom, valeur)
        self.end_headers()
        self.wfile.write(corps)


@contextmanager
def _grist_scenario(*reponses: tuple[int, str, bytes, dict[str, str]]) -> Iterator[str]:
    _ServeurScenario.reponses = list(reponses)
    _ServeurScenario.recues = 0
    serveur = ThreadingHTTPServer(("127.0.0.1", 0), _ServeurScenario)
    fil = threading.Thread(target=serveur.serve_forever, daemon=True)
    fil.start()
    try:
        yield f"http://127.0.0.1:{serveur.server_address[1]}"
    finally:
        serveur.shutdown()
        serveur.server_close()


_OK_JSON = (200, "application/json",
            b'{"records": [{"id": 1, "fields": {"nom": "Alpha"}}]}', {})
_PAGE_HTML = b"<html><body><h1>Erreur du proxy</h1></body></html>"


@pytest.mark.parametrize(
    ("statut", "type_contenu", "corps"),
    [
        (500, "text/html", _PAGE_HTML),
        (500, "text/plain", b""),
        (500, "text/plain", b"Internal Server Error"),
        (501, "text/html", _PAGE_HTML),
        (520, "text/html", _PAGE_HTML),
    ],
)
def test_erreur_5xx_a_corps_non_json_garde_son_statut_et_la_copie(
    horloge, caplog, statut, type_contenu, corps
):
    """Régression corrigée : une page d'erreur HTML d'un proxy (500, 520…)
    était classée « réponse hors contrat » sans statut — pas de mode
    dégradé. Le statut est conservé : la copie de secours est servie."""
    cache = TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)
    with _grist_scenario(_OK_JSON, (statut, type_contenu, corps, {})) as url:
        repo = RepoTest(build_grist_api(_reglages(url)), cache)
        assert repo.list_all() == [{"id": 1, "nom": "Alpha"}]
        horloge.t = 400
        with caplog.at_level(logging.WARNING):
            assert repo.list_all() == [{"id": 1, "nom": "Alpha"}]
    assert "CACHE_PERIME_SERVI" in caplog.text


def test_erreur_a_corps_non_json_message_sobre():
    with _grist_scenario((500, "text/html", _PAGE_HTML, {})) as url:
        repo = RepoTest(build_grist_api(_reglages(url)), TableCache())
        with pytest.raises(GristError) as excinfo:
            repo.list_all()
    assert excinfo.value.status == 500 and excinfo.value.transitoire
    assert "Erreur du proxy" not in str(excinfo.value)
    assert "doc-factice" not in str(excinfo.value)


def test_reponse_200_html_reste_hors_contrat():
    with _grist_scenario((200, "text/html", _PAGE_HTML, {})) as url:
        cache = TableCache()
        repo = RepoTest(build_grist_api(_reglages(url)), cache)
        with pytest.raises(GristError) as excinfo:
            repo.list_all()
    assert not excinfo.value.transitoire
    assert cache.get("BDD_Test") is None


def test_404_html_vaut_table_absente_pour_les_usages():
    with _grist_scenario((404, "text/html", _PAGE_HTML, {})) as url:
        usages = GristUsageProjetRepository(build_grist_api(_reglages(url)), TableCache())
        assert usages.list_all() == []
        assert usages.for_projet_frais(10) == []


def test_retry_after_ignore_sur_503():
    """Un 503 avec « Retry-After: 30 » échouait après 2 × 30 s d'attente
    (plafond urllib3 : 6 h), hors du délai de lecture. Relances normales."""
    with _grist_scenario((503, "application/json", b'{"error": "x"}',
                          {"Retry-After": "30"})) as url:
        repo = RepoTest(build_grist_api(_reglages(url)), TableCache())
        debut = time.monotonic()
        with pytest.raises(GristError):
            repo.list_all()
        duree = time.monotonic() - debut
    assert duree < 5
    assert _ServeurScenario.recues == 3  # 1 essai + 2 relances, sans attente annoncée


def test_429_avec_retry_after_non_relance():
    with _grist_scenario((429, "application/json", b'{"error": "trop"}',
                          {"Retry-After": "30"})) as url:
        repo = RepoTest(build_grist_api(_reglages(url)), TableCache())
        debut = time.monotonic()
        with pytest.raises(GristError) as excinfo:
            repo.list_all()
        duree = time.monotonic() - debut
    assert duree < 2
    assert _ServeurScenario.recues == 1
    assert excinfo.value.status == 429


def test_journaux_urllib3_sans_doc_id_ni_hote(caplog):
    build_grist_api(_reglages("https://grist.exemple.test"))
    journal = logging.getLogger("urllib3.connectionpool")
    with caplog.at_level(logging.WARNING, logger="urllib3.connectionpool"):
        journal.warning(
            "Retrying (%r) after connection broken by '%r': %s",
            "Retry(total=1)",
            "NewConnectionError(\"Failed to resolve 'grist.exemple.test'\")",
            "/api/docs/doc-factice/tables/BDD_Test/records",
        )
    assert "doc-factice" not in caplog.text
    assert "grist.exemple.test" not in caplog.text
    assert "Retrying" in caplog.text


# ---------------------------------------------------------------------------
# 7. Client pygrister et fabriques thread-safe (sondes 1 et 11)
# ---------------------------------------------------------------------------


def test_derniere_reponse_propre_a_chaque_thread():
    appelant = build_grist_api(_reglages("http://grist.exemple.test")).apicaller
    assert isinstance(appelant, ApiCallerParThread)
    reponse = Response()
    appelant.response = reponse
    vu_ailleurs: list[Any] = []
    fil = threading.Thread(target=lambda: vu_ailleurs.append(appelant.response))
    fil.start()
    fil.join()
    assert vu_ailleurs == [None]
    assert appelant.response is reponse


class _AdaptateurEcho(BaseAdapter):
    """Transport factice : chaque table renvoie un record qui la nomme.
    ``avant_retour`` : {table: Event} attendu avant de rendre la réponse."""

    def __init__(self, avant_retour: dict[str, threading.Event] | None = None) -> None:
        super().__init__()
        self.avant_retour = avant_retour or {}

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        url = str(request.url)
        table = url.split("/tables/")[1].split("/")[0]
        if table in self.avant_retour:
            self.avant_retour[table].wait(5)
        reponse = Response()
        reponse.status_code = 200
        reponse._content = (
            b'{"records": [{"id": 1, "fields": {"source": "' + table.encode() + b'"}}]}'
        )
        reponse.headers["Content-Type"] = "application/json"
        reponse.encoding = "utf-8"
        reponse.url = url
        reponse.request = request
        return reponse

    def close(self) -> None:
        pass


def test_lectures_paralleles_jamais_attribuees_a_une_autre_table():
    """Sonde 1, entrelacement forcé (déterministe) sur le client partagé :
    A reçoit sa réponse ; B reçoit la sienne pendant que A ne l'a pas encore
    décodée. pygrister d'origine faisait alors décoder à A la réponse de B
    (lignes de BDD_B mises en cache sous la clé BDD_A)."""
    a_recu = threading.Event()  # A a rangé sa réponse
    b_recu = threading.Event()  # B a rangé la sienne
    a_termine = threading.Event()

    class ConfigurateurOrchestre(Configurator):
        # Lu par ApiCaller.apicall ENTRE la réception et le décodage
        @property
        def raise_option(self) -> bool:
            nom = threading.current_thread().name
            if nom == "lecteur-A":
                a_recu.set()
                b_recu.wait(5)
            elif nom == "lecteur-B":
                b_recu.set()
                a_termine.wait(5)
            return False

        @raise_option.setter
        def raise_option(  # pyright: ignore[reportIncompatibleVariableOverride]
            self, valeur: bool
        ) -> None:
            pass

    api = build_grist_api(_reglages("http://grist.exemple.test"))
    api.apicaller.configurator.__class__ = ConfigurateurOrchestre
    session = api.apicaller.session
    assert session is not None
    session.mount("http://", _AdaptateurEcho(avant_retour={"BDD_B": a_recu}))
    cache = TableCache()
    sources: dict[str, Any] = {}

    def lire(table: str) -> None:
        try:
            sources[table] = _TableReader[dict](table, api, cache).list_all()[0]["source"]
        finally:
            if table == "BDD_A":
                a_termine.set()

    fils = [
        threading.Thread(target=lire, args=("BDD_A",), name="lecteur-A"),
        threading.Thread(target=lire, args=("BDD_B",), name="lecteur-B"),
    ]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    assert sources == {"BDD_A": "BDD_A", "BDD_B": "BDD_B"}


def test_singleton_construit_une_seule_fois_sous_concurrence():
    construits: list[object] = []

    def fabrique() -> object:
        time.sleep(0.05)  # construction lente : élargit la fenêtre de course
        objet = object()
        construits.append(objet)
        return objet

    obtenir = dependencies._singleton(fabrique)
    depart = threading.Barrier(16)
    resultats: list[object] = []

    def appeler() -> None:
        depart.wait()
        resultats.append(obtenir())

    fils = [threading.Thread(target=appeler) for _ in range(16)]
    for f in fils:
        f.start()
    for f in fils:
        f.join()
    assert len(construits) == 1
    assert all(r is construits[0] for r in resultats)
    obtenir.cache_clear()
    assert obtenir() is not construits[0]


def test_fabriques_paralleles_partagent_un_seul_cache(monkeypatch):
    """Sonde 11 : premier appel simultané des fabriques après un démarrage →
    un seul TableCache (sinon une écriture n'invalide pas le cache lu ailleurs)."""

    class CacheLent(TableCache):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            time.sleep(0.005)
            super().__init__(*args, **kwargs)

    fake = FakeGristApi()
    monkeypatch.setattr(dependencies, "get_grist_api", lambda: fake)
    monkeypatch.setattr(dependencies, "TableCache", CacheLent)
    fabriques = [
        dependencies.get_utilisateur_repository,
        dependencies.get_collectivite_repository,
        dependencies.get_projet_repository,
        dependencies.get_cas_usage_repository,
        dependencies.get_usage_projet_repository,
        dependencies.get_solution_repository,
        dependencies.get_reference_repository,
        dependencies.get_partenaire_repository,
    ]
    with _commutation_rapide():
        for _ in range(20):
            for fabrique in [*fabriques, dependencies.get_table_cache]:
                fabrique.cache_clear()
            depart = threading.Barrier(len(fabriques))
            caches: list[int] = []

            def construire(fabrique: Any, depart=depart, caches=caches) -> None:
                depart.wait()
                caches.append(id(fabrique()._cache))

            fils = [threading.Thread(target=construire, args=(f,)) for f in fabriques]
            for f in fils:
                f.start()
            for f in fils:
                f.join()
            assert len(set(caches)) == 1
