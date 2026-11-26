"""Panne Grist : un enregistrement refusé ne casse plus la carte pour tous
(relecture tour 2).

Avant : la fiche projet enregistrée pendant une panne (refusée, rien
d'écrit) supprimait la copie de secours de BDD_Projets ; la carte, servie
jusque-là en mode dégradé, passait en 503 pour l'éditeur comme pour un
visiteur. Données synthétiques, double de Grist uniquement.
"""

import pytest
import requests
from fastapi.testclient import TestClient

from app import dependencies
from app.repositories.cache import TableCache
from app.repositories.types import TABLE_PROJETS
from tests.conftest import connecter, extraire_csrf


class Horloge:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.mark.parametrize("nature", ["502", "reseau"])
def test_fiche_projet_refusee_pendant_une_panne_la_carte_reste_servie(
    client, monkeypatch, nature
):
    horloge = Horloge()
    cache = TableCache(ttl_seconds=300, clock=horloge, stale_max_seconds=3600)
    monkeypatch.setattr(dependencies, "get_table_cache", lambda: cache)
    fake = client.fake_grist
    connecter(client, "editeur@exemple.fr")
    page = client.get("/projet/10?collectivite_id=5")
    visiteur = TestClient(client.app)
    connecter(visiteur, "visiteur@exemple.fr")
    assert client.get("/api/cartographie/donnees").status_code == 200
    assert visiteur.get("/api/cartographie/donnees").status_code == 200

    # Panne : lectures et écritures refusées, TTL dépassé
    if nature == "502":
        fake.statuts_forces.update({"list_records": 502, "update_records": 502})
    else:
        def refuser(*args, **kwargs):
            raise requests.ConnectionError("connexion refusée")

        monkeypatch.setattr(fake, "list_records", refuser)
        monkeypatch.setattr(fake, "update_records", refuser)
    horloge.t = 320
    assert client.get("/api/cartographie/donnees").status_code == 200  # copie servie

    nom_avant = next(r for r in fake.records[TABLE_PROJETS] if r["id"] == 10)["nom"]
    reponse = client.post(
        "/projet/10",
        data={"nom": "Projet Lampadaires modifié", "collectivite_id": "5",
              "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )
    assert reponse.status_code == 503
    assert next(r for r in fake.records[TABLE_PROJETS] if r["id"] == 10)["nom"] == nom_avant
    # La carte reste servie depuis la copie de secours, pour tous
    assert client.get("/api/cartographie/donnees").status_code == 200
    assert visiteur.get("/api/cartographie/donnees").status_code == 200
    assert cache.get_perime(TABLE_PROJETS) is not None
