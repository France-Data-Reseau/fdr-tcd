"""Injection de dépendances et contrôle d'accès.

- Fabriques ``@_singleton`` : singletons du processus, construits UNE seule
  fois même si plusieurs threads les demandent ensemble au démarrage (un
  ``lru_cache`` pouvait en construire deux, donc deux TableCache distincts :
  une écriture n'invalidait plus le cache lu ailleurs). Les tests appellent
  ``reset_singletons()`` — voir conftest.py.
- Dépendances d'accès : ``require_auth`` / ``require_editor`` /
  ``require_admin`` lèvent ``AuthRedirect`` (convertie en 303 par le handler
  de main.py). Le rôle est re-résolu à CHAQUE requête via le repository
  (cache 5 min) : la session ne contient que l'identité.
"""

import logging
import threading
from collections.abc import Callable, Mapping
from functools import wraps
from typing import Protocol, TypeVar, cast

from fastapi import HTTPException, Request
from pygrister.api import GristApi

from app.core.audit import empreinte_email, journaliser
from app.core.config import Settings
from app.core.revocation import RegistreRevocations
from app.core.security import (
    close_user_session,
    session_auth_at,
    session_email,
    session_expiree,
    session_sid,
)
from app.repositories.cache import TableCache
from app.repositories.cas_usage_repository import (
    CasUsageRepositoryProtocol,
    GristCasUsageRepository,
)
from app.repositories.collectivite_repository import (
    CollectiviteRepositoryProtocol,
    GristCollectiviteRepository,
)
from app.repositories.document_repository import (
    DocumentRepositoryProtocol,
    GristDocumentRepository,
)
from app.repositories.grist_session import build_grist_api
from app.repositories.partenaire_repository import (
    GristPartenaireRepository,
    PartenaireRepositoryProtocol,
)
from app.repositories.programme_repository import (
    GristProgrammeRepository,
    ProgrammeRepositoryProtocol,
)
from app.repositories.projet_repository import (
    GristProjetRepository,
    ProjetRepositoryProtocol,
)
from app.repositories.reference_repository import (
    GristReferenceRepository,
    ReferenceRepositoryProtocol,
)
from app.repositories.solution_repository import (
    GristSolutionRepository,
    SolutionRepositoryProtocol,
)
from app.repositories.types import (
    DROIT_ADMINISTRATEUR,
    DROIT_EN_ATTENTE,
    DROIT_EXTENTION,
    DROIT_LECTEUR,
    DROIT_VISITEUR,
    UtilisateurRecord,
)
from app.repositories.usage_projet_repository import (
    GristUsageProjetRepository,
    UsageProjetRepositoryProtocol,
)
from app.repositories.utilisateur_repository import (
    GristUtilisateurRepository,
    UtilisateurRepositoryProtocol,
)
from app.services.admin_service import AdminService
from app.services.auth_service import AuthService
from app.services.collectivite_service import CollectiviteService
from app.services.geocode_client import GeocodeClient
from app.services.oidc_service import OidcService
from app.services.projet_service import ProjetService
from app.services.restitution_service import RestitutionService

_logger = logging.getLogger(__name__)

# --- Fabriques ---

T = TypeVar("T")
T_co = TypeVar("T_co", covariant=True)

# Réentrant : une fabrique en appelle d'autres pendant sa construction. Un
# verrou unique pour toutes les fabriques exclut tout interblocage.
_verrou_fabriques = threading.RLock()


class _Fabrique(Protocol[T_co]):
    def __call__(self) -> T_co: ...

    def cache_clear(self) -> None: ...

    def construite(self) -> bool: ...


def _singleton(fabrique: Callable[[], T]) -> _Fabrique[T]:
    """Mémoïse une fabrique sans argument, construction protégée par verrou
    (double vérification : aucun verrou une fois l'instance construite).
    Même interface que ``lru_cache`` pour les tests (``cache_clear``), plus
    ``construite()`` : vrai si l'instance existe déjà (sans la construire)."""
    instance: list[T] = []

    @wraps(fabrique)
    def obtenir() -> T:
        try:
            return instance[0]
        except IndexError:
            pass
        with _verrou_fabriques:
            if not instance:
                instance.append(fabrique())
            return instance[0]

    def cache_clear() -> None:
        with _verrou_fabriques:
            instance.clear()

    def construite() -> bool:
        return bool(instance)

    obtenir.cache_clear = cache_clear  # type: ignore[attr-defined]
    obtenir.construite = construite  # type: ignore[attr-defined]
    return cast(_Fabrique[T], obtenir)


@_singleton
def get_settings() -> Settings:
    # Les champs requis (GRIST_*) sont fournis par l'environnement / le .env
    return Settings()  # pyright: ignore[reportCallIssue]


@_singleton
def get_grist_api() -> GristApi:
    return build_grist_api(get_settings())


@_singleton
def get_table_cache() -> TableCache:
    settings = get_settings()
    return TableCache(
        ttl_seconds=settings.CACHE_TTL_SECONDS,
        stale_max_seconds=settings.CACHE_STALE_MAX_SECONDS,
    )


@_singleton
def get_utilisateur_repository() -> UtilisateurRepositoryProtocol:
    return GristUtilisateurRepository(get_grist_api(), get_table_cache())


@_singleton
def get_collectivite_repository() -> CollectiviteRepositoryProtocol:
    return GristCollectiviteRepository(get_grist_api(), get_table_cache())


@_singleton
def get_reference_repository() -> ReferenceRepositoryProtocol:
    return GristReferenceRepository(get_grist_api(), get_table_cache())


@_singleton
def get_auth_service() -> AuthService:
    return AuthService(
        get_utilisateur_repository(),
    )


@_singleton
def get_admin_service() -> AdminService:
    return AdminService(get_utilisateur_repository())


@_singleton
def get_projet_repository() -> ProjetRepositoryProtocol:
    return GristProjetRepository(get_grist_api(), get_table_cache())


@_singleton
def get_collectivite_service() -> CollectiviteService:
    return CollectiviteService(
        get_collectivite_repository(),
        get_projet_repository(),
        get_reference_repository(),
        geocode=get_geocode_client(),
    )


@_singleton
def get_cas_usage_repository() -> CasUsageRepositoryProtocol:
    return GristCasUsageRepository(get_grist_api(), get_table_cache())


@_singleton
def get_partenaire_repository() -> PartenaireRepositoryProtocol:
    return GristPartenaireRepository(get_grist_api(), get_table_cache())


@_singleton
def get_programme_repository() -> ProgrammeRepositoryProtocol:
    return GristProgrammeRepository(get_grist_api(), get_table_cache())


@_singleton
def get_document_repository() -> DocumentRepositoryProtocol:
    return GristDocumentRepository(get_grist_api(), get_table_cache())


@_singleton
def get_usage_projet_repository() -> UsageProjetRepositoryProtocol:
    return GristUsageProjetRepository(get_grist_api(), get_table_cache())


@_singleton
def get_solution_repository() -> SolutionRepositoryProtocol:
    return GristSolutionRepository(get_grist_api(), get_table_cache())


@_singleton
def get_oidc_service() -> OidcService:
    return OidcService(get_settings())


@_singleton
def get_registre_revocations() -> RegistreRevocations:
    """Sessions révoquées à la déconnexion (fichier sous /app/data)."""
    reglages = get_settings()
    return RegistreRevocations(
        reglages.SESSIONS_REVOQUEES_FILE,
        duree_session_max=reglages.SESSION_ABSOLUTE_MAX_AGE_SECONDS,
    )


@_singleton
def get_geocode_client() -> GeocodeClient:
    # Singleton : porte le cache des résultats de géocodage
    return GeocodeClient()


@_singleton
def get_restitution_service() -> RestitutionService:
    return RestitutionService(
        get_collectivite_repository(),
        get_projet_repository(),
        get_cas_usage_repository(),
        get_partenaire_repository(),
        get_programme_repository(),
        get_document_repository(),
        get_reference_repository(),
        get_geocode_client(),
        get_usage_projet_repository(),
    )


@_singleton
def get_projet_service() -> ProjetService:
    return ProjetService(
        get_projet_repository(),
        get_collectivite_repository(),
        get_reference_repository(),
        get_cas_usage_repository(),
        get_partenaire_repository(),
        get_programme_repository(),
        get_document_repository(),
        get_usage_projet_repository(),
        get_solution_repository(),
    )


def reset_singletons() -> None:
    """Vide toutes les fabriques — réservé aux tests (isolation)."""
    for factory in (
        get_settings,
        get_grist_api,
        get_table_cache,
        get_utilisateur_repository,
        get_collectivite_repository,
        get_reference_repository,
        get_auth_service,
        get_admin_service,
        get_projet_repository,
        get_collectivite_service,
        get_cas_usage_repository,
        get_partenaire_repository,
        get_programme_repository,
        get_document_repository,
        get_usage_projet_repository,
        get_solution_repository,
        get_projet_service,
        get_geocode_client,
        get_restitution_service,
        get_oidc_service,
        get_registre_revocations,
    ):
        factory.cache_clear()


# --- Contrôle d'accès ---


class AuthRedirect(Exception):
    """Levée par les dépendances d'accès — convertie en redirection 303."""

    def __init__(self, url: str):
        super().__init__(url)
        self.url = url


def _session_encore_valide(request: Request, email: str) -> bool:
    """Durée absolue et révocation (déconnexion).

    Session invalide → vidée et tracée (SESSION_EXPIREE) : l'appelant voit un
    anonyme, ``require_auth`` renvoie donc vers /login. Une session sans
    identifiant (ouverte avant la révocation à la déconnexion) exige une
    reconnexion, comme une session sans ``auth_at``. Registre des révocations
    illisible au démarrage : toute session ouverte avant le démarrage est
    refusée (échec fermé, voir app/core/revocation.py).
    """
    motif = ""
    sid = session_sid(request)
    registre = get_registre_revocations()
    if session_expiree(request, get_settings().SESSION_ABSOLUTE_MAX_AGE_SECONDS):
        motif = "duree_absolue"
    elif sid is None:
        motif = "session_sans_identifiant"
    elif registre.est_revoquee(sid):
        motif = "session_revoquee"
    elif registre.anterieure_a_une_perte(session_auth_at(request)):
        motif = "registre_illisible"
    if not motif:
        return True
    close_user_session(request)
    journaliser("SESSION_EXPIREE", email=empreinte_email(email), motif=motif)
    return False


def get_current_user(request: Request) -> UtilisateurRecord | None:
    """Utilisateur de la requête : identité en session, rôle re-résolu."""
    email = session_email(request)
    if not email:
        return None
    if not _session_encore_valide(request, email):
        return None
    return get_utilisateur_repository().get_by_email(email)


def require_auth(request: Request) -> UtilisateurRecord:
    """Session valide exigée ; « En attente » est renvoyé vers acces-refuse."""
    utilisateur = get_current_user(request)
    if utilisateur is None:
        raise AuthRedirect("/login")
    if utilisateur.get("droits") == DROIT_EN_ATTENTE:
        raise AuthRedirect("/acces-refuse")
    return utilisateur


def require_editor(request: Request) -> UtilisateurRecord:
    """Droits d'édition exigés (Éditeur/Administrateur) — parité v1."""
    utilisateur = require_auth(request)
    if utilisateur.get("droits") in (DROIT_VISITEUR, DROIT_EXTENTION, DROIT_LECTEUR):
        raise AuthRedirect("/")
    return utilisateur


def require_admin(request: Request) -> UtilisateurRecord:
    utilisateur = require_auth(request)
    if utilisateur.get("droits") != DROIT_ADMINISTRATEUR:
        raise AuthRedirect("/")
    return utilisateur


def require_collectivite_ownership(
    utilisateur: UtilisateurRecord, collectivite_id: int
) -> None:
    """Anti-IDOR (B2) : un Éditeur n'accède qu'à SA collectivité — en lecture
    (GET) comme en écriture. Hors périmètre → 404 (ne confirme pas
    l'existence de l'identifiant). Administrateur exempté.
    """
    if utilisateur.get("droits") == DROIT_ADMINISTRATEUR:
        return
    if (utilisateur.get("collectivite") or 0) != collectivite_id:
        # 404 côté client (ne confirme pas l'existence) ; alerte explicite
        # côté serveur pour la supervision sécurité
        # Id du compte, jamais l'email (aucun email en clair dans les journaux)
        _logger.warning(
            "TENTATIVE_IDOR collectivite=%s par utilisateur=%s",
            collectivite_id, utilisateur.get("id", "?"),
        )
        raise HTTPException(status_code=404, detail="Page introuvable")


def require_projet_ownership(
    utilisateur: UtilisateurRecord, projet: Mapping[str, object] | None
) -> None:
    """Anti-IDOR projet : le projet doit appartenir au périmètre de
    l'utilisateur (une de ses collectivités porteuses). 404 sinon —
    y compris pour un projet inexistant (réponse uniforme).
    """
    if projet is None:
        raise HTTPException(status_code=404, detail="Page introuvable")
    if utilisateur.get("droits") == DROIT_ADMINISTRATEUR:
        return
    from app.repositories.base import ref_ids

    porteuses = ref_ids(projet.get("collectivites_porteuses"))
    if (utilisateur.get("collectivite") or 0) not in porteuses:
        _logger.warning(
            "TENTATIVE_IDOR projet=%s par utilisateur=%s",
            projet.get("id", "?"), utilisateur.get("id", "?"),
        )
        raise HTTPException(status_code=404, detail="Page introuvable")
