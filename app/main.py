"""Application « Cartographie Collaborative des projets TCD » — point d'entrée.

Fichier volontairement fin : middlewares + routers + handlers. Toute logique
vit dans services/ et repositories/ (voir docs_architecture/01_ARCHITECTURE.md).
"""

import asyncio
import contextlib
import logging
import sys
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any, TypeVar

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import PlainTextResponse, Response

from app import dependencies
from app.api import (
    admin,
    auth,
    collectivites,
    completion,
    menu,
    projets,
    restitution,
    sous_objets,
)
from app.core.journaux import FiltreMasquageGrist, configurer_journaux
from app.core.middlewares import (
    TITRE_TROP_VOLUMINEUX,
    JournalAuditMiddleware,
    JournalDureeMiddleware,
    LimiteTailleCorpsMiddleware,
    chemin_api,
    reponse_json_erreur,
)
from app.core.security import (
    CACHE_INTERDIT,
    EN_TETES_SECURITE,
    SecurityHeadersMiddleware,
    limiter,
)
from app.core.statiques import FichiersStatiques
from app.core.templating import BASE_DIR, render, render_erreur
from app.dependencies import AuthRedirect, get_settings
from app.repositories.base import GristError

settings = get_settings()

# Journaux : le handler racine et les loggers bavards (urllib3, uvicorn.error)
# masquent le DOC_ID et l'URL Grist ; /health est retiré du journal d'accès.
_handler_console = logging.StreamHandler(sys.stdout)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    handlers=[_handler_console],
)
configurer_journaux(
    FiltreMasquageGrist(
        doc_id=settings.GRIST_DOC_ID,
        serveur_url=settings.GRIST_SERVER_URL,
        cle_api=settings.GRIST_API_KEY,
    ),
    handlers_racine=logging.getLogger().handlers,
)
logger = logging.getLogger(__name__)

# Vérification du schéma Grist : délai global d'une vérification, puis
# intervalle entre deux vérifications (secondes)
DELAI_VERIFICATION_SCHEMA = 120.0
INTERVALLE_VERIFICATION_SCHEMA = 6 * 3600.0

T = TypeVar("T")


async def _en_thread_demon(fonction: Callable[..., T], *args: Any) -> T:
    """Exécute ``fonction`` dans un thread démon et attend son résultat.

    Contrairement à ``asyncio.to_thread``, un appel resté bloqué (Grist muet)
    n'empêche pas l'arrêt du processus : l'arrêt n'attend pas ce thread.
    """
    boucle = asyncio.get_running_loop()
    futur: asyncio.Future[T] = boucle.create_future()

    def _poser(resultat: Any, erreur: BaseException | None) -> None:
        if futur.done():  # délai dépassé ou arrêt : résultat ignoré
            return
        if erreur is not None:
            futur.set_exception(erreur)
        else:
            futur.set_result(resultat)

    def _cible() -> None:
        try:
            resultat, erreur = fonction(*args), None
        except Exception as exc:  # transmise telle quelle à l'appelant
            resultat, erreur = None, exc
        with contextlib.suppress(RuntimeError):  # boucle déjà fermée
            boucle.call_soon_threadsafe(_poser, resultat, erreur)

    threading.Thread(target=_cible, name="verification-schema", daemon=True).start()
    return await futur


async def verifier_schema_en_fond(delai: float = DELAI_VERIFICATION_SCHEMA) -> None:
    """Vérification du schéma Grist, en tâche de fond (jamais bloquante).

    Alerte CRITICAL si une table ou une colonne attendue a disparu — et
    seulement dans ce cas. Une erreur HTTP de Grist n'est pas une divergence :
    WARNING (panne passagère, 429, 5xx : nouvel essai au cycle suivant) ou
    ERROR (401/403 : clé API refusée ; 404 : document introuvable). Le port
    est ouvert sans l'attendre : un Grist lent ne retarde plus le démarrage.
    """
    from scripts.check_grist_schema import VerificationImpossible, verifier_schema

    try:
        api = dependencies.get_grist_api()
        divergences = await asyncio.wait_for(
            _en_thread_demon(verifier_schema, api), timeout=delai
        )
    except TimeoutError:
        logger.warning(
            "Vérification du schéma Grist abandonnée après %.0f s (Grist injoignable ?)",
            delai,
        )
        return
    except VerificationImpossible as exc:
        if exc.statut in (401, 403):
            logger.error("Vérification du schéma Grist impossible : clé API refusée (%s)", exc)
        elif exc.statut == 404:
            logger.error("Vérification du schéma Grist impossible : document "
                         "introuvable (%s)", exc)
        else:
            logger.warning("Vérification du schéma Grist impossible (%s) — nouvel "
                           "essai au prochain cycle", exc)
        return
    except Exception as exc:  # jamais bloquant (Grist indisponible, tests…)
        logger.warning("Vérification du schéma Grist impossible : %s",
                       type(exc).__name__)
        return
    if divergences:
        for d in divergences:
            logger.critical("Schéma Grist : %s", d)
        logger.critical("Schéma Grist DIVERGENT (%d écarts) — corriger au plus vite",
                        len(divergences))
    else:
        logger.info("Schéma Grist conforme")


async def surveiller_schema(intervalle: float = INTERVALLE_VERIFICATION_SCHEMA) -> None:
    """Vérifie le schéma au démarrage, puis périodiquement (colonne renommée à
    chaud dans Grist : alerte CRITICAL sans attendre un redémarrage)."""
    while True:
        await verifier_schema_en_fond()
        await asyncio.sleep(intervalle)


def _initialiser_singletons() -> None:
    """Instancie les fabriques @lru_cache AVANT de servir (aucune I/O).

    Deux premiers appels simultanés depuis le pool de threads pourraient
    sinon créer deux instances (dont deux caches de tables distincts).
    """
    try:
        # Registre des sessions révoquées lu dès maintenant : un fichier
        # illisible est signalé au démarrage (ERROR), et l'échec fermé part
        # de cet instant (voir app/core/revocation.py)
        dependencies.get_registre_revocations().charger()
        dependencies.get_utilisateur_repository()
        dependencies.get_auth_service()
        dependencies.get_admin_service()
        dependencies.get_collectivite_service()
        dependencies.get_projet_service()
        dependencies.get_restitution_service()
    except Exception as exc:  # jamais bloquant : création paresseuse en repli
        logger.warning("Initialisation anticipée des services impossible : %s",
                       type(exc).__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    reglages = get_settings()
    logger.info("Démarrage : ENVIRONMENT=%s, SSO=%s, version=%s",
                reglages.ENVIRONMENT,
                "configuré" if reglages.OIDC_ISSUER and reglages.OIDC_CLIENT_ID
                else "non configuré",
                reglages.GIT_SHA)
    _initialiser_singletons()
    # Lancée maintenant, exécutée dès que le serveur accepte les connexions
    verification = asyncio.create_task(surveiller_schema())
    try:
        yield
    finally:
        if not verification.done():
            verification.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await verification


app = FastAPI(lifespan=lifespan, debug=False, docs_url=None, redoc_url=None,
              openapi_url=None)


def _id_utilisateur(email: str) -> int | None:
    """Id de l'utilisateur de session, pour le journal d'audit (jamais l'email)."""
    record = dependencies.get_utilisateur_repository().get_by_email(email)
    return (record.get("id") or None) if record else None


# Ordre des middlewares (le dernier ajouté est le plus extérieur) :
#   taille du corps → session → en-têtes de sécurité → journal d'audit
#   → durée → routes.
# La limite de taille passe EN PREMIER : aucun corps trop gros n'est lu.
# Tous sont des middlewares ASGI « purs » (aucun BaseHTTPMiddleware).
# SECRET_KEY exigée (32 caractères minimum) en production (config.py).
app.add_middleware(JournalDureeMiddleware)
app.add_middleware(JournalAuditMiddleware, resoudre_utilisateur=_id_utilisateur)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.SECRET_KEY,
    https_only=settings.is_production,
    same_site="lax",
    max_age=settings.SESSION_MAX_AGE_SECONDS,
)
app.add_middleware(LimiteTailleCorpsMiddleware, max_octets=settings.MAX_REQUEST_BYTES)

app.state.limiter = limiter

app.mount("/static", FichiersStatiques(directory=str(BASE_DIR / "static")), name="static")

app.include_router(menu.router)
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(completion.router)
app.include_router(collectivites.router)
app.include_router(projets.router)
app.include_router(sous_objets.router)
app.include_router(restitution.router)


@app.exception_handler(AuthRedirect)
async def auth_redirect_handler(request: Request, exc: AuthRedirect):
    return RedirectResponse(url=exc.url, status_code=303)


def _secondes_avant_reessai(request: Request, exc: RateLimitExceeded) -> int:
    """Délai avant la fin de la fenêtre de limitation (60 s à défaut)."""
    try:
        limite, cles = request.state.view_rate_limit
        reset, _restant = request.app.state.limiter.limiter.get_window_stats(limite, *cles)
        return max(1, int(reset - time.time()) + 1)
    except Exception:
        try:
            return max(1, int(exc.limit.limit.get_expiry()))  # type: ignore[union-attr]
        except Exception:
            return 60


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    entetes = {"Retry-After": str(_secondes_avant_reessai(request, exc))}
    if chemin_api(request.url.path):
        return reponse_json_erreur(
            "Trop de requêtes — patientez une minute puis réessayez.", 429, entetes
        )
    response = render(request, "erreur.html", {
        "titre": "Trop de tentatives",
        "message": "Trop de tentatives — patientez une minute puis réessayez.",
    }, status_code=429)
    response.headers.update(entetes)
    return response


@app.exception_handler(GristError)
async def grist_error_handler(request: Request, exc: GristError):
    # Message sobre : jamais de détail technique côté utilisateur
    logger.error("Erreur Grist remontée à l'utilisateur : %s", exc)
    if chemin_api(request.url.path):
        return reponse_json_erreur("Service de données momentanément indisponible", 503)
    return render(request, "erreur.html", {
        "titre": "Service indisponible",
        "message": "Le service de données est momentanément indisponible. "
                   "Réessayez dans quelques instants.",
    }, status_code=503)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    # 404 (anti-IDOR, route inconnue), 403 (CSRF), 413 (corps trop gros) :
    # page stylée pour le navigateur, JSON pour l'API — parité avec
    # grist_error_handler.
    detail = str(exc.detail) if exc.detail else ""
    if chemin_api(request.url.path):
        return reponse_json_erreur(detail or "Erreur", exc.status_code)
    titres = {403: "Accès refusé", 404: "Page introuvable", 413: TITRE_TROP_VOLUMINEUX}
    return render_erreur(
        request,
        titres.get(exc.status_code, "Erreur"),
        detail or "Une erreur est survenue.",
        exc.status_code,
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    # Jamais de nom de champ interne ni de valeur saisie (ni réponse ni journal)
    logger.info("Requête invalide (422) : %s %s (%d erreur(s))",
                request.method, request.url.path, len(exc.errors()))
    if chemin_api(request.url.path):
        return reponse_json_erreur("Requête invalide.", 422)
    return render_erreur(
        request,
        "Requête invalide",
        "Les informations transmises sont invalides ou incomplètes. "
        "Revenez à la page précédente et réessayez.",
        422,
    )


@app.exception_handler(Exception)
async def erreur_interne_handler(request: Request, exc: Exception) -> Response:
    # La trace complète est journalisée par le serveur (uvicorn.error, filtrée
    # par FiltreMasquageGrist) ; ici une ligne de contexte, sans message.
    logger.error("Erreur interne (500) : %s %s — %s",
                 request.method, request.url.path, type(exc).__name__)
    message = "Une erreur interne est survenue. Réessayez dans quelques instants."
    try:
        if chemin_api(request.url.path):
            response: Response = reponse_json_erreur("Erreur interne", 500)
        else:
            response = render_erreur(request, "Erreur interne", message, 500)
    except Exception:  # la page d'erreur elle-même ne doit pas échouer
        response = PlainTextResponse(message, status_code=500)
    # Émise hors des middlewares (ServerErrorMiddleware) : en-têtes posés ici
    for nom, valeur in EN_TETES_SECURITE.items():
        response.headers[nom] = valeur
    response.headers["Cache-Control"] = CACHE_INTERDIT
    return response
