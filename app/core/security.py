"""Sécurité HTTP : headers, CSRF, session, rate limiting.

Répartition des headers (un seul émetteur par header — voir 03_SECURITE.md) :
- l'app pose CSP, X-Content-Type-Options, Referrer-Policy, Permissions-Policy,
  et Cache-Control: no-store sur /api/* et sur toute page vue avec une session,
  sauf réponse qui impose elle-même « no-cache » (page /cartographie et ses
  données, en « private, no-cache » : retour arrière restauré ; voir
  api/restitution.py) ;
- le proxy frontal pose HSTS (il termine TLS : nginx-proxy pour la cible
  FNCCR).

Session : on n'y stocke que l'IDENTITÉ (email), l'instant de
l'authentification (``auth_at``) et un identifiant aléatoire de session
(``sid``, révoqué à la déconnexion — voir app/core/revocation.py). Le rôle est
re-résolu à chaque requête via le repository utilisateurs (cache 5 min) — une
rétrogradation par l'admin prend effet en quelques minutes. La session est
vidée au-delà d'une durée ABSOLUE depuis l'authentification et après une
déconnexion (copie du cookie comprise ; voir dependencies.py).
"""

import ipaddress
import secrets
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

SESSION_EMAIL = "email"
SESSION_AUTH_AT = "auth_at"
SESSION_SID = "sid"
# Tolérance aux petits recalages d'horloge (auth_at légèrement dans le futur)
_DERIVE_HORLOGE_SECONDES = 60

# Politique CSP : scripts externalisés (zéro inline), styles inline tolérés
# (attributs style= des templates v1), police Inter auto-hébergée (font-src
# 'self', plus aucun appel à Google Fonts).
# img-src garde « https: » : les logos des collectivités (colonne url_logo,
# saisie libre dans le formulaire collectivité) sont des URL https vers des
# sites quelconques, en plus des tuiles OpenStreetMap — une liste d'hôtes
# casserait l'affichage de ces logos. « data: » : images en ligne de Leaflet.
_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self'; "
    "img-src 'self' data: https:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'self'"
)

# En-têtes posés sur TOUTE réponse de l'application (y compris les réponses
# émises avant les middlewares, ex. 413 du middleware de taille de corps).
EN_TETES_SECURITE: dict[str, str] = {
    "X-Frame-Options": "SAMEORIGIN",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": _CSP,
}

# Réponses jamais mises en cache (navigateur, proxy) : pages vues avec une
# session utilisateur (/admin liste des emails…) et API JSON. Exception : une
# route qui pose elle-même « no-cache » (seules /cartographie et ses données,
# « private, no-cache », pour que le navigateur restaure la carte au retour
# arrière ; la déconnexion vide alors le cache par Clear-Site-Data).
CACHE_INTERDIT = "no-store"


def reponse_non_cachable(chemin: str, session: Mapping[str, Any] | None) -> bool:
    """Vrai pour /api/* et pour toute réponse servie à une session ouverte.

    /static est exclu : ses fichiers sont publics et versionnés (cache long).
    """
    if chemin == "/api" or chemin.startswith("/api/"):
        return True
    if chemin.startswith("/static/"):
        return False
    return bool(session and session.get(SESSION_EMAIL))


class SecurityHeadersMiddleware:
    """Pose les en-têtes de sécurité et la politique de cache.

    Middleware ASGI « pur » (et non BaseHTTPMiddleware) : il ne s'interpose
    pas dans la lecture du corps, si bien qu'une exception levée par le
    middleware de taille de corps atteint intacte les gestionnaires d'erreurs.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_avec_en_tetes(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for nom, valeur in EN_TETES_SECURITE.items():
                    headers[nom] = valeur
                # Session lue au début de la réponse, donc APRÈS la route : une
                # connexion qui vient d'aboutir est déjà couverte, une
                # déconnexion ne l'est plus. Une route qui impose elle-même la
                # revalidation (« no-cache », ex. ETag + 304) est respectée.
                if reponse_non_cachable(scope.get("path", ""), scope.get("session")):
                    actuel = headers.get("Cache-Control", "").lower()
                    if "no-cache" not in actuel and "no-store" not in actuel:
                        headers["Cache-Control"] = CACHE_INTERDIT
            await send(message)

        await self.app(scope, receive, send_avec_en_tetes)


# --- Rate limiting ---
# Derrière le proxy (nginx-proxy), l'IP réelle vient du proxy : uvicorn est
# lancé avec --proxy-headers et la variable FORWARDED_ALLOW_IPS (« * » par
# défaut dans l'image ; à fixer sur l'IP du seul proxy en production), ce qui
# fait pointer request.client sur l'IP transmise par X-Forwarded-For.

# Préfixe IPv6 attribué à un abonné (box, site) : une seule « adresse » pour
# les limites de débit, sinon les 2^64 adresses d'un même préfixe donnent
# chacune un compteur neuf
PREFIXE_IPV6_LIMITES = 64


def cle_ip(ip: str) -> str:
    """Adresse retenue pour les limites de débit : l'IPv4 telle quelle (IPv6
    mappée comprise), le préfixe /64 pour une IPv6. Valeur non reconnue (nom
    d'hôte des tests…) : inchangée."""
    try:
        adresse = ipaddress.ip_address(ip.strip())
    except ValueError:
        return ip
    if isinstance(adresse, ipaddress.IPv6Address):
        if adresse.ipv4_mapped is not None:
            return str(adresse.ipv4_mapped)
        return str(ipaddress.ip_network(f"{adresse}/{PREFIXE_IPV6_LIMITES}", strict=False))
    return str(adresse)


def adresse_limitee(request: Request) -> str:
    """Clé slowapi : adresse du client, IPv6 regroupée par préfixe /64."""
    return cle_ip(get_remote_address(request))


limiter = Limiter(key_func=adresse_limitee)


# --- Comparaison de jetons (CSRF, state OIDC, nonce) ---


def jetons_egaux(fourni: object, attendu: object) -> bool:
    """Comparaison à temps constant, SUR DES OCTETS.

    ``secrets.compare_digest`` lève TypeError sur deux ``str`` non ASCII :
    un jeton falsifié contenant « é » donnait une erreur 500. Encodés en
    UTF-8, tous les jetons se comparent ; un type inattendu ou un jeton vide
    est simplement refusé.
    """
    if not isinstance(fourni, str) or not isinstance(attendu, str):
        return False
    if not fourni or not attendu:
        return False
    return secrets.compare_digest(
        fourni.encode("utf-8", "surrogatepass"),
        attendu.encode("utf-8", "surrogatepass"),
    )


# --- CSRF (jeton de session, vérifié sur tous les POST) ---


def get_csrf_token(request: Request) -> str:
    if "csrf_token" not in request.session:
        request.session["csrf_token"] = secrets.token_urlsafe(32)
    return request.session["csrf_token"]


def verify_csrf(request: Request, token: str | None) -> None:
    if not jetons_egaux(token, request.session.get("csrf_token", "")):
        raise HTTPException(
            status_code=403,
            detail="Jeton CSRF invalide — rechargez la page et réessayez.",
        )


_PORTS_PAR_DEFAUT = {"http": 80, "https": 443}


def _origine(url: str) -> str:
    """« schéma://hôte[:port] » normalisé (minuscules, port par défaut omis,
    sans chemin) ; chaîne vide si l'URL n'a pas cette forme."""
    try:
        parties = urlsplit(url.strip())
        port = parties.port
    except ValueError:
        return ""
    schema = parties.scheme.lower()
    hote = (parties.hostname or "").lower()
    if not schema or not hote:
        return ""
    if ":" in hote:  # IPv6
        hote = f"[{hote}]"
    if port is None or port == _PORTS_PAR_DEFAUT.get(schema):
        return f"{schema}://{hote}"
    return f"{schema}://{hote}:{port}"


def requete_meme_origine(request: Request, url_publique: str) -> bool:
    """Vrai si le NAVIGATEUR atteste que la requête vient d'une page de
    l'application elle-même.

    - ``Sec-Fetch-Site`` présent : il fait foi, seule la valeur
      ``same-origin`` est acceptée (``same-site`` ne suffit pas : deux
      sous-domaines du même site sont same-site) ;
    - sinon ``Origin`` doit être égale à l'origine de ``APP_PUBLIC_URL``
      (``null`` refusé) ;
    - ni l'un ni l'autre : faux. Ni ``Referer`` ni ``Host`` ne sont pris en
      compte. Ces en-têtes ne peuvent pas être posés par le script d'une page
      tierce : ils distinguent un formulaire de l'application d'un
      formulaire piégé.
    """
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site.strip().lower() == "same-origin"
    origine = request.headers.get("origin")
    if not origine or origine.strip().lower() == "null":
        return False
    attendue = _origine(url_publique)
    return bool(attendue) and _origine(origine) == attendue


# --- Session (identité, instant d'authentification, identifiant) ---


def open_user_session(request: Request, email: str) -> None:
    """Ouvre la session après authentification prouvée (retour du SSO).

    La session est entièrement régénérée (anti-fixation) : tout contenu
    antérieur, y compris le jeton CSRF, est remplacé. ``auth_at`` (horloge
    murale, secondes) sert à la durée absolue.
    """
    request.session.clear()
    request.session[SESSION_EMAIL] = email
    request.session[SESSION_AUTH_AT] = int(time.time())
    # Identifiant aléatoire de CETTE session : révoqué à la déconnexion (une
    # copie du cookie ne reste pas valide jusqu'à la durée absolue)
    request.session[SESSION_SID] = secrets.token_urlsafe(16)


def close_user_session(request: Request) -> None:
    request.session.clear()


def session_email(request: Request) -> str | None:
    return request.session.get(SESSION_EMAIL)


def session_sid(request: Request) -> str | None:
    valeur = request.session.get(SESSION_SID)
    return valeur if isinstance(valeur, str) and valeur else None


def session_auth_at(request: Request) -> float | None:
    valeur = request.session.get(SESSION_AUTH_AT)
    if isinstance(valeur, bool) or not isinstance(valeur, int | float):
        return None
    return float(valeur)


def session_expiree(
    request: Request, duree_absolue_secondes: int, maintenant: float | None = None
) -> bool:
    """True si la session a dépassé sa durée ABSOLUE depuis l'authentification.

    Une session sans ``auth_at`` valide (ouverte avant ce contrôle, ou
    altérée) est considérée comme expirée : reconnexion exigée.
    """
    auth_at = request.session.get(SESSION_AUTH_AT)
    if isinstance(auth_at, bool) or not isinstance(auth_at, int | float):
        return True
    instant = time.time() if maintenant is None else maintenant
    age = instant - auth_at
    return age >= duree_absolue_secondes or age < -_DERIVE_HORLOGE_SECONDES
