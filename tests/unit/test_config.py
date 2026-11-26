"""Configuration : refus de démarrer en production sans secrets (faiblesse v1 n°8),
ni sans SSO configuré (seul mode de connexion), ni sans Grist ni adresse publique
en https (variables annoncées obligatoires par .env.example)."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings

BASE = {
    "GRIST_API_KEY": "cle",
    "GRIST_DOC_ID": "doc",
    "GRIST_SERVER_URL": "https://grist.exemple.test",
}
SSO = {"OIDC_ISSUER": "https://idp.exemple.test/realms/fdr", "OIDC_CLIENT_ID": "tcd"}
APP = {"APP_PUBLIC_URL": "https://tcd.exemple.test"}


def settings_sans_dotenv(**kwargs) -> Settings:
    """Construit Settings sans lire de fichier .env (isolation des tests)."""
    return Settings(_env_file=None, **BASE, **kwargs)  # pyright: ignore[reportCallIssue]


def test_production_sans_secret_key_refusee():
    with pytest.raises(ValidationError, match="SECRET_KEY"):
        settings_sans_dotenv(ENVIRONMENT="production")


def test_production_complete_demarre():
    settings = settings_sans_dotenv(
        ENVIRONMENT="production",
        SECRET_KEY="x" * 32,
        **SSO,
        **APP,
    )
    assert settings.is_production


@pytest.mark.parametrize(
    "sso, manquantes",
    [
        ({}, "OIDC_ISSUER, OIDC_CLIENT_ID"),
        ({"OIDC_ISSUER": "https://idp.exemple.test/realms/fdr"}, "OIDC_CLIENT_ID"),
        ({"OIDC_CLIENT_ID": "tcd", "OIDC_ISSUER": "  "}, "OIDC_ISSUER"),
    ],
)
def test_production_sans_sso_refusee(sso, manquantes):
    """SSO seul mode de connexion : une production sans IdP serait
    inaccessible à tous — refus de démarrer, message sans valeur saisie."""
    with pytest.raises(ValidationError) as erreur:
        settings_sans_dotenv(ENVIRONMENT="production", SECRET_KEY="x" * 32, **sso)
    message = str(erreur.value)
    assert f"SSO non configuré, variable manquante : {manquantes}" in message
    assert "x" * 32 not in message


@pytest.mark.parametrize("variable", ["GRIST_API_KEY", "GRIST_DOC_ID", "GRIST_SERVER_URL"])
@pytest.mark.parametrize("valeur", ["", "   "])
def test_production_sans_grist_refusee(variable, valeur):
    """Variable Grist vide (modèle .env.example non rempli, ou absente du .env :
    docker compose la transmet en chaîne vide) : refus de démarrer, au lieu
    d'un conteneur « healthy » dont toutes les pages répondent 503."""
    reglages = {**BASE, variable: valeur}
    with pytest.raises(ValidationError) as erreur:
        Settings(_env_file=None, **reglages, ENVIRONMENT="production",  # pyright: ignore[reportCallIssue]
                 SECRET_KEY="x" * 32, **SSO, **APP)
    message = str(erreur.value)
    assert f"Grist non configuré, variable manquante : {variable}" in message
    assert "x" * 32 not in message and "grist.exemple.test" not in message


@pytest.mark.parametrize("url", [
    "", "  ", "http://localhost:8000", "http://tcd.exemple.test", "https://localhost",
    "https://127.0.0.1:8000", "https://[::1]/", "https://", "tcd.exemple.test",
    "https://[::1",
])
def test_production_sans_adresse_publique_https_refusee(url):
    """APP_PUBLIC_URL fonde la redirect URI du SSO et le contrôle d'origine de
    la déconnexion : vide (« /auth/callback »), laissée à la valeur du modèle
    (localhost) ou en http, aucune connexion ne serait possible."""
    with pytest.raises(ValidationError) as erreur:
        settings_sans_dotenv(ENVIRONMENT="production", SECRET_KEY="x" * 32, **SSO,
                             APP_PUBLIC_URL=url)
    message = erreur.value.errors()[0]["msg"]  # sans le lien d'aide de pydantic
    assert "APP_PUBLIC_URL" in message and "://" not in message  # valeur jamais citée


@pytest.mark.parametrize("url", ["https://tcd.exemple.test", "https://tcd.exemple.test/",
                                 "https://exemple.test:8443/tcd"])
def test_production_adresse_publique_https_acceptee(url):
    settings = settings_sans_dotenv(ENVIRONMENT="production", SECRET_KEY="x" * 32, **SSO,
                                    APP_PUBLIC_URL=url)
    assert settings.is_production


def test_developpement_sans_sso_demarre():
    """Hors production, le SSO peut rester vide (tests, poste de développement)."""
    settings = settings_sans_dotenv(ENVIRONMENT="development")
    assert settings.OIDC_ISSUER == "" and settings.OIDC_CLIENT_ID == ""


def test_developpement_genere_une_cle_ephemere():
    settings = settings_sans_dotenv(ENVIRONMENT="development")
    assert settings.SECRET_KEY  # générée, non vide
    assert not settings.is_production
