"""Fournisseur d'identité OpenID Connect SIMULÉ (tests et essais locaux).

Reproduit le comportement d'un IdP réel (celui de France Data Réseau) sur ce
dont l'application dépend, sans réseau ni conteneur :

- découverte (``/.well-known/openid-configuration``), JWKS (clé de signature
  RS256 désignée par ``kid``, plus une clé de chiffrement que l'application
  doit ignorer), point d'autorisation et point ``token`` ;
- autorisation : client et redirect URI contrôlés (refus SANS redirection,
  comme un IdP réel), ``response_type=code``, PKCE S256 exigé ; réponse
  ``code`` + ``state`` + ``iss`` vers la redirect URI ;
- échange du code : code à usage unique et de courte durée, lié au client, à
  la redirect URI et au défi PKCE ; ``invalid_grant`` sinon ;
- id_token signé RS256 : ``iss``, ``sub``, ``aud``, ``azp``, ``exp``,
  ``iat``, ``auth_time``, ``nonce``, ``email``, ``email_verified`` ;
- rotation des clés (nouveau ``kid``, l'ancienne clé publiée ou retirée).

Falsifications (prochain id_token seulement), pour les parcours d'attaque :
``exp_passe``, ``aud``, ``iss``, ``alg_none``, ``hs256_cle_publique``,
``nonce_faux``, ``sans_nonce``, ``rejeu_id_token`` (id_token d'un parcours
précédent), ``cle_inconnue`` (clé absente du JWKS), ``signature_autre_cle``
(autre clé sous le ``kid`` publié), ``reponse_liste`` (corps JSON qui n'est
pas un objet), ``sans_id_token``. Réponses hors contrat : ``corps_bruts``
(octets servis tels quels par un point d'accès, par exemple un JSON valide
mais imbriqué au-delà de ce qu'un décodeur accepte).

Deux usages :
- en mémoire (tests pytest) : ``transport()`` sert la découverte, le JWKS et
  l'échange du code à ``OidcService`` (``httpx.MockTransport``) ;
  ``connexion_navigateur()`` joue la partie « navigateur » de l'autorisation ;
- en HTTP (essais avec un vrai navigateur) : un serveur hors dépôt expose
  les mêmes méthodes.

Comptes et emails : synthétiques uniquement.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

# Durée de vie d'un code d'autorisation (valeur par défaut d'un IdP courant)
DUREE_CODE_S = 60
# Durée de vie de l'id_token
DUREE_ID_TOKEN_S = 300

FALSIFICATIONS = frozenset({
    "exp_passe", "aud", "iss", "alg_none", "hs256_cle_publique", "nonce_faux",
    "sans_nonce", "rejeu_id_token", "cle_inconnue", "signature_autre_cle",
    "reponse_liste", "sans_id_token",
})


class RefusAutorisation(Exception):
    """Demande d'autorisation refusée SANS redirection (client ou redirect URI
    inconnus) : l'IdP affiche une page d'erreur, l'application n'est pas
    rappelée."""


def _b64(donnees: bytes) -> str:
    return base64.urlsafe_b64encode(donnees).rstrip(b"=").decode("ascii")


def defi_pkce(verifier: str) -> str:
    return _b64(hashlib.sha256(verifier.encode("utf-8")).digest())


def _egaux(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class CleRsa:
    """Paire de clés RSA : privée (signature), publique (JWK et PEM)."""

    def __init__(self, kid: str, usage: str = "sig"):
        self.kid = kid
        self.usage = usage
        self._privee = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.pem_prive = self._privee.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        self.pem_public = self._privee.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def jwk(self) -> dict[str, Any]:
        jwk = RSAAlgorithm.to_jwk(self._privee.public_key(), as_dict=True)
        jwk.update({
            "kid": self.kid,
            "use": self.usage,
            "alg": "RS256" if self.usage == "sig" else "RSA-OAEP",
        })
        return jwk

    def signer(self, claims: Mapping[str, Any], kid: str | None = None) -> str:
        return jwt.encode(
            dict(claims), self.pem_prive, algorithm="RS256",
            headers={"kid": kid or self.kid, "typ": "JWT"},
        )


@dataclass
class Compte:
    email: str
    email_verified: bool = True
    sub: str = field(default_factory=lambda: secrets.token_hex(8))


@dataclass
class _Code:
    client_id: str
    redirect_uri: str
    defi: str
    nonce: str | None
    compte: Compte
    expire: float
    utilise: bool = False


class IdpSimule:
    def __init__(
        self,
        issuer: str,
        client_id: str,
        redirect_uris: list[str],
        client_secret: str = "",
        horloge: Callable[[], float] = time.time,
    ):
        self.issuer = issuer.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uris = list(redirect_uris)
        self.horloge = horloge
        self.comptes: dict[str, Compte] = {}
        self.cles: list[CleRsa] = [CleRsa(kid=f"sig-{secrets.token_hex(4)}")]
        self.cle_chiffrement = CleRsa(kid=f"enc-{secrets.token_hex(4)}", usage="enc")
        self.cle_pirate = CleRsa(kid=f"pirate-{secrets.token_hex(4)}")
        self._codes: dict[str, _Code] = {}
        self._dernier_id_token: str | None = None
        # Falsification du PROCHAIN id_token (une seule fois)
        self.falsification: str | None = None
        # Lenteur (secondes) par point d'accès : decouverte, jwks, token
        self.lenteur: dict[str, float] = {}
        # Points d'accès injoignables (connexion refusée), pour le transport
        self.injoignables: set[str] = set()
        # Corps servis tels quels (statut 200) par point d'accès, pour le
        # transport : réponses hors contrat
        self.corps_bruts: dict[str, bytes] = {}
        # Journal des appels reçus (point d'accès, issue)
        self.appels: list[tuple[str, str]] = []

    # --- Comptes et clés ---

    def ajouter_compte(self, email: str, email_verified: bool = True) -> Compte:
        compte = Compte(email=email, email_verified=email_verified)
        self.comptes[email.lower()] = compte
        return compte

    @property
    def cle_active(self) -> CleRsa:
        return self.cles[-1]

    def tourner_cles(self, retirer_ancienne: bool = False) -> str:
        """Nouvelle clé de signature (nouveau ``kid``) ; l'ancienne reste
        publiée (clé passive) sauf ``retirer_ancienne``. Rend le nouveau kid."""
        nouvelle = CleRsa(kid=f"sig-{secrets.token_hex(4)}")
        self.cles = [nouvelle] if retirer_ancienne else [*self.cles, nouvelle]
        return nouvelle.kid

    def falsifier(self, nature: str | None) -> None:
        if nature is not None and nature not in FALSIFICATIONS:
            raise ValueError(f"falsification inconnue : {nature}")
        self.falsification = nature

    # --- Documents publics ---

    def url(self, point: str) -> str:
        return f"{self.issuer}/{point}"

    def decouverte(self) -> dict[str, Any]:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": self.url("authorize"),
            "token_endpoint": self.url("token"),
            "jwks_uri": self.url("jwks"),
            "response_types_supported": ["code"],
            "subject_types_supported": ["public"],
            # Un IdP réel annonce aussi HS256 : l'application doit l'ignorer
            "id_token_signing_alg_values_supported": ["RS256", "HS256"],
            "code_challenge_methods_supported": ["plain", "S256"],
            "grant_types_supported": ["authorization_code"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_post", "client_secret_basic", "none",
            ],
            "scopes_supported": ["openid", "email", "profile"],
            "authorization_response_iss_parameter_supported": True,
        }

    def jwks(self) -> dict[str, Any]:
        return {"keys": [cle.jwk() for cle in self.cles] + [self.cle_chiffrement.jwk()]}

    # --- Autorisation (partie navigateur) ---

    def verifier_demande(self, params: Mapping[str, str]) -> None:
        """Client et redirect URI : refus sans redirection s'ils sont inconnus."""
        if params.get("client_id") != self.client_id:
            raise RefusAutorisation("Client inconnu")
        if params.get("redirect_uri") not in self.redirect_uris:
            raise RefusAutorisation("Paramètre invalide : redirect_uri")

    def _redirection(self, params: Mapping[str, str], **reponse: str) -> str:
        valeurs = dict(reponse)
        if params.get("state") is not None:
            valeurs["state"] = params["state"]
        valeurs["iss"] = self.issuer
        return f"{params['redirect_uri']}?{urlencode(valeurs)}"

    def autoriser(self, params: Mapping[str, str], email: str) -> str:
        """L'utilisateur s'est authentifié à l'IdP sous ``email`` : URL de
        retour vers l'application (code, ou erreur OAuth)."""
        self.verifier_demande(params)
        self.appels.append(("authorize", "recu"))
        if params.get("response_type") != "code":
            return self._redirection(params, error="unsupported_response_type")
        if "openid" not in params.get("scope", "").split():
            return self._redirection(params, error="invalid_scope")
        if params.get("code_challenge_method") != "S256" or not params.get("code_challenge"):
            return self._redirection(
                params, error="invalid_request",
                error_description="Missing parameter: code_challenge_method",
            )
        compte = self.comptes.get(email.strip().lower())
        if compte is None:
            return self._redirection(params, error="access_denied")
        code = secrets.token_urlsafe(24)
        self._codes[code] = _Code(
            client_id=params["client_id"], redirect_uri=params["redirect_uri"],
            defi=params["code_challenge"], nonce=params.get("nonce"),
            compte=compte, expire=self.horloge() + DUREE_CODE_S,
        )
        return self._redirection(params, code=code, session_state=secrets.token_hex(8))

    def connexion_navigateur(self, url_autorisation: str, email: str) -> str:
        """Ce que fait le navigateur à l'IdP : URL d'autorisation reçue de
        l'application, saisie de l'identité, URL de retour vers l'application."""
        if not url_autorisation.startswith(self.url("authorize") + "?"):
            raise RefusAutorisation("Point d'autorisation inattendu")
        params = dict(parse_qsl(urlsplit(url_autorisation).query))
        return self.autoriser(params, email)

    # --- Échange du code ---

    def jeton(self, formulaire: Mapping[str, str]) -> tuple[int, Any]:
        """Point ``token`` : (statut HTTP, corps JSON)."""
        def refus(description: str, statut: int = 400, erreur: str = "invalid_grant"):
            self.appels.append(("token", erreur))
            return statut, {"error": erreur, "error_description": description}

        if formulaire.get("grant_type") != "authorization_code":
            return refus("Unsupported grant_type", erreur="unsupported_grant_type")
        if formulaire.get("client_id") != self.client_id:
            return refus("Invalid client", 401, "invalid_client")
        if self.client_secret and not _egaux(
            formulaire.get("client_secret", ""), self.client_secret
        ):
            return refus("Invalid client credentials", 401, "invalid_client")
        code = self._codes.get(formulaire.get("code", ""))
        if code is None or code.utilise or code.expire <= self.horloge():
            if code is not None:
                code.utilise = True  # rejeu : le code reste inutilisable
            return refus("Code not valid")
        # Usage unique, même si la suite échoue
        code.utilise = True
        if formulaire.get("redirect_uri") != code.redirect_uri:
            return refus("Incorrect redirect_uri")
        verifier = formulaire.get("code_verifier", "")
        if not verifier:
            return refus("PKCE code verifier not specified")
        if not _egaux(defi_pkce(verifier), code.defi):
            return refus("PKCE verification failed: Code mismatch")
        falsification, self.falsification = self.falsification, None
        if falsification == "reponse_liste":
            self.appels.append(("token", "reponse_liste"))
            return 200, ["id_token"]
        id_token = self._id_token(code, falsification)
        self.appels.append(("token", "ok"))
        corps: dict[str, Any] = {
            "access_token": secrets.token_urlsafe(32),
            "expires_in": DUREE_ID_TOKEN_S,
            "token_type": "Bearer",
            "scope": "openid email profile",
        }
        if falsification != "sans_id_token":
            corps["id_token"] = id_token
        return 200, corps

    def _id_token(self, code: _Code, falsification: str | None) -> str:
        maintenant = int(self.horloge())
        claims: dict[str, Any] = {
            "iss": self.issuer, "sub": code.compte.sub, "aud": self.client_id,
            "azp": self.client_id, "typ": "ID",
            "exp": maintenant + DUREE_ID_TOKEN_S, "iat": maintenant,
            "auth_time": maintenant, "jti": secrets.token_hex(8),
            "email": code.compte.email, "email_verified": code.compte.email_verified,
            "preferred_username": code.compte.email,
        }
        if code.nonce is not None:
            claims["nonce"] = code.nonce
        if falsification == "rejeu_id_token" and self._dernier_id_token:
            return self._dernier_id_token
        if falsification == "exp_passe":
            claims.update(exp=maintenant - 3600, iat=maintenant - 3900,
                          auth_time=maintenant - 3900)
        elif falsification == "aud":
            claims.update(aud="autre-client", azp="autre-client")
        elif falsification == "iss":
            claims["iss"] = "https://idp-pirate.exemple.test/realms/fdr"
        elif falsification == "nonce_faux":
            claims["nonce"] = secrets.token_urlsafe(24)
        elif falsification == "sans_nonce":
            claims.pop("nonce", None)
        if falsification == "alg_none":
            jeton = self._jeton_brut({"alg": "none", "typ": "JWT", "kid": self.cle_active.kid},
                                     claims, secret=None)
        elif falsification == "hs256_cle_publique":
            jeton = self._jeton_brut({"alg": "HS256", "typ": "JWT", "kid": self.cle_active.kid},
                                     claims, secret=self.cle_active.pem_public)
        elif falsification == "cle_inconnue":
            jeton = self.cle_pirate.signer(claims)
        elif falsification == "signature_autre_cle":
            jeton = self.cle_pirate.signer(claims, kid=self.cle_active.kid)
        else:
            jeton = self.cle_active.signer(claims)
        self._dernier_id_token = jeton
        return jeton

    @staticmethod
    def _jeton_brut(entete: dict[str, Any], claims: dict[str, Any],
                    secret: bytes | None) -> str:
        entree = (f"{_b64(json.dumps(entete).encode())}."
                  f"{_b64(json.dumps(claims).encode())}")
        signature = (b"" if secret is None
                     else hmac.new(secret, entree.encode(), hashlib.sha256).digest())
        return f"{entree}.{_b64(signature)}"

    # --- Canal arrière en mémoire (tests) ---

    def point(self, chemin: str) -> str | None:
        """Nom du point d'accès servi pour ce chemin d'URL, ou None."""
        base = urlsplit(self.issuer).path.rstrip("/")
        return {
            f"{base}/.well-known/openid-configuration": "decouverte",
            f"{base}/jwks": "jwks",
            f"{base}/token": "token",
        }.get(chemin)

    def reponse(self, methode: str, chemin: str, corps: bytes) -> tuple[int, Any]:
        """(statut, JSON) pour une requête du canal arrière."""
        point = self.point(chemin)
        if point == "decouverte" and methode == "GET":
            self.appels.append(("decouverte", "ok"))
            return 200, self.decouverte()
        if point == "jwks" and methode == "GET":
            self.appels.append(("jwks", "ok"))
            return 200, self.jwks()
        if point == "token" and methode == "POST":
            return self.jeton(dict(parse_qsl(corps.decode("utf-8"))))
        return 404, {"error": "not_found"}

    def transport(self) -> httpx.MockTransport:
        async def gerer(requete: httpx.Request) -> httpx.Response:
            point = self.point(requete.url.path) or ""
            if point in self.injoignables:
                self.appels.append((point, "injoignable"))
                raise httpx.ConnectError("connexion refusée (simulée)", request=requete)
            if self.lenteur.get(point):
                await asyncio.sleep(self.lenteur[point])
            if point in self.corps_bruts:
                self.appels.append((point, "hors_contrat"))
                return httpx.Response(200, content=self.corps_bruts[point],
                                      headers={"Content-Type": "application/json"})
            statut, corps = self.reponse(requete.method, requete.url.path, requete.content)
            return httpx.Response(statut, json=corps)

        return httpx.MockTransport(gerer)
