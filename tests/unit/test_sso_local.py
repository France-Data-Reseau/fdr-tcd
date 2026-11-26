"""Cohérence de la procédure SSO locale (README, « SSO de développement ») avec
le code : realm Keycloak de développement, docker-compose.dev.yml,
.env.example et scripts/check_sso_keycloak.py.

Keycloak ne peut pas tourner dans les tests : ces contrôles lisent les
fichiers. Ils protègent contre les écarts qui font échouer la connexion
locale sans message clair (claim manquant dans l'id_token, redirect URI non
déclarée, émetteur différent de OIDC_ISSUER).
"""

import json
import re
from pathlib import Path

import pytest

from app.core.config import Settings
from scripts import check_sso_keycloak

RACINE = Path(__file__).resolve().parents[2]


def _texte(nom: str) -> str:
    return (RACINE / nom).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def realm() -> dict:
    return json.loads(_texte("fdr-realm.DEV-ONLY.json"))


@pytest.fixture(scope="module")
def env_readme() -> dict[str, str]:
    """Variables du bloc ``.env`` de développement du README."""
    bloc = _texte("README.md").split("## SSO de développement", 1)[1].split("```env", 1)[1]
    bloc = bloc.split("```", 1)[0]
    return dict(
        ligne.split("=", 1) for ligne in bloc.strip().splitlines() if "=" in ligne
    )


def _client_tcd(realm: dict) -> dict:
    return next(c for c in realm["clients"] if c["clientId"] == "tcd")


def _claims_id_token(realm: dict) -> dict[str, dict]:
    """Claims ajoutés à l'id_token par les portées par défaut du client tcd :
    {claim: configuration du mappeur}."""
    portees = {p["name"]: p for p in realm["clientScopes"]}
    claims: dict[str, dict] = {}
    for nom in _client_tcd(realm)["defaultClientScopes"]:
        for mappeur in portees.get(nom, {}).get("protocolMappers", []):
            config = mappeur.get("config", {})
            if config.get("id.token.claim") != "true":
                continue
            if mappeur["protocolMapper"] == "oidc-sub-mapper":
                claims["sub"] = config
            elif "claim.name" in config:
                claims[config["claim.name"]] = config
    return claims


def _redirect_uri_autorisee(motifs: list[str], uri: str) -> bool:
    """Correspondance des redirectUris d'un client Keycloak : égalité, ou
    préfixe pour un motif terminé par « * »."""
    return any(
        uri.startswith(motif[:-1]) if motif.endswith("*") else uri == motif
        for motif in motifs
    )


def test_realm_emet_les_claims_exiges_par_l_application(realm):
    """L'application refuse un id_token sans ``email_verified`` vrai
    (OIDC_REQUIRE_EMAIL_VERIFIED, actif par défaut) : la portée ``email`` du
    realm doit émettre ce claim, en booléen, dans l'id_token."""
    assert Settings.model_fields["OIDC_REQUIRE_EMAIL_VERIFIED"].default is True
    claims = _claims_id_token(realm)
    assert "sub" in claims
    assert claims["email"]["user.attribute"] == "email"
    assert claims["email_verified"]["user.attribute"] == "emailVerified"
    assert claims["email_verified"]["jsonType.label"] == "boolean"


def test_realm_client_public_pkce_et_redirect_uri_du_readme(realm, env_readme):
    client = _client_tcd(realm)
    assert client["publicClient"] is True and client["standardFlowEnabled"] is True
    assert client["implicitFlowEnabled"] is False
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    assert env_readme["OIDC_CLIENT_ID"] == "tcd" and env_readme["OIDC_CLIENT_SECRET"] == ""
    callback = f"{env_readme['APP_PUBLIC_URL'].rstrip('/')}/auth/callback"
    assert _redirect_uri_autorisee(client["redirectUris"], callback)


def test_realm_utilisateur_de_test_du_readme(realm):
    readme = _texte("README.md")
    (utilisateur,) = realm["users"]
    assert utilisateur["email"] in readme and utilisateur["username"] in readme
    # Email vérifié : sinon la connexion serait refusée (claim email_verified)
    assert utilisateur["emailVerified"] is True
    assert "realm-management" not in utilisateur.get("clientRoles", {})


def test_emetteur_identique_partout(env_readme):
    """OIDC_ISSUER du README = exemple de .env.example = défaut du script =
    émetteur publié par Keycloak (KC_HOSTNAME de docker-compose.dev.yml)."""
    emetteur = env_readme["OIDC_ISSUER"]
    assert f"# OIDC_ISSUER={emetteur}" in _texte(".env.example")
    assert f"# APP_PUBLIC_URL={env_readme['APP_PUBLIC_URL']}" in _texte(".env.example")
    compose = _texte("docker-compose.dev.yml")
    (kc_hostname,) = re.findall(r"^\s*KC_HOSTNAME:\s*(\S+)\s*$", compose, re.MULTILINE)
    assert emetteur == f"{kc_hostname.rstrip('/')}/realms/fdr"
    source = _texte("scripts/check_sso_keycloak.py")
    assert f'"--oidc-issuer", default="{emetteur}"' in source
    assert f'"--app-url", default="{env_readme["APP_PUBLIC_URL"]}"' in source
    assert check_sso_keycloak.verifier is not None


def test_keycloak_sans_options_d_hote_retirees():
    """Options d'hôte de la version 1, retirées de Keycloak 26 : leur présence
    empêcherait le Keycloak de développement de démarrer."""
    compose = "\n".join(
        ligne for ligne in _texte("docker-compose.dev.yml").splitlines()
        if not ligne.lstrip().startswith("#")
    )
    (image,) = re.findall(r"image:\s*keycloak/keycloak:(\d+)", compose)
    assert int(image) >= 26
    for option in ("KC_HOSTNAME_PORT", "KC_HOSTNAME_STRICT_BACKCHANNEL", "KC_HOSTNAME_URL",
                   "KC_HOSTNAME_ADMIN_URL", "KC_HOSTNAME_PATH", "KC_HOSTNAME_STRICT_HTTPS",
                   "KC_PROXY:"):
        assert option not in compose, option
