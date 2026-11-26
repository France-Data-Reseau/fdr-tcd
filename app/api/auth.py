"""Routes d'authentification : SSO OIDC, inscription, élévation, logout.

Le SSO OIDC (Keycloak de France Data Réseau) est le SEUL mode de connexion :
l'identité est prouvée par l'IdP, l'autorisation vient de BDD_Utilisateurs
(liste fermée). Aucun autre moyen de connexion : ni formulaire local
d'identifiants, ni lien envoyé par email.

Sécurité (voir 02_AUTHENTIFICATION.md / 03_SECURITE.md) :
- réponses NEUTRES à l'inscription (anti-énumération) ; inscription FERMÉE
  par défaut (``INSCRIPTION_OUVERTE``) : 404 sur GET et POST ;
- callback OIDC sobre en cas d'échec ; ``/auth/sso`` et ``/auth/callback``
  limités par IP (``LIMITE_SSO``) ;
- CSRF vérifié sur tous les POST, déconnexion comprise (POST /logout : un
  jeton périmé n'est toléré que pour une requête de même origine attestée
  par le navigateur) ; la déconnexion révoque la session côté serveur, une
  reconnexion aussi celle qu'elle remplace ; ``/auth/sso`` ne relance pas de
  flux si une session valide existe ;
- connexions, échecs et déconnexions tracés dans le journal d'audit, sans
  email en clair (voir app/core/audit.py).
"""

import asyncio
import logging

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from slowapi.util import get_remote_address

from app.core.audit import empreinte_email, journaliser
from app.core.flash import flash
from app.core.security import (
    close_user_session,
    limiter,
    open_user_session,
    requete_meme_origine,
    session_auth_at,
    session_email,
    session_sid,
    verify_csrf,
)
from app.core.templating import render
from app.dependencies import (
    get_auth_service,
    get_collectivite_repository,
    get_current_user,
    get_oidc_service,
    get_registre_revocations,
    get_settings,
    get_utilisateur_repository,
    require_auth,
)
from app.repositories.types import DROIT_EN_ATTENTE
from app.services.types import InscriptionForm

logger = logging.getLogger(__name__)
router = APIRouter()

# Aucun email n'est envoyé par l'application : le message n'en promet pas
MESSAGE_NEUTRE_INSCRIPTION = (
    "Votre demande a été prise en compte. Un administrateur la traitera "
    "prochainement."
)


@router.get("/login")
def login_page(request: Request):
    if get_current_user(request) is not None:
        return RedirectResponse(url="/", status_code=303)
    return render(
        request,
        "login.html",
        {"sso_actif": get_oidc_service().enabled},
    )


# Déconnexion : vide le cache du navigateur pour l'application (voir logout)
EFFACEMENT_CACHE = '"cache"'
# Limite par IP (IPv6 : préfixe /64) du démarrage et du retour du flux SSO :
# chaque appel peut solliciter l'IdP (découverte, échange du code) et Grist.
# Large pour un usage normal (une connexion par journée de travail), même
# derrière une adresse partagée.
LIMITE_SSO = "20/minute"


def _exiger_sso_actif():
    """SSO configuré (OIDC_ISSUER et OIDC_CLIENT_ID) — sinon 404."""
    service = get_oidc_service()
    if not service.enabled:
        raise HTTPException(status_code=404, detail="Page introuvable")
    return service


def _revoquer_session_courante(request: Request) -> None:
    """Inscrit la session de la requête au registre des révocations (jusqu'à
    sa fin naturelle) : une copie de son cookie n'est plus acceptée."""
    auth_at = session_auth_at(request)
    if auth_at is not None:
        get_registre_revocations().revoquer(
            session_sid(request),
            auth_at + get_settings().SESSION_ABSOLUTE_MAX_AGE_SECONDS,
        )


@router.get("/auth/sso")
@limiter.limit(LIMITE_SSO)
async def sso_demarrer(request: Request):
    """Démarre le flux OIDC vers l'IdP de France Data Réseau.

    Session déjà valide : retour à l'accueil, sans flux (comme /login). Une
    page tierce qui envoie le navigateur ici (navigation de premier niveau,
    cookie SameSite=Lax envoyé) ne peut donc plus provoquer une reconnexion
    silencieuse, qui changeait la session et son jeton CSRF.
    """
    service = _exiger_sso_actif()
    if session_email(request) and await asyncio.to_thread(get_current_user, request):
        return RedirectResponse(url="/", status_code=303)
    try:
        url = await service.authorize_redirect_url(request)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("SSO : démarrage impossible (%s)", type(exc).__name__)
        flash(request, "Le service d'authentification est momentanément indisponible.",
              "error")
        return RedirectResponse(url="/login", status_code=303)
    return RedirectResponse(url=url, status_code=303)


@router.get("/auth/callback")
@limiter.limit(LIMITE_SSO)
async def sso_callback(request: Request):
    """Retour de l'IdP : email vérifié → session si le compte existe."""
    service = _exiger_sso_actif()
    ip = get_remote_address(request)
    email = await service.fetch_verified_email(request)
    if email is None:
        journaliser("LOGIN_ECHEC", email="-", ip=ip, mode="oidc", motif="idp")
        flash(request, "La connexion via France Data Réseau a échoué. Réessayez.",
              "error")
        return RedirectResponse(url="/login", status_code=303)
    utilisateur = await asyncio.to_thread(
        get_utilisateur_repository().get_by_email, email
    )
    if utilisateur is None:
        # Liste fermée (cadrage 2026-08-27) : identité vérifiée par l'IdP mais
        # aucun compte applicatif -> accès refusé. Les comptes sont créés par un
        # administrateur (pas d'auto-inscription).
        journaliser("LOGIN_ECHEC", email=empreinte_email(email), ip=ip, mode="oidc",
                    motif="compte_absent")
        flash(request, "Votre compte n'est pas encore autorisé sur la "
                       "plateforme. Contactez un administrateur FNCCR.", "error")
        return RedirectResponse(url="/login", status_code=303)
    # La session précédente de ce navigateur, s'il en avait une, est remplacée :
    # révoquée, pour qu'une copie de son cookie ne reste pas valide (écriture
    # du registre hors de la boucle d'événements)
    await asyncio.to_thread(_revoquer_session_courante, request)
    open_user_session(request, str(utilisateur.get("email", "")))
    journaliser("LOGIN_OK", email=empreinte_email(email), ip=ip, mode="oidc",
                compte=utilisateur.get("id", ""))
    if utilisateur.get("droits") == DROIT_EN_ATTENTE:
        return RedirectResponse(url="/acces-refuse", status_code=303)
    flash(request, f"Bienvenue, {utilisateur.get('prenom', '')} !")
    return RedirectResponse(url="/", status_code=303)


def _exiger_inscription_ouverte() -> None:
    """Inscription fermée (défaut) : la route n'existe pas (404).

    Dépendance résolue AVANT le rate limiting et la vérification CSRF : une
    route fermée répond toujours 404, jamais 403 ni 429.
    """
    if not get_settings().INSCRIPTION_OUVERTE:
        raise HTTPException(status_code=404, detail="Page introuvable")


@router.get("/inscription", dependencies=[Depends(_exiger_inscription_ouverte)])
def inscription_page(request: Request):
    collectivites = get_collectivite_repository().list_sorted()
    return render(
        request,
        "inscription.html",
        {
            "collectivites": collectivites,
            "prefill_email": request.session.pop("prefill_email", ""),
        },
    )


@router.post("/inscription", dependencies=[Depends(_exiger_inscription_ouverte)])
@limiter.limit("5/minute")
def inscription_submit(
    request: Request,
    prenom: str = Form(""),
    nom: str = Form(""),
    email: str = Form(""),
    organisation: str = Form(""),
    collectivite: str = Form("0"),
    csrf_token: str = Form(""),
):
    verify_csrf(request, csrf_token)
    collectivites = get_collectivite_repository()
    try:
        collectivite_id = max(0, int(collectivite or 0))
    except ValueError:
        collectivite_id = 0
    # Collectivité inconnue (identifiant forgé) ramenée à « aucune »
    collectivite_nom = collectivites.get_nom(collectivite_id) if collectivite_id else ""
    if not collectivite_nom:
        collectivite_id = 0
    try:
        formulaire = InscriptionForm(
            prenom=prenom,
            nom=nom,
            email=email,
            organisation=organisation,
            collectivite_id=collectivite_id,
            collectivite_nom=collectivite_nom,
        )
    except ValidationError:
        flash(
            request,
            "Formulaire incomplet ou invalide — vérifiez le prénom, le nom, "
            "et l'adresse email.",
            "error",
        )
        return RedirectResponse(url="/inscription", status_code=303)
    get_auth_service().register(formulaire)
    # Même message que l'email existe déjà ou non (anti-énumération)
    flash(request, MESSAGE_NEUTRE_INSCRIPTION)
    return RedirectResponse(url="/login", status_code=303)


@router.get("/acces-refuse")
def acces_refuse_page(request: Request):
    utilisateur = get_current_user(request)
    droits = utilisateur.get("droits", "") if utilisateur else DROIT_EN_ATTENTE
    return render(request, "acces_refuse.html", {"droits": droits}, user=utilisateur)


@router.post("/demande-modification")
@limiter.limit("5/minute")
def demande_modification(request: Request, csrf_token: str = Form("")):
    verify_csrf(request, csrf_token)
    utilisateur = require_auth(request)
    if get_auth_service().request_elevation(utilisateur):
        flash(
            request,
            "Votre demande de modification a été envoyée. Un administrateur la "
            "validera prochainement.",
        )
    else:
        flash(request, "Action non autorisée.", "error")
    return RedirectResponse(url="/", status_code=303)


@router.post("/logout")
def logout(request: Request, csrf_token: str = Form("")):
    """Déconnexion — POST avec jeton CSRF (une image ou un lien piégé ne
    peut plus déconnecter l'utilisateur). Sans session ouverte, rien à
    fermer : retour à /login sans exiger de jeton.

    Jeton périmé (onglet chargé avant une reconnexion, qui a régénéré le
    jeton) : la déconnexion est quand même faite si le NAVIGATEUR atteste
    que le formulaire vient de l'application (``requete_meme_origine``) ;
    sinon 403. La session est RÉVOQUÉE côté serveur : une copie du cookie
    n'est plus acceptée (voir 03_SECURITE.md pour la limite : registre non
    inscriptible).

    ``Clear-Site-Data: "cache"`` vide le cache du navigateur pour
    l'application, cache aller-retour compris : la page /cartographie, seule
    page connectée cachable (« private, no-cache », voir api/restitution.py),
    n'est plus réaffichée par un retour arrière après la déconnexion (poste
    partagé). En-tête honoré en contexte sécurisé seulement (HTTPS derrière
    le proxy, ou 127.0.0.1) ; les statiques sont retéléchargés ensuite.
    """
    email = session_email(request)
    if email:
        ip = get_remote_address(request)
        jeton = ""
        try:
            verify_csrf(request, csrf_token)
        except HTTPException:
            if not requete_meme_origine(request, get_settings().APP_PUBLIC_URL):
                raise
            jeton = "perime"
        _revoquer_session_courante(request)
        champs: dict[str, object] = {"email": empreinte_email(email), "ip": ip}
        if jeton:
            champs["jeton"] = jeton
        journaliser("LOGOUT", **champs)
    close_user_session(request)
    return RedirectResponse(
        url="/login", status_code=303, headers={"Clear-Site-Data": EFFACEMENT_CACHE}
    )


@router.get("/logout")
def logout_get(request: Request):
    """GET ne déconnecte plus (anciens liens, favoris) : retour à l'accueil."""
    return RedirectResponse(url="/", status_code=303)
