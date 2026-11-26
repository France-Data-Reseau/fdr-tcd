"""Configuration de l'application — tout vient du .env, zéro valeur en dur.

En production, l'application REFUSE de démarrer sans SECRET_KEY explicite
d'au moins 32 caractères, ni sans SSO configuré (OIDC_ISSUER et
OIDC_CLIENT_ID) : le SSO OIDC est le seul mode de connexion, une instance sans
SSO serait inaccessible à tous. De même sans Grist (GRIST_API_KEY,
GRIST_DOC_ID, GRIST_SERVER_URL non vides : docker compose transmet une
variable absente du .env en chaîne vide) ni sans APP_PUBLIC_URL en https hors
localhost (redirect URI du SSO, contrôle d'origine de la déconnexion). Les
erreurs de configuration n'affichent jamais les valeurs saisies
(``hide_input_in_errors``) : ni clé API, ni SECRET_KEY.
"""

import hashlib
import hmac
import logging
import secrets
from urllib.parse import urlsplit

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

# Longueur minimale de SECRET_KEY exigée en production (signature des cookies)
LONGUEUR_MIN_SECRET_KEY = 32
# Hôtes refusés pour APP_PUBLIC_URL en production (valeur du modèle .env.example)
_HOTES_LOCAUX = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def _adresse_publique_https(url: str) -> bool:
    """Vrai pour une adresse https dont l'hôte n'est pas la machine locale."""
    try:
        parties = urlsplit(url.strip())
        hote = parties.hostname
    except ValueError:  # syntaxe invalide (crochet IPv6 non fermé…)
        return False
    return (
        parties.scheme == "https" and bool(hote)
        and hote not in _HOTES_LOCAUX and not str(hote).endswith(".localhost")
    )


class Settings(BaseSettings):
    # Application
    ENVIRONMENT: str = "development" # "production", "test" ou "development"
    SECRET_KEY: str = ""
    APP_PUBLIC_URL: str = "http://localhost:8000"
    GIT_SHA: str = "dev"

    # Grist (source de données unique) — aucune valeur par défaut : tout en .env
    GRIST_API_KEY: str
    GRIST_DOC_ID: str
    GRIST_SERVER_URL: str

    # Client Grist
    GRIST_TIMEOUT_CONNECT: float = 5.0
    # 10 s : une lecture plus longue est une panne (relevé : < 0,2 s en temps
    # normal). Délai de lecture jamais relancé (voir grist_session.py).
    GRIST_TIMEOUT_READ: float = 10.0
    # Durée maximale d'un appel COMPLET (relances, en-têtes et corps) : le
    # délai de lecture ne borne que chaque réception. 0 (défaut) : 2 × délai
    # de lecture, au moins connexion + lecture (voir grist_session.py).
    GRIST_TIMEOUT_TOTAL: float = 0.0
    GRIST_RETRIES: int = 2
    # Attente maximale d'une connexion libre quand le pool vers Grist est plein
    GRIST_POOL_TIMEOUT: float = 10.0
    CACHE_TTL_SECONDS: int = 300
    # Mode dégradé : âge maximal de la copie servie si Grist est en panne
    # (réseau ou 5xx) après expiration du TTL — 0 le désactive
    CACHE_STALE_MAX_SECONDS: int = 3600

    # Sessions
    # Inactivité : durée de vie du cookie, prolongée à chaque requête
    SESSION_MAX_AGE_SECONDS: int = 3600
    # Durée ABSOLUE depuis l'authentification (12 h) : au-delà, la session est
    # vidée et l'utilisateur renvoyé vers /login, même s'il est resté actif.
    SESSION_ABSOLUTE_MAX_AGE_SECONDS: int = 12 * 3600
    # Sessions révoquées à la déconnexion (identifiant de session -> expiration),
    # côté serveur, sous /app/data (volume) : survit à un redémarrage
    SESSIONS_REVOQUEES_FILE: str = "data/sessions_revoquees.json"

    # Journal d'audit : clé de l'empreinte (HMAC-SHA256) des emails. Distincte
    # de SECRET_KEY pour qu'une rotation de SECRET_KEY ne rompe pas les
    # recherches dans les journaux. Absente : dérivée de SECRET_KEY (WARNING
    # au démarrage en production). Au moins 32 caractères en production.
    AUDIT_CLE_EMPREINTE: str = ""

    # Inscription anonyme (/inscription) — FERMÉE par défaut (liste fermée,
    # cadrage 2026-08-27). Faux : GET et POST /inscription répondent 404. Les
    # comptes sont créés par un administrateur dans BDD_Utilisateurs.
    INSCRIPTION_OUVERTE: bool = False

    # Taille maximale d'un corps de requête (octets) — l'application n'a
    # aucun envoi de fichier : 256 Kio couvrent largement les formulaires.
    MAX_REQUEST_BYTES: int = 256 * 1024

    # SSO OIDC (IdP de France Data Réseau — celui derrière l'instance Grist),
    # SEUL mode de connexion. OIDC_ISSUER et OIDC_CLIENT_ID sont obligatoires
    # en production ; vides hors production, la page de connexion n'offre
    # aucun moyen de se connecter. OIDC_CLIENT_SECRET est optionnel pour un
    # client public avec PKCE.
    OIDC_ISSUER: str = ""
    OIDC_CLIENT_ID: str = ""
    OIDC_CLIENT_SECRET: str = ""
    # Sécurité : refuser les identités dont l'email n'est
    # pas marqué vérifié par l'IdP. ACTIVÉ par défaut.
    OIDC_REQUIRE_EMAIL_VERIFIED: bool = True

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore",
        # Jamais de valeur (clé API, SECRET_KEY…) dans un message d'erreur
        hide_input_in_errors=True,
    )

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def cle_empreinte_audit(self) -> bytes:
        """Clé HMAC des empreintes d'email du journal d'audit (jamais journalisée)."""
        if self.AUDIT_CLE_EMPREINTE:
            return self.AUDIT_CLE_EMPREINTE.encode("utf-8")
        return hmac.new(
            self.SECRET_KEY.encode("utf-8"), b"fdr-tcd/empreinte-audit", hashlib.sha256
        ).digest()

    @model_validator(mode="after")
    def _verifier_durees_session(self) -> "Settings":
        if self.SESSION_ABSOLUTE_MAX_AGE_SECONDS <= 0:
            raise ValueError("SESSION_ABSOLUTE_MAX_AGE_SECONDS doit être positif")
        return self

    @model_validator(mode="after")
    def _exiger_secrets_en_production(self) -> "Settings":
        if self.is_production:
            if not self.SECRET_KEY:
                raise ValueError(
                    "Refus de démarrer en production — variable manquante : SECRET_KEY"
                )
            if len(self.SECRET_KEY) < LONGUEUR_MIN_SECRET_KEY:
                # Message sans la clé ni sa longueur exacte
                raise ValueError(
                    "Refus de démarrer en production — SECRET_KEY trop courte "
                    f"({LONGUEUR_MIN_SECRET_KEY} caractères minimum). Générer : "
                    'python -c "import secrets; print(secrets.token_urlsafe(32))"'
                )
            if self.AUDIT_CLE_EMPREINTE and (
                len(self.AUDIT_CLE_EMPREINTE) < LONGUEUR_MIN_SECRET_KEY
            ):
                raise ValueError(
                    "Refus de démarrer en production — AUDIT_CLE_EMPREINTE trop courte "
                    f"({LONGUEUR_MIN_SECRET_KEY} caractères minimum)"
                )
            manquantes = [
                nom for nom in ("OIDC_ISSUER", "OIDC_CLIENT_ID")
                if not getattr(self, nom).strip()
            ]
            if manquantes:
                raise ValueError(
                    "Refus de démarrer en production — SSO non configuré, "
                    f"variable manquante : {', '.join(manquantes)}"
                )
            manquantes = [
                nom for nom in ("GRIST_API_KEY", "GRIST_DOC_ID", "GRIST_SERVER_URL")
                if not getattr(self, nom).strip()
            ]
            if manquantes:
                raise ValueError(
                    "Refus de démarrer en production — Grist non configuré, "
                    f"variable manquante : {', '.join(manquantes)}"
                )
            if not _adresse_publique_https(self.APP_PUBLIC_URL):
                # Message sans la valeur saisie
                raise ValueError(
                    "Refus de démarrer en production — APP_PUBLIC_URL doit être "
                    "l'adresse publique de l'application, en https et hors "
                    "localhost (redirect URI du SSO)"
                )
            if not self.AUDIT_CLE_EMPREINTE:
                logger.warning(
                    "AUDIT_CLE_EMPREINTE absente — empreintes du journal d'audit "
                    "dérivées de SECRET_KEY (une rotation de SECRET_KEY changera "
                    "les empreintes)"
                )
        elif not self.SECRET_KEY:
            # Hors production : clé éphémère (les sessions ne survivent pas au redémarrage)
            object.__setattr__(self, "SECRET_KEY", secrets.token_urlsafe(32))
            logger.warning("SECRET_KEY absente — clé éphémère générée (développement)")
        return self
