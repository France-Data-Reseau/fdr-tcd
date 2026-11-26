"""SSO OIDC — client web server-side vers l'IdP de France Data Réseau.

Le flux suit l'authorization code :
- /auth/sso redirige vers l'IdP avec state + nonce ;
- /auth/callback échange le code contre un id_token ;
- l'id_token est validé ici (PyJWT, voir ``_valider_id_token``) ;
- on n'accepte que les emails vérifiés.

Sécurité :
- redirect URI bâtie EXCLUSIVEMENT sur APP_PUBLIC_URL (jamais le header Host) ;
- state/nonce/PKCE stockés en session signée, à usage unique (retirés de la
  session dès le retour de l'IdP, même en cas d'échec) ;
- nonce OBLIGATOIRE dans l'id_token (un jeton sans nonce est refusé) ;
- comparaisons à temps constant sur des octets (pas d'erreur 500 sur un
  state non ASCII) ;
- validation de l'id_token :
  * signature vérifiée avec la clé publique de l'IdP désignée par le ``kid``
    de l'en-tête, prise dans le JWKS (``jwks_uri`` de la découverte) ;
  * algorithmes ASYMÉTRIQUES seulement (RS*, PS*, ES*), et parmi ceux que
    l'IdP annonce : ``none`` et HS* (secret partagé) sont toujours refusés,
    l'algorithme de l'en-tête doit être celui de la clé ;
  * ``iss`` = OIDC_ISSUER, ``aud`` contient OIDC_CLIENT_ID, ``exp``, ``iat``
    et ``nbf`` contrôlés avec une tolérance d'horloge de 60 s ; ``iss``,
    ``sub``, ``aud``, ``exp`` et ``iat`` obligatoires ;
  * ``azp`` (partie autorisée), s'il est présent, égal à OIDC_CLIENT_ID, et
    exigé quand ``aud`` cite plusieurs clients (OpenID Connect Core,
    §3.1.3.7, points 4 et 5) ;
- découverte et clés en cache 300 s ; rotation des clés : un ``kid`` inconnu
  provoque UN rechargement du JWKS (au plus une tentative toutes les 10 s,
  échouée ou non), puis refus ;
- téléchargements partagés : les appels simultanés (callbacks à cache froid,
  jetons à ``kid`` inconnu, /auth/sso à l'expiration de la découverte)
  attendent le téléchargement en cours, résultat ou erreur, au lieu d'en
  lancer un chacun ;
- appels à l'IdP asynchrones (httpx) : un IdP lent ne gèle pas la boucle ;
  chaque appel (découverte, JWKS, échange du code) est borné (10 s par
  opération, 15 s au total, corps de la réponse compris) ;
- IdP injoignable journalisé à part, distinct d'un jeton invalide ;
- réponse de l'IdP hors contrat (JSON imbriqué au-delà de ce que le décodeur
  accepte, point d'accès mal formé dans la découverte) : ``ValueError``,
  donc refus sobre comme un corps non JSON, jamais une erreur 500 ;
- messages d'erreur sobres : ni URL, ni jeton, ni trace (nom de l'erreur
  seulement dans les journaux).
"""

import asyncio
import base64
import hashlib
import logging
import secrets
import time
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from typing import Any, TypedDict, TypeVar
from urllib.parse import urlencode

import httpx
import jwt
from fastapi import Request

from app.core.config import Settings
from app.core.security import jetons_egaux

logger = logging.getLogger(__name__)

_SESSION_STATE_KEY = "oidc_state"
_SESSION_NONCE_KEY = "oidc_nonce"
_SESSION_PKCE_VERIFIER_KEY = "oidc_pkce_verifier"

# Algorithmes de signature acceptés pour l'id_token : asymétriques seulement.
# « none » et HS256/384/512 (secret partagé) n'y figureront jamais.
_ALGORITHMES_ASYMETRIQUES = frozenset({
    "RS256", "RS384", "RS512",
    "PS256", "PS384", "PS512",
    "ES256", "ES384", "ES512",
})
# Découverte sans id_token_signing_alg_values_supported : RS256, l'algorithme
# que tout IdP OpenID Connect doit prendre en charge
_ALGORITHMES_PAR_DEFAUT = frozenset({"RS256"})
# Claims sans lesquels l'id_token est refusé
_CLAIMS_OBLIGATOIRES = ("iss", "sub", "aud", "exp", "iat")
# Tolérance sur exp / iat / nbf (décalage d'horloge avec l'IdP)
_TOLERANCE_HORLOGE_S = 60
# Durée de vie du cache de la découverte et des clés de signature
_DUREE_CACHE_S = 300.0
# Intervalle minimal entre deux tentatives de rechargement du JWKS (kid inconnu)
_INTERVALLE_RECHARGEMENT_S = 10.0
# Délai de chaque opération HTTP vers l'IdP (connexion, envoi, lecture)
_DELAI_HTTP_S = 10.0
# Échéance totale d'un appel à l'IdP (découverte, JWKS, échange du code),
# corps de la réponse compris
_ECHEANCE_IDP_S = 15.0

_T = TypeVar("_T")


class _Metadonnees(TypedDict):
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    algorithmes: frozenset[str]


class IdpInjoignable(Exception):
    """Découverte ou clés de signature indisponibles (motif court, sans URL)."""


class JetonInvalide(Exception):
    """id_token refusé (motif court, sans contenu du jeton)."""


def _pkce_s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _algorithmes_annonces(data: dict[str, Any]) -> frozenset[str]:
    """Algorithmes annoncés par l'IdP, restreints aux asymétriques."""
    annonces = data.get("id_token_signing_alg_values_supported")
    if not isinstance(annonces, list):
        return _ALGORITHMES_PAR_DEFAUT
    return frozenset(a for a in annonces if isinstance(a, str)) & _ALGORITHMES_ASYMETRIQUES


def _choisir_cle(cles: list[dict[str, Any]], kid: str | None, alg: str) -> dict[str, Any] | None:
    """Clé de signature du JWKS pour ce jeton, ou None (inconnue ou ambiguë).

    Écartées : clés de chiffrement (``use`` autre que ``sig``) et clés dont
    l'``alg`` déclaré diffère de celui du jeton. Sans ``kid`` dans l'en-tête,
    la clé n'est retenue que si elle est la seule candidate."""
    candidates = [
        cle for cle in cles
        if cle.get("use", "sig") == "sig" and cle.get("alg", alg) == alg
    ]
    if kid is not None:
        candidates = [cle for cle in candidates if cle.get("kid") == kid]
    return candidates[0] if len(candidates) == 1 else None


def _en_cours(tache: asyncio.Task[Any]) -> bool:
    """Téléchargement partagé encore en cours dans CETTE boucle d'événements
    (une tâche restée en suspens dans une boucle abandonnée n'est jamais
    attendue : elle ne s'exécutera plus)."""
    return not tache.done() and tache.get_loop() is asyncio.get_running_loop()


def _consommer_erreur(tache: asyncio.Task[Any]) -> None:
    # Erreur lue même si tous les appels qui attendaient ont été annulés
    # (pas d'avertissement « exception never retrieved »)
    if not tache.cancelled():
        tache.exception()


def _lancer(travail: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
    """Téléchargement partagé : tâche attendue par tous les appels simultanés."""
    tache = asyncio.get_running_loop().create_task(travail)
    tache.add_done_callback(_consommer_erreur)
    return tache


def _corps_json(response: httpx.Response) -> Any:
    """Corps JSON d'une réponse de l'IdP ; ``ValueError`` s'il n'est pas du
    JSON exploitable, y compris un JSON valide imbriqué au-delà de la limite
    de récursion du décodeur (``RecursionError``, qui n'est pas une
    ``ValueError``)."""
    try:
        return response.json()
    except RecursionError:
        raise ValueError("JSON trop imbriqué") from None


def _point_d_acces(data: dict[str, Any], nom: str) -> str:
    """URL d'un point d'accès annoncé par la découverte (chaîne vide s'il est
    absent). ``ValueError`` si elle est mal formée (schéma autre que http(s),
    hôte absent, syntaxe invalide) : sinon, httpx la rejetterait plus tard
    par une erreur qui n'est pas une ``httpx.HTTPError`` (erreur 500)."""
    valeur = str(data.get(nom) or "")
    if not valeur:
        return ""
    try:
        url = httpx.URL(valeur)
    except httpx.InvalidURL:
        raise ValueError("point d'accès OIDC mal formé") from None
    if url.scheme not in ("http", "https") or not url.host:
        raise ValueError("point d'accès OIDC mal formé")
    return valeur


@asynccontextmanager
async def _echeance_idp() -> AsyncIterator[None]:
    """Échéance totale d'un appel à l'IdP, corps de la réponse compris : une
    réponse livrée au goutte-à-goutte (chaque lecture sous le délai par
    opération) ne retient pas l'appel au-delà. Dépassée : lève
    ``httpx.TimeoutException``, comme un délai httpx."""
    try:
        async with asyncio.timeout(_ECHEANCE_IDP_S):
            yield
    except TimeoutError:
        raise httpx.TimeoutException("échéance totale dépassée") from None


class OidcService:
    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._settings = settings
        # Transport httpx injectable (tests : httpx.MockTransport, zéro réseau)
        self._transport = transport
        self.enabled = bool(
            settings.OIDC_ISSUER
            and settings.OIDC_CLIENT_ID
        )
        self._issuer = settings.OIDC_ISSUER.rstrip("/")
        self._metadata_url = f"{self._issuer}/.well-known/openid-configuration"
        # Caches (boucle d'événements unique, mono-worker : remplacés d'un
        # bloc, jamais modifiés en place)
        self._metadata: _Metadonnees | None = None
        self._metadata_expire = 0.0
        self._cles: list[dict[str, Any]] | None = None
        self._cles_expirent = 0.0
        # Début de la dernière tentative de téléchargement du JWKS (réussie ou
        # non) : base de l'intervalle entre deux rechargements
        self._cles_chargees_a = float("-inf")
        # Téléchargements en cours, partagés par les appels simultanés : posés
        # et lus sans await intermédiaire (pas de verrou nécessaire)
        self._decouverte_en_cours: asyncio.Task[_Metadonnees] | None = None
        self._cles_en_cours: asyncio.Task[list[dict[str, Any]]] | None = None

    @property
    def redirect_uri(self) -> str:
        # Jamais le Host de la requête (anti-empoisonnement d'en-tête)
        return f"{self._settings.APP_PUBLIC_URL.rstrip('/')}/auth/callback"

    def _client(self) -> httpx.AsyncClient:
        """Client vers l'IdP : délai par opération, pas de redirection suivie."""
        return httpx.AsyncClient(timeout=_DELAI_HTTP_S, transport=self._transport)

    async def _get_json(self, url: str) -> Any:
        """GET JSON vers l'IdP, borné (voir ``_echeance_idp``). Lève
        ``httpx.HTTPError`` (dont l'échéance dépassée) ou ``ValueError``
        (corps non JSON ou hors contrat)."""
        async with _echeance_idp(), self._client() as client:
            response = await client.get(url, headers={"Accept": "application/json"})
        response.raise_for_status()
        return _corps_json(response)

    async def _get_metadata(self) -> _Metadonnees:
        """Découverte OIDC (.well-known/openid-configuration), en cache ; un
        téléchargement déjà en cours est attendu, jamais doublé."""
        if self._metadata is not None and time.monotonic() < self._metadata_expire:
            return self._metadata
        tache = self._decouverte_en_cours
        if tache is None or not _en_cours(tache):
            tache = self._decouverte_en_cours = _lancer(self._telecharger_metadata())
        # shield : un appel annulé (client parti) n'annule pas le
        # téléchargement attendu par les autres
        return await asyncio.shield(tache)

    async def _telecharger_metadata(self) -> _Metadonnees:
        data = await self._get_json(self._metadata_url)
        if not isinstance(data, dict):
            raise ValueError("metadata OIDC incomplètes")
        authorization_endpoint = _point_d_acces(data, "authorization_endpoint")
        token_endpoint = _point_d_acces(data, "token_endpoint")
        if not authorization_endpoint or not token_endpoint:
            raise ValueError("metadata OIDC incomplètes")
        self._metadata = {
            "authorization_endpoint": authorization_endpoint,
            "token_endpoint": token_endpoint,
            "jwks_uri": _point_d_acces(data, "jwks_uri"),
            "algorithmes": _algorithmes_annonces(data),
        }
        self._metadata_expire = time.monotonic() + _DUREE_CACHE_S
        return self._metadata

    async def _get_cles(self, recharger: bool = False) -> list[dict[str, Any]]:
        """Clés publiques de l'IdP (JWKS), en cache.

        ``recharger`` (rotation des clés) demande un nouveau téléchargement,
        accordé au plus une fois toutes les 10 s, tentative échouée comprise ;
        sinon les clés en cache sont rendues telles quelles. Un téléchargement
        déjà en cours est attendu (résultat ou erreur), jamais doublé."""
        maintenant = time.monotonic()
        if not recharger and self._cles is not None and maintenant < self._cles_expirent:
            return self._cles
        tache = self._cles_en_cours
        if tache is None or not _en_cours(tache):
            if (
                recharger
                and self._cles is not None
                and maintenant - self._cles_chargees_a < _INTERVALLE_RECHARGEMENT_S
            ):
                return self._cles
            # Compté dès la tentative : un JWKS en erreur n'est pas relancé
            # à chaque jeton
            self._cles_chargees_a = maintenant
            tache = self._cles_en_cours = _lancer(self._telecharger_cles())
        return await asyncio.shield(tache)

    async def _telecharger_cles(self) -> list[dict[str, Any]]:
        metadata = await self._get_metadata()
        if not metadata["jwks_uri"]:
            raise ValueError("metadata OIDC incomplètes")
        data = await self._get_json(metadata["jwks_uri"])
        cles = data.get("keys") if isinstance(data, dict) else None
        if not isinstance(cles, list):
            raise ValueError("JWKS invalide")
        self._cles = [cle for cle in cles if isinstance(cle, dict)]
        self._cles_expirent = time.monotonic() + _DUREE_CACHE_S
        return self._cles

    async def _valider_id_token(self, id_token: str) -> dict[str, Any]:
        """Vérifie l'id_token et rend ses claims.

        Lève ``IdpInjoignable`` (découverte ou JWKS indisponibles) ou
        ``JetonInvalide`` (signature, algorithme, émetteur, audience, partie
        autorisée, dates, claims obligatoires)."""
        try:
            entete = jwt.get_unverified_header(id_token)
        except jwt.PyJWTError as exc:
            raise JetonInvalide(type(exc).__name__) from None
        alg = entete.get("alg")
        kid = entete.get("kid")  # chaîne ou absent (contrôlé par PyJWT)
        try:
            metadata = await self._get_metadata()
            if not isinstance(alg, str) or alg not in metadata["algorithmes"]:
                raise JetonInvalide("algorithme refusé")
            cle = _choisir_cle(await self._get_cles(), kid, alg)
            if cle is None:
                # kid inconnu : rotation probable des clés, UN rechargement
                # (ou celui déjà en cours ; rien si le dernier date de moins
                # de 10 s)
                cle = _choisir_cle(await self._get_cles(recharger=True), kid, alg)
        except (httpx.HTTPError, ValueError) as exc:
            raise IdpInjoignable(type(exc).__name__) from None
        if cle is None:
            raise JetonInvalide("clé de signature inconnue")
        try:
            claims = jwt.decode(
                id_token,
                key=jwt.PyJWK(cle, algorithm=alg),
                algorithms=[alg],
                audience=self._settings.OIDC_CLIENT_ID,
                issuer=self._issuer,
                leeway=_TOLERANCE_HORLOGE_S,
                options={"require": list(_CLAIMS_OBLIGATOIRES)},
            )
        except jwt.PyJWTError as exc:
            raise JetonInvalide(type(exc).__name__) from None
        # Partie autorisée (OpenID Connect Core §3.1.3.7, points 4 et 5) :
        # un jeton délivré à un autre client est refusé même si ``aud`` nous
        # cite aussi
        if "azp" in claims:
            if claims["azp"] != self._settings.OIDC_CLIENT_ID:
                raise JetonInvalide("azp d'un autre client")
        elif isinstance(claims["aud"], list) and len(claims["aud"]) > 1:
            raise JetonInvalide("azp absent (plusieurs audiences)")
        return claims

    async def authorize_redirect_url(self, request: Request) -> str:
        """Démarre le flux : construit l'URL de redirection vers l'IdP."""
        metadata = await self._get_metadata()
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = _pkce_s256_challenge(code_verifier)
        request.session[_SESSION_STATE_KEY] = state
        request.session[_SESSION_NONCE_KEY] = nonce
        request.session[_SESSION_PKCE_VERIFIER_KEY] = code_verifier
        query = urlencode(
            {
                "client_id": self._settings.OIDC_CLIENT_ID,
                "response_type": "code",
                "scope": "openid email profile",
                "redirect_uri": self.redirect_uri,
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{metadata['authorization_endpoint']}?{query}"

    async def _exchange_code(self, code: str, code_verifier: str) -> str | None:
        metadata = await self._get_metadata()
        payload = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "client_id": self._settings.OIDC_CLIENT_ID,
            "code_verifier": code_verifier,
        }
        if self._settings.OIDC_CLIENT_SECRET:
            payload["client_secret"] = self._settings.OIDC_CLIENT_SECRET
        async with _echeance_idp(), self._client() as client:
            response = await client.post(
                metadata["token_endpoint"],
                data=payload,
                headers={"Accept": "application/json"},
            )
        if response.status_code >= 400:
            logger.warning("SSO : endpoint token en erreur (%s)", response.status_code)
            return None
        corps = _corps_json(response)
        # Corps JSON qui n'est pas un objet (liste, texte…) : réponse inattendue,
        # refus sobre (``ValueError``) plutôt qu'une erreur 500 au callback
        if not isinstance(corps, dict):
            raise ValueError("réponse token inattendue")
        id_token = corps.get("id_token")
        return id_token if isinstance(id_token, str) and id_token else None

    async def fetch_verified_email(self, request: Request) -> str | None:
        """Termine le flux callback et retourne un email vérifié ou None."""
        # Usage unique : state, nonce et verifier quittent la session dès le
        # retour de l'IdP, quelle que soit l'issue (pas de rejeu possible)
        expected_state = request.session.pop(_SESSION_STATE_KEY, "")
        expected_nonce = request.session.pop(_SESSION_NONCE_KEY, "")
        code_verifier = request.session.pop(_SESSION_PKCE_VERIFIER_KEY, "")
        state = request.query_params.get("state")
        if not jetons_egaux(state, expected_state):
            logger.warning("SSO : state invalide")
            return None
        code = str(request.query_params.get("code") or "")
        if not code:
            logger.warning("SSO : callback sans code")
            return None
        if not isinstance(code_verifier, str) or not code_verifier:
            logger.warning("SSO : code_verifier PKCE absent")
            return None
        try:
            id_token = await self._exchange_code(code, code_verifier)
        except httpx.HTTPError as exc:
            logger.warning("SSO : IdP injoignable à l'échange du code (%s)",
                           type(exc).__name__)
            return None
        except ValueError as exc:
            logger.warning("SSO : réponse inattendue de l'IdP à l'échange du code (%s)",
                           type(exc).__name__)
            return None
        if not id_token:
            logger.warning("SSO : id_token absent")
            return None
        if not self.enabled:
            logger.warning("SSO : service non initialisé")
            return None
        try:
            claims = await self._valider_id_token(id_token)
        except IdpInjoignable as exc:
            logger.warning("SSO : IdP injoignable — clés de signature indisponibles (%s)", exc)
            return None
        except JetonInvalide as exc:
            logger.warning("SSO : id_token invalide (%s)", exc)
            return None
        except Exception as exc:
            logger.warning("SSO : id_token invalide (%s)", type(exc).__name__)
            return None
        # Nonce OBLIGATOIRE : lie l'id_token à CE parcours de connexion
        if not jetons_egaux(claims.get("nonce"), expected_nonce):
            logger.warning("SSO : nonce absent ou invalide")
            return None
        email = str(claims.get("email") or "").strip().lower()
        if not email:
            logger.warning("SSO : aucun email dans le jeton de l'IdP")
            return None
        # Sécurité (opt-in) : quand OIDC_REQUIRE_EMAIL_VERIFIED est actif, refuser
        # tout jeton dont le claim email_verified n'est pas True (absent OU False).
        # N'activer QUE si l'IdP émet ce claim dans l'id_token (voir config.py).
        if (
            self._settings.OIDC_REQUIRE_EMAIL_VERIFIED
            and claims.get("email_verified") is not True
        ):
            logger.warning("SSO : email non vérifié par l'IdP — refusé")
            return None
        return email
