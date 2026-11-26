"""Chemins d'échec unitaires : réglages du client Grist, décodage du géocodage.

- ``_build_session`` / ``build_grist_api`` : relances, pool et délais tirés des
  réglages (aucun appel réseau : seule la configuration est inspectée).
- ``GeocodeClient`` : réponses api-adresse décodées via ``httpx.MockTransport``
  (département déduit du code commune, géométries invalides, réponses hors
  contrat) — jamais d'exception, jamais d'appel réseau.
"""

import logging
from typing import Any

import httpx
import pytest
from urllib3.exceptions import ConnectTimeoutError, ProtocolError, ReadTimeoutError

from app.core.config import Settings
from app.repositories.grist_session import (
    POOL_MAXSIZE,
    AdaptateurPoolBorne,
    ApiCallerParThread,
    RetrySansDelaiDeLecture,
    _build_session,
    build_grist_api,
)
from app.services.geocode_client import GeocodeClient, stored_coords


def _reglages(**valeurs: Any) -> Settings:
    base: dict[str, Any] = {
        "GRIST_API_KEY": "cle-factice",
        "GRIST_DOC_ID": "doc-factice",
        "GRIST_SERVER_URL": "https://grist.exemple.test",
        "ENVIRONMENT": "test",
    }
    return Settings(**{**base, **valeurs})


# --- Réglages de la session Grist ------------------------------------------------------


def test_session_relances_tirees_des_reglages():
    session = _build_session(_reglages(GRIST_RETRIES=4, GRIST_POOL_TIMEOUT=2.5), pool_maxsize=3)
    adaptateur = session.get_adapter("https://grist.exemple.test/api")
    assert isinstance(adaptateur, AdaptateurPoolBorne)
    # Même adaptateur pour http et https (instance self-managed derrière un proxy)
    assert session.get_adapter("http://grist.exemple.test/api") is adaptateur
    retry = adaptateur.max_retries
    assert isinstance(retry, RetrySansDelaiDeLecture)
    assert (retry.total, retry.connect) == (4, 4)
    assert retry.backoff_factor == 0.5
    assert set(retry.status_forcelist or ()) == {502, 503, 504}
    assert retry.allowed_methods == frozenset({"GET"})


def test_session_relance_les_get_jamais_les_ecritures():
    adaptateur = _build_session(_reglages()).get_adapter("https://grist.exemple.test")
    assert isinstance(adaptateur, AdaptateurPoolBorne)
    retry = adaptateur.max_retries
    for statut in (502, 503, 504):
        assert retry.is_retry("GET", statut)
        for ecriture in ("POST", "PATCH", "PUT", "DELETE"):
            assert not retry.is_retry(ecriture, statut), (ecriture, statut)
    for statut in (400, 401, 403, 404, 500):
        assert not retry.is_retry("GET", statut), statut


def test_session_pool_borne_et_attente_bornee():
    session = _build_session(_reglages(GRIST_POOL_TIMEOUT=2.5), pool_maxsize=3)
    adaptateur = session.get_adapter("https://grist.exemple.test")
    assert isinstance(adaptateur, AdaptateurPoolBorne)
    assert adaptateur._pool_maxsize == 3
    assert adaptateur._pool_block is True
    classes = adaptateur.poolmanager.pool_classes_by_scheme
    assert {classes["http"].attente_pool_s, classes["https"].attente_pool_s} == {2.5}


def test_relance_jamais_sur_delai_de_lecture_mais_sur_connexion_coupee():
    retry = RetrySansDelaiDeLecture(total=2, connect=2, read=2, allowed_methods={"GET"})
    with pytest.raises(ReadTimeoutError):
        retry.increment("GET", "/api", error=ReadTimeoutError(None, "/api", "délai"))  # type: ignore[arg-type]
    suivant = retry.increment("GET", "/api", error=ConnectTimeoutError("connexion"))
    assert suivant.total == 1
    coupe = retry.increment("GET", "/api", error=ProtocolError("connexion coupée"))
    assert coupe.total == 1


def test_client_grist_delais_et_session_partagee():
    reglages = _reglages(GRIST_TIMEOUT_CONNECT=1.5, GRIST_TIMEOUT_READ=7.0)
    api = build_grist_api(reglages)
    appelant = api.apicaller
    assert isinstance(appelant, ApiCallerParThread)
    assert appelant.request_options == {"timeout": (1.5, 7.0)}
    adaptateur = appelant.session.get_adapter("https://grist.exemple.test")  # type: ignore[union-attr]
    assert adaptateur._pool_maxsize == POOL_MAXSIZE  # type: ignore[attr-defined]


def test_reglages_par_defaut_du_client_grist():
    reglages = _reglages()
    assert (reglages.GRIST_TIMEOUT_CONNECT, reglages.GRIST_TIMEOUT_READ) == (5.0, 10.0)
    assert reglages.GRIST_RETRIES == 2
    assert reglages.GRIST_POOL_TIMEOUT == 10.0


# --- Décodage des réponses de géocodage -------------------------------------------------


def _feature(lng: Any, lat: Any, **proprietes: Any) -> dict:
    return {"geometry": {"type": "Point", "coordinates": [lng, lat]}, "properties": proprietes}


def _client(corps: Any = None, *, contenu: bytes | None = None, statut: int = 200):
    requetes: list[httpx.Request] = []

    def repondre(requete: httpx.Request) -> httpx.Response:
        requetes.append(requete)
        if contenu is not None:
            return httpx.Response(statut, content=contenu,
                                  headers={"Content-Type": "application/json"})
        return httpx.Response(statut, json=corps)

    return GeocodeClient(transport=httpx.MockTransport(repondre)), requetes


@pytest.mark.parametrize(
    ("proprietes", "departement", "trouve"),
    [
        ({"context": "33, Gironde, Nouvelle-Aquitaine"}, "33", True),
        ({"context": "33, Gironde, Nouvelle-Aquitaine"}, "18", False),
        # Sans « context » : département déduit du code commune
        ({"citycode": "33063"}, "33", True),
        ({"citycode": "2A004"}, "2A", True),  # Corse : 2A / 2B
        ({"citycode": "2B033"}, "2A", False),
        ({"citycode": "97411"}, "974", True),  # Outre-mer : 3 caractères
        ({"citycode": "97411"}, "97", False),
        ({"context": " , x", "citycode": "18033"}, "18", True),  # context vide en tête
        ({}, "33", False),
    ],
)
async def test_departement_attendu_contexte_ou_code_commune(proprietes, departement, trouve):
    client, _ = _client({"features": [_feature(-0.58, 44.84, **proprietes)]})
    resultat = await client.geocode("Mairie", expected_dep=departement)
    assert resultat == ((44.84, -0.58) if trouve else None)


async def test_proprietes_absentes_ou_invalides_avec_departement_attendu():
    feature = {"geometry": {"coordinates": [2.4, 47.08]}, "properties": "pas-un-objet"}
    client, _ = _client({"features": [feature]})
    assert await client.geocode("Bourges", expected_dep="18") is None


@pytest.mark.parametrize(
    "feature",
    [
        _feature("abc", 44.8),
        _feature(None, 44.8),
        _feature(-0.5, 95.0),  # latitude hors bornes
        _feature(200.0, 44.8),  # longitude hors bornes
        {"geometry": {"coordinates": [1.0]}},
        {"geometry": {"coordinates": "1,2"}},
        {"geometry": "Point"},
        {"properties": {}},
        "pas-un-objet",
    ],
)
async def test_geometrie_invalide_ignoree_au_profit_de_la_suivante(feature):
    valide = _feature(2.4, 47.08)
    client, _ = _client({"features": [feature, valide]})
    assert await client.geocode("Bourges") == (47.08, 2.4)


@pytest.mark.parametrize("valeur", ["NaN", "Infinity", "-Infinity"])
async def test_coordonnees_non_finies_ignorees(valeur):
    contenu = ('{"features": [{"geometry": {"coordinates": [' + valeur + ", 45.0]}}]}").encode()
    client, _ = _client(contenu=contenu)
    assert await client.geocode("Lieu") is None


@pytest.mark.parametrize(
    ("corps", "contenu"),
    [
        ([1, 2], None),
        ({"features": "aucune"}, None),
        ("texte", None),
        (None, b"<html>Service indisponible</html>"),
        (None, b'{"features": [}'),
    ],
)
async def test_reponse_hors_contrat_sans_exception(corps, contenu, caplog):
    client, requetes = _client(corps, contenu=contenu)
    with caplog.at_level(logging.WARNING, logger="app.services.geocode_client"):
        assert await client.geocode("Lieu") is None
    assert len(requetes) == 1
    assert "GEOCODAGE_ECHOUE" in caplog.text


async def test_aucune_feature_aucun_resultat():
    client, _ = _client({"type": "FeatureCollection"})  # « features » absent
    assert await client.geocode("Nulle part") is None


@pytest.mark.parametrize("requete", ["", "   ", "\t\n"])
async def test_requete_vide_aucun_appel(requete):
    client, requetes = _client({"features": [_feature(2.4, 47.08)]})
    assert await client.geocode(requete) is None
    assert requetes == []


async def test_parametres_envoyes_a_l_api():
    client, requetes = _client({"features": [_feature(2.4, 47.08)]})
    assert await client.geocode("  Bourges  ", municipality=True) == (47.08, 2.4)
    (requete,) = requetes
    assert requete.url.host == "api-adresse.data.gouv.fr"
    assert dict(requete.url.params) == {"q": "Bourges", "limit": "8", "type": "municipality"}
    client2, requetes2 = _client({"features": []})
    await client2.geocode("Bourges")
    assert "type" not in dict(requetes2[0].url.params)


async def test_premier_resultat_du_bon_departement_retenu():
    corps = {"features": [
        _feature(1.0, 46.0, context="36, Indre, Centre-Val de Loire"),
        _feature(2.4, 47.08, context="18, Cher, Centre-Val de Loire"),
        _feature(2.5, 47.1, context="18, Cher, Centre-Val de Loire"),
    ]}
    client, _ = _client(corps)
    assert await client.geocode("Saint-Martin", expected_dep="18") == (47.08, 2.4)


@pytest.mark.parametrize(
    ("champs", "attendu"),
    [
        ({"latitude": "44.85", "longitude": "-0.58"}, (44.85, -0.58)),
        ({"latitude": "44,85", "longitude": "-0,58"}, (44.85, -0.58)),  # virgule décimale
        ({"latitude": 47.08, "longitude": 2.4}, (47.08, 2.4)),
        ({"latitude": "0", "longitude": "0"}, None),
        ({"latitude": "", "longitude": ""}, None),
        ({"latitude": "abc", "longitude": "2"}, None),
        ({}, None),
    ],
)
def test_coordonnees_stockees(champs, attendu):
    assert stored_coords(champs) == attendu
