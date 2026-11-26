"""Menu principal (tuiles selon rôle) et supervision.

``/health`` ne fait AUCUNE I/O externe (ni Grist ni api-adresse) : c'est un
test de vivacité utilisé par le HEALTHCHECK Docker — une panne amont ne doit
pas provoquer de redémarrage en boucle d'une app saine.
"""

from fastapi import APIRouter, Depends, Request, Response

from app.core.templating import render
from app.dependencies import (
    get_settings,
    get_utilisateur_repository,
    require_auth,
)
from app.repositories.types import (
    DROIT_ADMINISTRATEUR,
    DROIT_EN_ATTENTE,
    UtilisateurRecord,
)

router = APIRouter()


@router.api_route("/health", methods=["GET", "HEAD"])
async def health() -> dict:
    # async et sans dépendance synchrone : ne passe jamais par le pool de
    # threads (répond même quand Grist sature ce pool). HEAD accepté (sondes).
    return {"statut": "ok", "version": get_settings().GIT_SHA}


@router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    # Requête automatique des navigateurs : l'application n'a pas d'icône
    # d'onglet (comme la v1). 204 au lieu de 404 : même rendu (icône par
    # défaut), sans erreur « Failed to load resource » dans la console.
    return Response(status_code=204)


@router.get("/")
def menu(request: Request, utilisateur: UtilisateurRecord = Depends(require_auth)):
    pending_count = 0
    if utilisateur.get("droits") == DROIT_ADMINISTRATEUR:
        pending_count = sum(
            1
            for u in get_utilisateur_repository().list_all()
            if u.get("droits") == DROIT_EN_ATTENTE
        )
    return render(
        request, "menu.html", {"pending_count": pending_count}, user=utilisateur
    )
