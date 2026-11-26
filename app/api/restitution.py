"""Restitution : page cartographique et API de données.

L'API exige une session valide (401 JSON sinon — parité v1) et est
rate-limitée modérément (anti-scraping). Le payload ne contient JAMAIS les
emails ni téléphones des contacts.

Cache : la page /cartographie ET la réponse 200 de l'API portent
``Cache-Control: private, no-cache`` (aucun cache partagé, revalidation à
chaque usage), que SecurityHeadersMiddleware respecte au lieu de poser
``no-store``. Un ``no-store`` sur l'une ou l'autre empêche le navigateur de
restaurer la carte au retour arrière (cache aller-retour) : filtres et onglet
perdus, données rechargées. Chrome tolère désormais une page ``no-store``
dans ce cache, Firefox non : la page elle-même doit donc en être exempte.
Toutes les autres pages vues avec une session restent en ``no-store``, la
réponse 401 aussi.

Contrepartie : le HTML de la carte (nom de l'utilisateur dans l'en-tête,
aucun email ni téléphone) peut rester dans le cache privé du navigateur.
La déconnexion le vide (``Clear-Site-Data: "cache"``, voir api/auth.py) :
un retour arrière après déconnexion ne réaffiche pas la carte.
"""

import asyncio

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.core.security import limiter
from app.core.templating import render
from app.dependencies import (
    get_collectivite_repository,
    get_current_user,
    get_restitution_service,
    require_auth,
)
from app.repositories.types import DROIT_EN_ATTENTE, UtilisateurRecord

router = APIRouter()

CACHE_CARTOGRAPHIE = "private, no-cache"


@router.get("/cartographie")
def restitution_page(
    request: Request, utilisateur: UtilisateurRecord = Depends(require_auth)
):
    reponse = render(
        request,
        "restitution.html",
        {"collectivites": get_collectivite_repository().list_sorted()},
        user=utilisateur,
    )
    # Pas de no-store : retour arrière restauré avec filtres et onglet (voir
    # la docstring du module), dans Firefox comme dans Chrome
    reponse.headers["Cache-Control"] = CACHE_CARTOGRAPHIE
    return reponse


@router.get("/api/cartographie/donnees")
@limiter.limit("30/minute")
async def api_restitution_donnees(request: Request):
    # Route async (gather interne) : la résolution du rôle, synchrone,
    # part dans un thread pour ne pas bloquer l'event loop.
    utilisateur = await asyncio.to_thread(get_current_user, request)
    if utilisateur is None or utilisateur.get("droits") == DROIT_EN_ATTENTE:
        return JSONResponse({"error": "Non autorisé"}, status_code=401)
    data = await get_restitution_service().build_payload()
    return JSONResponse(data, headers={"Cache-Control": CACHE_CARTOGRAPHIE})
