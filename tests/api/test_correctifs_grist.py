"""Robustesse de l'accès Grist vue des routes (audit du 2026-11-25).

- réponse Grist hors contrat : 503 sobre (jamais de 500), rien en cache ;
- mode dégradé : carte servie depuis la dernière copie pendant une panne ;
- liaison d'un cas d'usage : un ajout fait hors application n'est pas effacé ;
- enregistrement d'un usage : lecture fraîche FILTRÉE sur le couple.

Double de Grist uniquement (FakeGristApi instrumenté), données synthétiques.
"""

import logging
from typing import Any

import pytest

from app import dependencies
from app.repositories.cache import TableCache
from app.repositories.types import TABLE_CAS_USAGES, TABLE_COLLECTIVITES, TABLE_USAGES_PROJETS
from tests.conftest import FakeGristApi, connecter, extraire_csrf


class GristInstrumente(FakeGristApi):
    """FakeGristApi qui applique et journalise le paramètre ``filter``, et
    peut renvoyer une réponse hors contrat pour une table."""

    def __init__(self, records=None):
        super().__init__(records)
        self.filtres: list[tuple[str, dict | None]] = []
        self.reponses_forcees: dict[str, Any] = {}

    def list_records(self, table_id, filter=None, **kwargs) -> Any:
        self.filtres.append((table_id, filter))
        if table_id in self.reponses_forcees:
            self.calls.append(("list_records", table_id))
            return 200, self.reponses_forcees[table_id]
        statut, lignes = super().list_records(table_id, **kwargs)
        if filter and isinstance(lignes, list):
            lignes = [r for r in lignes if all(r.get(c) in v for c, v in filter.items())]
        return statut, lignes


@pytest.fixture
def fake_grist():
    """Remplace la fixture de conftest : le client de test utilise ce double."""
    return GristInstrumente()


class FausseHorloge:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


# --- Réponse hors contrat (sonde 7) -------------------------------------------


@pytest.mark.parametrize(
    "reponse",
    ["<html><body>Connexion requise</body></html>", {"error": "sans records"}, [1, 2]],
)
def test_reponse_hors_contrat_api_503_json_sobre_sans_cache(client, reponse):
    connecter(client, "editeur@exemple.fr")
    fake = client.fake_grist
    fake.reponses_forcees[TABLE_COLLECTIVITES] = reponse
    resultat = client.get("/api/cartographie/donnees")
    assert resultat.status_code == 503
    assert resultat.headers["content-type"].startswith("application/json")
    # Format des erreurs JSON : clés « error » et « detail » (lot plateforme)
    message = "Service de données momentanément indisponible"
    assert resultat.json() == {"error": message, "detail": message}
    assert "doc-factice" not in resultat.text
    # Grist rétabli : la réponse mal formée n'est pas restée en cache
    del fake.reponses_forcees[TABLE_COLLECTIVITES]
    assert client.get("/api/cartographie/donnees").status_code == 200


def test_reponse_hors_contrat_page_503_sobre(client):
    connecter(client, "editeur@exemple.fr")
    client.fake_grist.reponses_forcees[TABLE_COLLECTIVITES] = "<html>proxy</html>"
    page = client.get("/cartographie")
    assert page.status_code == 503
    assert "Service indisponible" in page.text
    assert "Traceback" not in page.text
    assert "doc-factice" not in page.text


# --- Mode dégradé (sonde 12) ----------------------------------------------------


def test_panne_grist_carte_servie_depuis_la_copie(client, monkeypatch, caplog):
    horloge = FausseHorloge()
    cache = TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)
    monkeypatch.setattr(dependencies, "get_table_cache", lambda: cache)
    connecter(client, "editeur@exemple.fr")
    assert client.get("/api/cartographie/donnees").status_code == 200
    assert client.get("/").status_code == 200

    client.fake_grist.statuts_forces["list_records"] = 502  # panne Grist
    horloge.t = 320  # TTL expiré pendant la panne
    with caplog.at_level(logging.WARNING):
        reponse = client.get("/api/cartographie/donnees")
    assert reponse.status_code == 200
    assert reponse.json()  # données de la dernière copie
    assert "CACHE_PERIME_SERVI" in caplog.text
    assert client.get("/").status_code == 200

    horloge.t = 3700  # copie de plus d'une heure : plus servie
    assert client.get("/api/cartographie/donnees").status_code == 503


def test_cle_revoquee_jamais_de_copie(client, monkeypatch):
    horloge = FausseHorloge()
    cache = TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)
    monkeypatch.setattr(dependencies, "get_table_cache", lambda: cache)
    connecter(client, "editeur@exemple.fr")
    assert client.get("/cartographie").status_code == 200
    client.fake_grist.statuts_forces["list_records"] = 401
    horloge.t = 320
    assert client.get("/cartographie").status_code == 503


# --- Liaison d'un cas d'usage (sondes 4 à 6) -------------------------------------


def test_liaison_cas_usage_garde_l_ajout_fait_hors_application(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5")  # cache chaud
    fake = client.fake_grist
    cas22 = next(r for r in fake.records[TABLE_CAS_USAGES] if r["id"] == 22)
    cas22["projets"] = ["L", 11, 77]  # ajout fait dans la v1 ou l'interface Grist
    reponse = client.post(
        "/projet/10/cas-usage/nouveau",
        data={
            "mode": "select", "cas_usage_ids": ["22"], "collectivite_id": "5",
            "action": "retour", "csrf_token": extraire_csrf(page.text),
        },
    )
    assert reponse.status_code == 200
    assert cas22["projets"] == ["L", 11, 77, 10]


# --- Enregistrement d'un usage : lecture filtrée --------------------------------


def test_enregistrement_usage_lit_seulement_le_couple(client):
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10/usage/20?collectivite_id=5")
    fake = client.fake_grist
    debut = len(fake.filtres)
    reponse = client.post(
        "/projet/10/usage/20",
        data={
            "avancement_niveau": "2", "connectivites": ["71"], "collectivite_id": "5",
            "csrf_token": extraire_csrf(page.text),
        },
        follow_redirects=False,
    )
    assert reponse.status_code == 303
    lectures_usages = [f for t, f in fake.filtres[debut:] if t == TABLE_USAGES_PROJETS]
    assert lectures_usages == [{"projet": [10], "cas_usage": [20]}]
    usage = next(u for u in fake.records[TABLE_USAGES_PROJETS] if u["id"] == 100)
    assert usage["avancement"] == "Expérimentation"
    assert usage["connectivites"] == ["L", 71]
