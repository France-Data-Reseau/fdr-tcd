"""Middlewares ASGI « purs » du socle HTTP.

- ``LimiteTailleCorpsMiddleware`` : 413 au-delà de ``MAX_REQUEST_BYTES``.
  Placé EN PREMIER (le plus à l'extérieur) : un corps trop gros n'est jamais
  lu en entier, ni par le parseur de formulaires (qui s'exécute avant les
  dépendances d'accès et la limitation de débit), ni par aucun middleware.
  * ``Content-Length`` annoncé trop grand : refus immédiat, sans rien lire ;
  * corps sans ``Content-Length`` (chunked) ou mensonger : compteur sur le
    flux, ``CorpsTropVolumineux`` (HTTPException 413) levée dès le
    dépassement, puis rendue par le gestionnaire d'erreurs HTTP de main.py.
- ``JournalAuditMiddleware`` : une ligne ``AUDIT_ECRITURE`` par requête
  d'écriture (ni GET, ni HEAD, ni OPTIONS) : méthode, chemin (sans query),
  statut, id de l'utilisateur de session ou « anonyme ». Jamais d'email.
  Écrite dans le journal d'audit commun (logger « audit », app/core/audit.py).
- ``JournalDureeMiddleware`` : durée de chaque appel /api/* (``DUREE_API``)
  et alerte ``REQUETE_LENTE`` au-delà de 2 s, quelle que soit la route.
"""

import logging
import time
from collections.abc import Callable

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.audit import journaliser
from app.core.security import EN_TETES_SECURITE, SESSION_EMAIL

journal_duree = logging.getLogger("app.duree")

# Au-delà, une requête est signalée (WARNING) : piste de supervision
SEUIL_REQUETE_LENTE_S = 2.0

MESSAGE_TROP_VOLUMINEUX = "Requête trop volumineuse."
TITRE_TROP_VOLUMINEUX = "Requête trop volumineuse"


def chemin_api(chemin: str) -> bool:
    return chemin == "/api" or chemin.startswith("/api/")


def reponse_json_erreur(message: str, status_code: int,
                        headers: dict[str, str] | None = None) -> JSONResponse:
    """Erreur JSON sobre de l'API : mêmes clés pour toutes les erreurs."""
    return JSONResponse(
        {"error": message, "detail": message}, status_code=status_code, headers=headers
    )


class CorpsTropVolumineux(HTTPException):
    """Corps de requête au-delà de la limite (détecté pendant la lecture)."""

    def __init__(self) -> None:
        super().__init__(status_code=413, detail=MESSAGE_TROP_VOLUMINEUX)


class LimiteTailleCorpsMiddleware:
    def __init__(self, app: ASGIApp, max_octets: int) -> None:
        self.app = app
        self.max_octets = max_octets

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        longueur = _content_length(scope)
        if longueur is not None and longueur > self.max_octets:
            await self._refuser(scope, receive, send)
            return

        recu = 0
        depasse = False

        async def receive_borne() -> Message:
            nonlocal recu, depasse
            if depasse:
                # Le flux n'est plus jamais lu après le dépassement : pour tout
                # nouvel appel (écoute de déconnexion…), la requête est close
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                recu += len(message.get("body", b""))
                if recu > self.max_octets:
                    depasse = True
                    raise CorpsTropVolumineux()
            return message

        await self.app(scope, receive_borne, send)

    async def _refuser(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = reponse_trop_volumineuse(Request(scope, receive))
        await response(scope, receive, send)


def _content_length(scope: Scope) -> int | None:
    for nom, valeur in scope.get("headers", []):
        if nom == b"content-length":
            try:
                return int(valeur)
            except ValueError:
                return None  # le serveur HTTP rejette déjà ce cas ; compteur sinon
    return None


def reponse_trop_volumineuse(request: Request) -> Response:
    """413 sobre, émis AVANT les middlewares de session et d'en-têtes."""
    from app.core.templating import render_erreur  # import tardif : pas de cycle

    if chemin_api(request.url.path):
        response: Response = reponse_json_erreur(MESSAGE_TROP_VOLUMINEUX, 413)
    else:
        response = render_erreur(
            request, TITRE_TROP_VOLUMINEUX,
            "Les informations envoyées dépassent la taille autorisée.", 413,
        )
    for nom, valeur in EN_TETES_SECURITE.items():
        response.headers[nom] = valeur
    response.headers["Cache-Control"] = "no-store"
    # Pas de « Connection: close » : fermer pendant que le client envoie encore
    # provoque un RST qui lui fait perdre la réponse. uvicorn jette le reste
    # du corps sans le mettre en mémoire (délai keep-alive borné).
    return response


class JournalAuditMiddleware:
    """Journal d'audit des écritures (à placer à l'intérieur de la session)."""

    METHODES_LECTURE = frozenset({"GET", "HEAD", "OPTIONS"})

    def __init__(self, app: ASGIApp,
                 resoudre_utilisateur: Callable[[str], int | None]) -> None:
        self.app = app
        self.resoudre_utilisateur = resoudre_utilisateur

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in self.METHODES_LECTURE:
            await self.app(scope, receive, send)
            return

        # Identité AVANT la requête : celle qui agit (un login part d'« anonyme »)
        session = scope.get("session") or {}
        email = session.get(SESSION_EMAIL) if isinstance(session, dict) else None
        statut: int | None = None

        async def send_capture(message: Message) -> None:
            nonlocal statut
            if message["type"] == "http.response.start":
                statut = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_capture)
        except Exception:
            await self._journaliser(scope, email, statut or 500)
            raise
        await self._journaliser(scope, email, statut or 500)

    async def _journaliser(self, scope: Scope, email: str | None, statut: int) -> None:
        utilisateur = "anonyme"
        if email:
            utilisateur = "inconnu"
            try:
                # Lecture via le cache des utilisateurs (I/O possible) : hors boucle
                identifiant = await run_in_threadpool(
                    self.resoudre_utilisateur, email
                )
                if identifiant:
                    utilisateur = str(identifiant)
            except Exception:  # le journal d'audit ne doit jamais casser la requête
                utilisateur = "inconnu"
        # Même journal d'audit que les connexions et les droits (logger
        # « audit ») ; valeurs nettoyées : un chemin contenant un retour à la
        # ligne encodé (%0A) ne peut pas forger une fausse ligne.
        journaliser(
            "AUDIT_ECRITURE",
            methode=scope["method"], chemin=scope.get("path", ""),
            statut=statut, utilisateur=utilisateur,
        )


class JournalDureeMiddleware:
    """Durée des appels d'API et alerte sur les requêtes lentes."""

    def __init__(self, app: ASGIApp, seuil_s: float = SEUIL_REQUETE_LENTE_S) -> None:
        self.app = app
        self.seuil_s = seuil_s

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        debut = time.perf_counter()
        statut = 500

        async def send_capture(message: Message) -> None:
            nonlocal statut
            if message["type"] == "http.response.start":
                statut = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_capture)
        finally:
            duree_ms = round((time.perf_counter() - debut) * 1000)
            chemin = scope.get("path", "")
            if duree_ms >= self.seuil_s * 1000:
                journal_duree.warning(
                    "REQUETE_LENTE methode=%s chemin=%s statut=%s duree_ms=%d",
                    scope["method"], chemin, statut, duree_ms,
                )
            elif chemin_api(chemin):
                journal_duree.info("DUREE_API chemin=%s statut=%s duree_ms=%d",
                                   chemin, statut, duree_ms)
