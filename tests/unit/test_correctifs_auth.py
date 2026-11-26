"""Correctifs du lot « auth » : jetons en octets, sessions, clé de limitation
par IP, journal d'audit, flux OIDC complet avec un id_token réellement signé
(RS256, PS256, ES256 ; et jetons forgés : alg none, HS256 sur la clé publique),
registre des sessions révoquées.

Aucun appel réseau : l'IdP est simulé par ``httpx.MockTransport``
(découverte, JWKS et échange du code). Données synthétiques uniquement.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
from typing import Any

import httpx
import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi import HTTPException
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from app.core import audit
from app.core.config import Settings
from app.core.security import (
    SESSION_AUTH_AT,
    cle_ip,
    jetons_egaux,
    open_user_session,
    session_expiree,
    verify_csrf,
)
from app.services.oidc_service import OidcService


class _Requete:
    """Double minimal de starlette.Request (session + query_params)."""

    def __init__(self, session: dict | None = None, query: dict | None = None):
        self.session: dict[str, Any] = dict(session or {})
        self.query_params: dict[str, str] = dict(query or {})


def _req(session: dict | None = None, query: dict | None = None) -> Any:
    return _Requete(session, query)


# --- 2. Comparaison des jetons sur des octets ---


@pytest.mark.parametrize(
    "fourni, attendu, egal",
    [
        ("abc", "abc", True),
        ("abc", "abd", False),
        ("é", "abc", False),  # non ASCII : plus de TypeError (ex-500)
        ("é", "é", True),
        ("\udcff", "abc", False),  # surrogate isolé : pas d'UnicodeEncodeError
        ("", "", False),
        (None, "abc", False),
        ("abc", None, False),
        (["abc"], "abc", False),
    ],
)
def test_jetons_egaux_sur_octets(fourni, attendu, egal):
    assert jetons_egaux(fourni, attendu) is egal


@pytest.mark.parametrize("jeton", ["é", "jeton-falsifié", "‮", "", None])
def test_verify_csrf_non_ascii_refus_propre(jeton):
    requete = _req({"csrf_token": "jeton-de-session"})
    with pytest.raises(HTTPException) as exc:
        verify_csrf(requete, jeton)
    assert exc.value.status_code == 403


def test_verify_csrf_jeton_valide():
    verify_csrf(_req({"csrf_token": "jeton-de-session"}), "jeton-de-session")


# --- 4. Sessions : auth_at et durée absolue ---


def test_open_user_session_enregistre_auth_at():
    requete = _req({"csrf_token": "ancien", "autre": 1})
    avant = int(time.time())
    open_user_session(requete, "a@exemple.fr")
    assert requete.session["email"] == "a@exemple.fr"
    assert avant <= requete.session[SESSION_AUTH_AT] <= int(time.time())
    assert set(requete.session) == {"email", SESSION_AUTH_AT, "sid"}
    assert "csrf_token" not in requete.session  # régénérée (anti-fixation)


@pytest.mark.parametrize(
    "auth_at, decalage, expiree",
    [
        (None, 0, True),  # session ouverte avant le contrôle : reconnexion
        ("1700000000", 0, True),  # type inattendu
        (True, 0, True),
        (1_000_000, 0, False),
        (1_000_000, 12 * 3600 - 1, False),
        (1_000_000, 12 * 3600, True),
        (1_000_000, -30, False),  # petite dérive d'horloge tolérée
        (1_000_000, -3600, True),  # auth_at dans le futur : refus
    ],
)
def test_session_expiree(auth_at, decalage, expiree):
    session = {} if auth_at is None else {SESSION_AUTH_AT: auth_at}
    maintenant = 1_000_000 + decalage
    assert session_expiree(_req(session), 12 * 3600, maintenant=maintenant) is expiree


def test_reglages_par_defaut_et_validation():
    base = {
        "_env_file": None, "GRIST_API_KEY": "x", "GRIST_DOC_ID": "y",
        "GRIST_SERVER_URL": "https://grist.exemple.test",
    }
    settings = Settings(**base)  # pyright: ignore[reportArgumentType]
    assert settings.INSCRIPTION_OUVERTE is False
    assert settings.SESSION_ABSOLUTE_MAX_AGE_SECONDS == 12 * 3600
    with pytest.raises(ValueError):
        Settings(**base, SESSION_ABSOLUTE_MAX_AGE_SECONDS=0)  # pyright: ignore[reportArgumentType]


# --- 5. Limites de débit : clé par adresse (IPv6 regroupée par /64) ---


def test_cle_ip():
    assert cle_ip("198.51.100.7") == "198.51.100.7"
    assert cle_ip("2001:db8:0:1:2:3:4:5") == "2001:db8:0:1::/64"
    assert cle_ip("2001:DB8:0:1::9") == "2001:db8:0:1::/64"
    assert cle_ip("::ffff:198.51.100.7") == "198.51.100.7"
    assert cle_ip("testclient") == "testclient"
    assert cle_ip("") == ""


# --- 7. Journal d'audit ---


def test_empreinte_email():
    empreinte = audit.empreinte_email("  Prenom.Nom@Exemple.FR ")
    assert empreinte == audit.empreinte_email("prenom.nom@exemple.fr")
    assert len(empreinte) == 16 and "@" not in empreinte
    assert audit.empreinte_email("") == "-"
    assert audit.empreinte_email(None) == "-"


def test_empreinte_email_a_cle_non_recalculable_sans_la_cle(monkeypatch):
    """HMAC à clé : un simple sha256 de l'email (calcul hors application, à
    partir d'une liste d'emails) ne retrouve pas l'empreinte ; changer la clé
    change l'empreinte."""
    import hashlib

    from app import dependencies

    email = "victime@exemple.fr"
    empreinte = audit.empreinte_email(email)
    sha = hashlib.sha256(email.encode()).hexdigest()
    assert not sha.startswith(empreinte) and empreinte not in sha
    monkeypatch.setenv("AUDIT_CLE_EMPREINTE", "une-autre-cle-factice-de-32-caracteres-au-moins")
    dependencies.get_settings.cache_clear()
    autre = audit.empreinte_email(email)
    assert autre != empreinte and len(autre) == 16


def test_empreinte_derivee_de_secret_key_sans_cle_dediee():
    base = {"GRIST_API_KEY": "x", "GRIST_DOC_ID": "y",
            "GRIST_SERVER_URL": "https://grist.exemple.test", "AUDIT_CLE_EMPREINTE": ""}
    a = Settings(_env_file=None, SECRET_KEY="s" * 40, **base)  # pyright: ignore[reportCallIssue]
    b = Settings(_env_file=None, SECRET_KEY="t" * 40, **base)  # pyright: ignore[reportCallIssue]
    assert a.cle_empreinte_audit != b.cle_empreinte_audit
    assert b"s" * 40 not in a.cle_empreinte_audit  # jamais SECRET_KEY elle-même
    dediee = Settings(_env_file=None, SECRET_KEY="s" * 40,  # pyright: ignore[reportCallIssue]
                      **{**base, "AUDIT_CLE_EMPREINTE": "k" * 40})
    assert dediee.cle_empreinte_audit == b"k" * 40


def test_cle_empreinte_trop_courte_refusee_en_production():
    with pytest.raises(ValueError, match="AUDIT_CLE_EMPREINTE"):
        Settings(
            _env_file=None,  # pyright: ignore[reportCallIssue]
            GRIST_API_KEY="x", GRIST_DOC_ID="y",
            GRIST_SERVER_URL="https://grist.exemple.test", ENVIRONMENT="production",
            SECRET_KEY="s" * 40, AUDIT_CLE_EMPREINTE="courte",
        )


def test_journaliser_neutralise_les_retours_a_la_ligne(caplog):
    with caplog.at_level(logging.INFO, logger="audit"):
        audit.journaliser("TEST", ip="1.2.3.4\nFAUX_EVENEMENT x=1", droits="En attente")
    (record,) = [r for r in caplog.records if r.name == "audit"]
    message = record.getMessage()
    assert "\n" not in message
    assert message.startswith("TEST ip=")
    assert 'droits="En attente"' in message


def test_droits_modifies_journalises(caplog):
    from app.services.admin_service import AdminService

    class _Utilisateurs:
        def __init__(self):
            self.comptes = {
                1: {"id": 1, "email": "admin@exemple.fr", "droits": "Administrateur"},
                4: {"id": 4, "email": "attente@exemple.fr", "droits": "En attente"},
            }

        def get(self, record_id):
            return self.comptes.get(record_id)

        def update(self, record_id, fields):
            self.comptes[record_id].update(fields)

    depot = _Utilisateurs()
    service = AdminService(depot)  # pyright: ignore[reportArgumentType]
    admin: Any = depot.comptes[1]
    with caplog.at_level(logging.INFO, logger="audit"):
        assert service.update_user(admin, 4, "Editeur", 5)[0]
        assert service.update_user(admin, 4, "Editeur", 6)[0]  # droits inchangés
    messages = [r.getMessage() for r in caplog.records if r.name == "audit"]
    assert messages == ['DROITS_MODIFIES compte=4 droits="En attente -> Editeur" admin=1']
    assert "@" not in messages[0]


# --- 3. OIDC : flux complet avec un id_token réellement signé ---

ISS = "https://idp.exemple.test/realms/fdr"
CLIENT_ID = "tcd"
KID = "cle-test"
SESSION_OIDC = {
    "oidc_state": "etat-attendu",
    "oidc_nonce": "nonce-attendu",
    "oidc_pkce_verifier": "verifier-attendu",
}
QUERY_OK = {"state": "etat-attendu", "code": "code-ok"}


class _Cle:
    """Paire de clés de test : privée (PEM, pour signer), publique (PEM et JWK)."""

    def __init__(self, kid: str = KID, courbe: bool = False):
        self.kid = kid
        if courbe:
            privee: Any = ec.generate_private_key(ec.SECP256R1())
            self.jwk = ECAlgorithm.to_jwk(privee.public_key(), as_dict=True)
        else:
            privee = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            self.jwk = RSAAlgorithm.to_jwk(privee.public_key(), as_dict=True)
        # Comme un JWKS réel : identifiant, usage et algorithme de la clé
        self.jwk.update({"kid": kid, "use": "sig", "alg": "ES256" if courbe else "RS256"})
        self.pem = privee.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
        self.publique_pem = privee.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    def jwks(self, *autres: "_Cle") -> dict:
        return {"keys": [self.jwk, *(autre.jwk for autre in autres)]}

    def signer(self, claims: dict, alg: str = "RS256", kid: str | None = "") -> str:
        entetes = {} if kid is None else {"kid": kid or self.kid}
        return pyjwt.encode(claims, self.pem, algorithm=alg, headers=entetes)


@pytest.fixture(scope="module")
def cle():
    return _Cle()


@pytest.fixture(scope="module")
def autre_cle():
    return _Cle(kid="cle-b")


# Claims de date : écarts en secondes par rapport à l'instant de la validation
_DATES = ("exp", "iat", "nbf")


def _claims(**surcharges) -> dict:
    """Claims de l'id_token ; ``exp``/``iat``/``nbf`` des surcharges sont des
    écarts (en secondes) par rapport à maintenant, calculés au moment du test."""
    maintenant = int(time.time())
    for nom in _DATES:
        if isinstance(surcharges.get(nom), int):
            surcharges[nom] = maintenant + surcharges[nom]
    claims = {
        "iss": ISS, "sub": "sujet-1", "aud": CLIENT_ID,
        "exp": maintenant + 300, "iat": maintenant,
        "nonce": "nonce-attendu",
        "email": "Victime@Exemple.fr", "email_verified": True,
    }
    claims.update(surcharges)
    return {k: v for k, v in claims.items() if v is not None}


def _b64(donnees: bytes) -> str:
    return base64.urlsafe_b64encode(donnees).rstrip(b"=").decode()


def _jeton_brut(entete: dict, claims: dict, secret: bytes | None) -> str:
    """Jeton forgé à la main (alg none, HS256 sur la clé publique…)."""
    entree = f"{_b64(json.dumps(entete).encode())}.{_b64(json.dumps(claims).encode())}"
    signature = (
        b"" if secret is None
        else hmac.new(secret, entree.encode(), hashlib.sha256).digest()
    )
    return f"{entree}.{_b64(signature)}"


async def _goutte_a_goutte(donnees: bytes, morceaux: int, intervalle: float):
    """Corps de réponse livré en ``morceaux`` parts, une toutes les ``intervalle`` s."""
    taille = -(-len(donnees) // morceaux)
    for debut in range(0, len(donnees), taille):
        await asyncio.sleep(intervalle)
        yield donnees[debut:debut + taille]


class _IdP:
    """IdP simulé (``httpx.MockTransport``, zéro réseau) : découverte, JWKS
    et endpoint token. Compte les requêtes reçues pour la découverte et pour
    le JWKS (``chargements_jwks`` : tentatives, réussies ou non).

    ``decouverte`` remplace le document de découverte ; ``statut_jwks``
    fait répondre le JWKS en erreur ; ``token_injoignable`` fait échouer la
    connexion à l'endpoint token ; ``token_goutte_a_goutte`` (intervalle en
    s) livre sa réponse en dix morceaux espacés."""

    def __init__(self, jwks: Any, id_token: str, lenteur: float = 0.0,
                 injoignable: bool = False,
                 algorithmes: list[str] | None = None,
                 decouverte: Any = None,
                 token_injoignable: bool = False,
                 statut_jwks: int = 200,
                 token_goutte_a_goutte: float = 0.0):
        self.jwks = jwks
        self.id_token = id_token
        self.lenteur = lenteur
        self.injoignable = injoignable
        self.algorithmes = ["RS256"] if algorithmes is None else algorithmes
        self.decouverte = decouverte
        self.token_injoignable = token_injoignable
        self.statut_jwks = statut_jwks
        self.token_goutte_a_goutte = token_goutte_a_goutte
        self.verifiers_recus: list[str] = []
        self.chargements_decouverte = 0
        self.chargements_jwks = 0

    def transport(self) -> httpx.MockTransport:
        async def _gerer(requete: httpx.Request) -> httpx.Response:
            if requete.method == "POST":
                if self.token_injoignable:
                    raise httpx.ConnectError("IdP injoignable (simulé)", request=requete)
                formulaire = dict(httpx.QueryParams(requete.content.decode()))
                self.verifiers_recus.append(formulaire.get("code_verifier", ""))
                if (
                    formulaire.get("code") != "code-ok"
                    or formulaire.get("code_verifier") != "verifier-attendu"
                ):
                    return httpx.Response(400, json={"error": "invalid_grant"})
                corps = {"id_token": self.id_token} if self.id_token else {}
                if self.token_goutte_a_goutte:
                    return httpx.Response(
                        200, headers={"Content-Type": "application/json"},
                        content=_goutte_a_goutte(
                            json.dumps(corps).encode(), 10, self.token_goutte_a_goutte
                        ),
                    )
                return httpx.Response(200, json=corps)
            # Requêtes comptées dès leur réception (abandonnées comprises)
            if requete.url.path.endswith("/.well-known/openid-configuration"):
                self.chargements_decouverte += 1
            elif requete.url.path.endswith("/certs"):
                self.chargements_jwks += 1
            if self.lenteur:
                await asyncio.sleep(self.lenteur)
            if requete.url.path.endswith("/.well-known/openid-configuration"):
                if self.decouverte is not None:
                    return httpx.Response(200, json=self.decouverte)
                return httpx.Response(200, json={
                    "issuer": ISS, "jwks_uri": f"{ISS}/certs",
                    "id_token_signing_alg_values_supported": self.algorithmes,
                    "authorization_endpoint": f"{ISS}/auth",
                    "token_endpoint": f"{ISS}/token",
                })
            if requete.url.path.endswith("/certs"):
                if self.injoignable:
                    raise httpx.ConnectError("IdP injoignable (simulé)", request=requete)
                if self.statut_jwks != 200:
                    return httpx.Response(self.statut_jwks, json={"error": "simulée"})
                return httpx.Response(200, json=self.jwks)
            return httpx.Response(404)

        return httpx.MockTransport(_gerer)


def _service(idp: _IdP, **reglages) -> OidcService:
    settings = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        GRIST_API_KEY="x", GRIST_DOC_ID="y",
        GRIST_SERVER_URL="https://grist.exemple.test",
        OIDC_ISSUER=ISS, OIDC_CLIENT_ID=CLIENT_ID,
        **reglages,
    )
    return OidcService(settings, transport=idp.transport())


async def _email(service: OidcService) -> str | None:
    return await service.fetch_verified_email(_req(SESSION_OIDC, QUERY_OK))


async def test_oidc_nominal(cle):
    idp = _IdP(cle.jwks(), cle.signer(_claims()))
    requete = _req(SESSION_OIDC, QUERY_OK)
    email = await _service(idp).fetch_verified_email(requete)
    assert email == "victime@exemple.fr"
    assert idp.verifiers_recus == ["verifier-attendu"]  # PKCE transmis
    # Usage unique : state, nonce et verifier ont quitté la session
    assert not set(SESSION_OIDC) & set(requete.session)


@pytest.mark.parametrize(
    "cas, claims",
    [
        ("aud", {"aud": "autre-client"}),
        ("aud_liste_sans_le_client", {"aud": ["autre-client", "encore-un"]}),
        ("aud_absent", {"aud": None}),
        ("iss", {"iss": "https://idp-pirate.exemple.test"}),
        ("iss_prefixe", {"iss": ISS + "-pirate"}),
        ("iss_absent", {"iss": None}),
        ("sub_absent", {"sub": None}),
        ("exp", {"exp": -3600, "iat": -7200}),
        ("exp_hors_tolerance", {"exp": -120}),
        ("exp_absent", {"exp": None}),
        ("iat_absent", {"iat": None}),
        ("iat_futur", {"iat": 600}),
        ("nbf_futur", {"nbf": 600}),
        ("nonce_absent", {"nonce": None}),
        ("nonce_faux", {"nonce": "autre-nonce"}),
        ("nonce_non_ascii", {"nonce": "nonce-é"}),
        ("email_non_verifie", {"email_verified": False}),
        ("email_verified_texte", {"email_verified": "true"}),
        ("email_verified_absent", {"email_verified": None}),
        ("email_absent", {"email": None}),
        # Partie autorisée (OpenID Connect Core §3.1.3.7, points 4 et 5)
        ("azp_autre_client", {"azp": "autre-client"}),
        ("aud_liste_azp_autre_client", {"aud": ["autre-client", CLIENT_ID],
                                        "azp": "autre-client"}),
        ("aud_liste_sans_azp", {"aud": ["autre-client", CLIENT_ID]}),
        ("azp_non_texte", {"azp": [CLIENT_ID]}),
    ],
)
async def test_oidc_jeton_refuse(cle, cas, claims):
    idp = _IdP(cle.jwks(), cle.signer(_claims(**claims)))
    requete = _req(SESSION_OIDC, QUERY_OK)
    assert await _service(idp).fetch_verified_email(requete) is None, cas
    assert not set(SESSION_OIDC) & set(requete.session)


@pytest.mark.parametrize(
    "cas, claims",
    [
        ("aud_liste_avec_le_client", {"aud": ["autre-client", CLIENT_ID], "azp": CLIENT_ID}),
        ("aud_liste_d_un_seul_client_sans_azp", {"aud": [CLIENT_ID]}),
        ("azp_du_client", {"azp": CLIENT_ID}),
        ("exp_dans_la_tolerance", {"exp": -20}),
        ("iat_futur_dans_la_tolerance", {"iat": 20}),
        ("nbf_passe", {"nbf": -10}),
    ],
)
async def test_oidc_jeton_accepte(cle, cas, claims):
    idp = _IdP(cle.jwks(), cle.signer(_claims(**claims)))
    assert await _email(_service(idp)) == "victime@exemple.fr", cas


async def test_oidc_signature_d_une_autre_cle_refusee(cle, autre_cle):
    # Signé par une autre clé mais présenté sous le kid de la clé publiée
    idp = _IdP(cle.jwks(), autre_cle.signer(_claims(), kid=KID))
    assert await _email(_service(idp)) is None


@pytest.mark.parametrize(
    "session, query",
    [
        (SESSION_OIDC, {**QUERY_OK, "state": "etat-faux"}),
        (SESSION_OIDC, {**QUERY_OK, "state": "état-non-ascii"}),
        (SESSION_OIDC, {"code": "code-ok"}),  # state absent
        ({k: v for k, v in SESSION_OIDC.items() if k != "oidc_state"}, QUERY_OK),
        ({k: v for k, v in SESSION_OIDC.items() if k != "oidc_pkce_verifier"}, QUERY_OK),
        ({**SESSION_OIDC, "oidc_pkce_verifier": "verifier-different"}, QUERY_OK),
        (SESSION_OIDC, {"state": "etat-attendu"}),  # code absent
    ],
)
async def test_oidc_state_ou_verifier_refuses(cle, session, query):
    idp = _IdP(cle.jwks(), cle.signer(_claims()))
    requete = _req(session, query)
    assert await _service(idp).fetch_verified_email(requete) is None


async def test_oidc_alg_none_refuse(cle, caplog):
    jeton = _jeton_brut({"alg": "none", "kid": KID}, _claims(), secret=None)
    idp = _IdP(cle.jwks(), jeton, algorithmes=["RS256", "none"])
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        assert await _email(_service(idp)) is None
    assert "algorithme refusé" in " ".join(r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("annonces", [["RS256"], ["RS256", "HS256"]])
async def test_oidc_hs256_signe_avec_la_cle_publique_refuse(cle, annonces):
    """Confusion d'algorithme : HMAC dont le « secret » est la clé publique
    (connue de tous). Refusé même si l'IdP annonce HS256."""
    jeton = _jeton_brut({"alg": "HS256", "kid": KID}, _claims(), secret=cle.publique_pem)
    idp = _IdP(cle.jwks(), jeton, algorithmes=annonces)
    assert await _email(_service(idp)) is None


async def test_oidc_algorithme_non_annonce_refuse(cle):
    jwk_sans_alg = {k: v for k, v in cle.jwk.items() if k != "alg"}
    jeton = cle.signer(_claims(), alg="RS512")
    idp = _IdP({"keys": [jwk_sans_alg]}, jeton, algorithmes=["RS256"])
    assert await _email(_service(idp)) is None
    # Annoncé par l'IdP et compatible avec la clé : accepté
    idp = _IdP({"keys": [jwk_sans_alg]}, jeton, algorithmes=["RS256", "RS512"])
    assert await _email(_service(idp)) == "victime@exemple.fr"


async def test_oidc_algorithme_different_de_celui_de_la_cle_refuse(cle):
    """La clé publiée est déclarée RS256 : un jeton PS256 n'est pas vérifié avec."""
    jeton = cle.signer(_claims(), alg="PS256")
    idp = _IdP({"keys": [{**cle.jwk, "alg": "RS256"}]}, jeton, algorithmes=["RS256", "PS256"])
    assert await _email(_service(idp)) is None


async def test_oidc_cle_ec_acceptee_et_type_de_cle_controle(cle):
    cle_ec = _Cle(kid="cle-ec", courbe=True)
    jeton = cle_ec.signer(_claims(), alg="ES256")
    idp = _IdP(cle.jwks(cle_ec), jeton, algorithmes=["RS256", "ES256"])
    assert await _email(_service(idp)) == "victime@exemple.fr"
    # En-tête RS256 sur le kid d'une clé EC : refusé, que le JWK déclare son
    # algorithme (ES256) ou non (type de clé incompatible avec RS256)
    jeton = _jeton_brut({"alg": "RS256", "kid": "cle-ec"}, _claims(), secret=b"x")
    ec_sans_alg = {k: v for k, v in cle_ec.jwk.items() if k != "alg"}
    for jwks in (cle.jwks(cle_ec), {"keys": [cle.jwk, ec_sans_alg]}):
        idp = _IdP(jwks, jeton, algorithmes=["RS256", "ES256"])
        assert await _email(_service(idp)) is None


async def test_oidc_cle_de_chiffrement_ignoree(cle):
    idp = _IdP({"keys": [{**cle.jwk, "use": "enc"}]}, cle.signer(_claims()))
    assert await _email(_service(idp)) is None


async def test_oidc_sans_kid_une_seule_cle_acceptee(cle, autre_cle):
    jeton = cle.signer(_claims(), kid=None)
    assert await _email(_service(_IdP(cle.jwks(), jeton))) == "victime@exemple.fr"
    # Plusieurs clés de signature et pas de kid : ambigu, refusé
    assert await _email(_service(_IdP(cle.jwks(autre_cle), jeton))) is None


@pytest.mark.parametrize("jeton", ["", "pas-un-jwt", "a.b.c", "....."])
async def test_oidc_jeton_malforme_refuse(cle, jeton):
    assert await _email(_service(_IdP(cle.jwks(), jeton or "x"))) is None


class _Horloge:
    """Horloge monotone du module OIDC, avancée à la main (caches, intervalle)."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t


@pytest.fixture
def horloge(monkeypatch) -> _Horloge:
    import app.services.oidc_service as module_oidc

    faux = _Horloge()
    monkeypatch.setattr(module_oidc, "time", faux)
    return faux


async def test_oidc_kid_inconnu_rotation_des_cles(horloge, cle, autre_cle):
    """Rotation : l'IdP publie une nouvelle clé ; le premier jeton signé avec
    elle provoque UN rechargement du JWKS, puis est accepté."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()))
    service = _service(idp)
    assert await _email(service) == "victime@exemple.fr"
    assert idp.chargements_jwks == 1
    horloge.t += 60  # clés toujours en cache (300 s), rechargement permis (10 s)
    idp.jwks = cle.jwks(autre_cle)
    idp.id_token = autre_cle.signer(_claims())
    assert await _email(service) == "victime@exemple.fr"
    assert idp.chargements_jwks == 2
    # Nouvelles clés en cache : plus de rechargement, ancienne clé toujours acceptée
    assert await _email(service) == "victime@exemple.fr"
    idp.id_token = cle.signer(_claims())
    assert await _email(service) == "victime@exemple.fr"
    assert idp.chargements_jwks == 2


async def test_oidc_kid_inconnu_un_seul_rechargement_puis_refus(horloge, cle, autre_cle):
    idp = _IdP(cle.jwks(), cle.signer(_claims()))
    service = _service(idp)
    assert await _email(service) == "victime@exemple.fr"
    horloge.t += 60
    idp.id_token = autre_cle.signer(_claims())  # kid jamais publié
    assert await _email(service) is None
    assert idp.chargements_jwks == 2  # un rechargement, pas une boucle


async def test_oidc_rechargement_des_cles_borne_dans_le_temps(horloge, cle, autre_cle):
    """Au plus un rechargement du JWKS toutes les 10 s, quel que soit le
    nombre de jetons à kid inconnu."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()))
    service = _service(idp)
    assert await _email(service) == "victime@exemple.fr"
    idp.id_token = autre_cle.signer(_claims())
    for _ in range(5):
        horloge.t += 1
        assert await _email(service) is None
    assert idp.chargements_jwks == 1  # 5 s après le chargement : aucun
    horloge.t += 5
    assert await _email(service) is None
    assert idp.chargements_jwks == 2  # 10 s : un rechargement
    assert await _email(service) is None
    assert idp.chargements_jwks == 2
    # Cache froid avec un kid inconnu : un seul chargement, pas de second
    idp_froid = _IdP(cle.jwks(), autre_cle.signer(_claims()))
    assert await _email(_service(idp_froid)) is None
    assert idp_froid.chargements_jwks == 1


async def test_oidc_cles_en_cache_et_expiration(horloge, cle):
    idp = _IdP(cle.jwks(), cle.signer(_claims()))
    service = _service(idp)
    for _ in range(3):
        horloge.t += 60
        assert await _email(service) == "victime@exemple.fr"
    assert idp.chargements_jwks == 1
    # Plus de 300 s après le chargement : clés rechargées ; la clé retirée
    # par l'IdP n'est plus acceptée
    horloge.t += 300
    idp.jwks = {"keys": []}
    assert await _email(service) is None
    assert idp.chargements_jwks == 2


async def test_oidc_jetons_simultanes_a_kid_inconnu_un_seul_rechargement(horloge, cle, autre_cle):
    """Le plafond (un rechargement toutes les 10 s) tient aussi pour des
    jetons SIMULTANÉS : ceux qui arrivent pendant le téléchargement
    l'attendent au lieu d'en lancer un chacun."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.3)
    service = _service(idp)
    assert await _email(service) == "victime@exemple.fr"
    horloge.t += 60
    idp.id_token = autre_cle.signer(_claims())  # kid jamais publié
    assert await asyncio.gather(*[_email(service) for _ in range(50)]) == [None] * 50
    assert idp.chargements_jwks == 2  # chargement initial + UN rechargement
    # Cache froid avec un kid inconnu, jetons simultanés : un seul chargement
    idp_froid = _IdP(cle.jwks(), autre_cle.signer(_claims()), lenteur=0.3)
    service_froid = _service(idp_froid)
    assert await asyncio.gather(*[_email(service_froid) for _ in range(50)]) == [None] * 50
    assert idp_froid.chargements_jwks == 1


async def test_oidc_rotation_jetons_simultanes_acceptes(horloge, cle, autre_cle):
    """Rotation des clés : des connexions simultanées signées avec la
    nouvelle clé partagent UN rechargement et sont toutes acceptées (aucune
    n'est refusée parce qu'un rechargement vient d'être lancé)."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.3)
    service = _service(idp)
    assert await _email(service) == "victime@exemple.fr"
    horloge.t += 60
    idp.jwks = cle.jwks(autre_cle)
    idp.id_token = autre_cle.signer(_claims())
    emails = await asyncio.gather(*[_email(service) for _ in range(20)])
    assert emails == ["victime@exemple.fr"] * 20
    assert idp.chargements_jwks == 2


async def test_oidc_callbacks_simultanes_a_cache_froid(cle):
    """Cache froid, callbacks simultanés : UNE découverte et UN JWKS,
    partagés (et non un téléchargement de chaque par callback)."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.3)
    service = _service(idp)
    emails = await asyncio.gather(*[_email(service) for _ in range(30)])
    assert emails == ["victime@exemple.fr"] * 30
    assert (idp.chargements_decouverte, idp.chargements_jwks) == (1, 1)


async def test_oidc_demarrages_simultanes_une_seule_decouverte(horloge, cle):
    """/auth/sso (sans authentification) au moment où la découverte expire :
    un seul téléchargement pour toutes les requêtes simultanées."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.3)
    service = _service(idp)
    await service.authorize_redirect_url(_req())
    horloge.t += 301  # découverte expirée
    urls = await asyncio.gather(*[service.authorize_redirect_url(_req()) for _ in range(50)])
    assert all(url.startswith(f"{ISS}/auth?") for url in urls)
    assert idp.chargements_decouverte == 2


async def test_oidc_jwks_en_erreur_tentatives_limitees(horloge, cle, autre_cle):
    """JWKS en erreur : une tentative de rechargement échouée compte aussi
    (au plus une toutes les 10 s) ; à cache froid, les appels simultanés
    partagent la même tentative au lieu de la refaire chacun à la suite."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()))
    service = _service(idp)
    assert await _email(service) == "victime@exemple.fr"
    horloge.t += 60
    idp.statut_jwks = 500
    idp.id_token = autre_cle.signer(_claims())
    for _ in range(20):
        assert await _email(service) is None
    assert idp.chargements_jwks == 2  # chargement initial + une tentative
    horloge.t += 10
    assert await _email(service) is None
    assert idp.chargements_jwks == 3
    idp_froid = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.3, statut_jwks=500)
    service_froid = _service(idp_froid)
    assert await asyncio.gather(*[_email(service_froid) for _ in range(20)]) == [None] * 20
    assert idp_froid.chargements_jwks == 1


async def test_oidc_appel_annule_n_interrompt_pas_le_telechargement_partage(cle):
    """Un callback abandonné (client parti) pendant le téléchargement partagé
    ne l'annule pas pour les autres."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.3)
    service = _service(idp)
    premier = asyncio.create_task(_email(service))
    second = asyncio.create_task(_email(service))
    await asyncio.sleep(0.1)
    premier.cancel()
    assert await second == "victime@exemple.fr"
    assert (idp.chargements_decouverte, idp.chargements_jwks) == (1, 1)
    with pytest.raises(asyncio.CancelledError):
        await premier


def test_oidc_telechargement_d_une_autre_boucle_jamais_rejoint(cle):
    """Boucle d'événements abandonnée avec un téléchargement en suspens :
    l'appel suivant, dans une autre boucle, fait le sien au lieu d'attendre
    sans fin une tâche qui ne s'exécutera plus."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.3)
    service = _service(idp)
    ancienne = asyncio.new_event_loop()

    async def _abandonner() -> None:
        ancienne.create_task(service._get_metadata())
        await asyncio.sleep(0.05)

    try:
        ancienne.run_until_complete(_abandonner())
        assert service._decouverte_en_cours is not None
        assert not service._decouverte_en_cours.done()
        assert asyncio.run(asyncio.wait_for(_email(service), 5)) == "victime@exemple.fr"
    finally:
        # Ménage : la tâche suspendue de l'ancienne boucle est annulée
        for tache in asyncio.all_tasks(ancienne):
            tache.cancel()
        ancienne.run_until_complete(asyncio.sleep(0))
        ancienne.close()


async def test_oidc_email_verified_non_exige_si_desactive(cle):
    idp = _IdP(cle.jwks(), cle.signer(_claims(email_verified=None)))
    service = _service(idp, OIDC_REQUIRE_EMAIL_VERIFIED=False)
    assert await _email(service) == "victime@exemple.fr"


async def test_oidc_idp_injoignable_journalise_a_part(cle, caplog):
    idp = _IdP(cle.jwks(), cle.signer(_claims()), injoignable=True)
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        assert await _email(_service(idp)) is None
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "IdP injoignable" in messages
    assert "id_token invalide" not in messages


@pytest.mark.parametrize("jwks", [{"pas": "de clés"}, {"keys": "texte"}, ["liste"]])
async def test_oidc_jwks_invalide_traite_comme_idp_injoignable(cle, caplog, jwks):
    idp = _IdP(jwks, cle.signer(_claims()))
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        assert await _email(_service(idp)) is None
    assert "IdP injoignable" in " ".join(r.getMessage() for r in caplog.records)


DECOUVERTE_SANS_JWKS = {
    "issuer": ISS, "id_token_signing_alg_values_supported": ["RS256"],
    "authorization_endpoint": f"{ISS}/auth", "token_endpoint": f"{ISS}/token",
}


@pytest.mark.parametrize(
    "cas, decouverte, attendu",
    [
        ("pas_un_objet", ["liste"], "réponse inattendue de l'IdP à l'échange du code"),
        ("sans_endpoints", {"issuer": ISS}, "réponse inattendue de l'IdP à l'échange du code"),
        ("sans_jwks_uri", DECOUVERTE_SANS_JWKS, "IdP injoignable — clés de signature"),
    ],
)
async def test_oidc_decouverte_incomplete(cle, caplog, cas, decouverte, attendu):
    idp = _IdP(cle.jwks(), cle.signer(_claims()), decouverte=decouverte)
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        assert await _email(_service(idp)) is None, cas
    assert attendu in " ".join(r.getMessage() for r in caplog.records), cas


async def test_oidc_echange_du_code_en_echec(cle, caplog):
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        idp = _IdP(cle.jwks(), cle.signer(_claims()), token_injoignable=True)
        assert await _email(_service(idp)) is None
        assert await _email(_service(_IdP(cle.jwks(), ""))) is None  # pas d'id_token
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "IdP injoignable à l'échange du code (ConnectError)" in messages
    assert "id_token absent" in messages


async def test_oidc_jeton_invalide_distingue_de_l_idp_injoignable(cle, caplog):
    idp = _IdP(cle.jwks(), cle.signer(_claims(aud="autre-client")))
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        await _email(_service(idp))
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "id_token invalide (InvalidAudienceError)" in messages
    assert "IdP injoignable" not in messages


@pytest.mark.parametrize(
    "claims, motif",
    [
        ({"aud": ["autre-client", CLIENT_ID], "azp": "autre-client"}, "azp d'un autre client"),
        ({"aud": ["autre-client", CLIENT_ID]}, "azp absent (plusieurs audiences)"),
    ],
)
async def test_oidc_partie_autorisee_motif_journalise(cle, caplog, claims, motif):
    idp = _IdP(cle.jwks(), cle.signer(_claims(**claims)))
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        assert await _email(_service(idp)) is None
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert f"id_token invalide ({motif})" in messages
    assert "autre-client" not in messages  # aucun contenu du jeton au journal


async def test_oidc_journaux_sobres(cle, caplog):
    """Ni jeton, ni URL de l'IdP, ni email dans les journaux d'un refus —
    tous loggers confondus, racine au niveau INFO comme en production
    (``basicConfig(level=INFO)`` de main.py) : sinon httpx y écrivait chaque
    requête vers l'IdP, URL comprise (« HTTP Request: GET https://… »)."""
    import app.main  # noqa: F401 — configure les journaux à l'import, comme en production

    jetons = [
        cle.signer(_claims(aud="autre-client")),
        cle.signer(_claims(), kid="kid-inconnu"),
        _jeton_brut({"alg": "none", "kid": KID}, _claims(), secret=None),
    ]
    caplog.set_level(logging.INFO)  # racine : niveau de production
    with caplog.at_level(logging.DEBUG, logger="app.services.oidc_service"):
        for jeton in jetons:
            assert await _email(_service(_IdP(cle.jwks(), jeton))) is None
        await _email(_service(_IdP(cle.jwks(), jetons[0], injoignable=True)))
        # JWKS en erreur 503 : httpx journalisait la requête ET son statut
        assert await _email(_service(_IdP(cle.jwks(), jetons[0], statut_jwks=503))) is None
    texte = " ".join(r.getMessage() for r in caplog.records)
    assert texte
    assert "HTTPStatusError" in texte  # refus journalisé par l'application, sans URL
    for jeton in jetons:
        assert jeton not in texte and jeton.split(".")[1] not in texte
    assert "idp.exemple.test" not in texte and "http" not in texte
    assert "victime" not in texte.lower()


async def test_oidc_validation_ne_bloque_pas_la_boucle(cle):
    """Les appels à l'IdP (découverte, JWKS) sont asynchrones : un IdP lent
    ne fige pas la boucle d'événements."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.3)
    service = _service(idp)
    battements = 0

    async def _battre():
        nonlocal battements
        while True:
            await asyncio.sleep(0.01)
            battements += 1

    tache = asyncio.create_task(_battre())
    try:
        email = await _email(service)
    finally:
        tache.cancel()
    assert email == "victime@exemple.fr"
    assert battements >= 10  # ~0,6 s de réponses lentes, boucle jamais figée


async def test_oidc_echeance_totale_vers_l_idp(monkeypatch, cle, caplog):
    """IdP qui ne répond pas : échec borné par l'échéance totale, journalisé
    « IdP injoignable »."""
    import app.services.oidc_service as module_oidc

    idp = _IdP(cle.jwks(), cle.signer(_claims()))
    service = _service(idp)
    await service._get_metadata()  # découverte en cache, seul le JWKS traîne
    idp.lenteur = 5.0
    monkeypatch.setattr(module_oidc, "_ECHEANCE_IDP_S", 0.1)
    debut = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        assert await _email(service) is None
    assert time.monotonic() - debut < 2.0
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "IdP injoignable" in messages and "TimeoutException" in messages


async def test_oidc_echeance_totale_a_l_echange_du_code(monkeypatch, cle, caplog):
    """Réponse de l'endpoint token livrée au goutte-à-goutte (le délai par
    opération n'est jamais atteint) : l'échange du code est borné par la même
    échéance totale que les téléchargements."""
    import app.services.oidc_service as module_oidc

    idp = _IdP(cle.jwks(), cle.signer(_claims()), token_goutte_a_goutte=0.3)
    service = _service(idp)
    await service._get_metadata()
    monkeypatch.setattr(module_oidc, "_ECHEANCE_IDP_S", 0.5)
    debut = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="app.services.oidc_service"):
        assert await _email(service) is None  # 10 morceaux × 0,3 s : 3 s sans échéance
    assert time.monotonic() - debut < 2.0
    messages = " ".join(r.getMessage() for r in caplog.records)
    assert "IdP injoignable à l'échange du code (TimeoutException)" in messages


async def test_oidc_validations_concurrentes(cle):
    """Validations simultanées (boucle unique, caches remplacés d'un bloc) :
    toutes aboutissent, cache froid compris."""
    idp = _IdP(cle.jwks(), cle.signer(_claims()), lenteur=0.02)
    service = _service(idp)
    emails = await asyncio.gather(*[_email(service) for _ in range(8)])
    assert emails == ["victime@exemple.fr"] * 8
    assert await _email(service) == "victime@exemple.fr"


def test_oidc_algorithmes_acceptes_asymetriques_seulement():
    import app.services.oidc_service as module_oidc

    acceptes = module_oidc._ALGORITHMES_ASYMETRIQUES
    assert "RS256" in acceptes
    assert not {"none", "HS256", "HS384", "HS512"} & acceptes
    assert all(alg[:2] in {"RS", "PS", "ES"} for alg in acceptes)
    # Découverte sans liste d'algorithmes : RS256 seul
    assert module_oidc._algorithmes_annonces({}) == {"RS256"}
    assert module_oidc._algorithmes_annonces(
        {"id_token_signing_alg_values_supported": ["HS256", "none", "ES256"]}
    ) == {"ES256"}


# --- 8. Registre des sessions révoquées (déconnexion) ---


def test_revocation_persistee_et_relue_apres_redemarrage(tmp_path):
    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "data" / "sessions_revoquees.json"
    horloge = [1_000_000.0]
    registre = RegistreRevocations(fichier, horloge=lambda: horloge[0])
    registre.revoquer("sid-a", 1_000_000.0 + 3600)
    registre.revoquer("sid-deja-expire", 999_000.0)  # expirée d'elle-même : ignorée
    assert registre.est_revoquee("sid-a")
    assert not registre.est_revoquee("sid-deja-expire")
    assert not registre.est_revoquee(None) and not registre.est_revoquee("")
    # « Redémarrage » : nouveau registre sur le même fichier
    relu = RegistreRevocations(fichier, horloge=lambda: horloge[0])
    assert relu.est_revoquee("sid-a")
    # Au-delà de l'expiration naturelle : purgée
    horloge[0] += 3601
    assert not relu.est_revoquee("sid-a")
    relu.revoquer("sid-b", horloge[0] + 10)
    assert json.loads(fichier.read_text(encoding="utf-8")) == {"sid-b": horloge[0] + 10}


def test_revocation_fichier_illisible_ou_forge(tmp_path):
    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "revoquees.json"
    fichier.write_text("{pas du json", encoding="utf-8")
    registre = RegistreRevocations(fichier, horloge=lambda: 0.0)
    assert not registre.est_revoquee("x")  # illisible : aucune erreur levée
    forge = tmp_path / "forge.json"  # sans la perte notée du fichier illisible
    forge.write_text(json.dumps({"ok": 100, "x" * 500: 100, "bool": True, "txt": "1"}),
                     encoding="utf-8")
    relu = RegistreRevocations(forge, horloge=lambda: 0.0)
    assert relu.est_revoquee("ok") and relu.nombre() == 1
    # Entrées forgées ignorées une à une : le fichier reste lisible
    assert not relu.anterieure_a_une_perte(-1.0)


@pytest.mark.parametrize("contenu", ["tronque", "liste", "binaire"])
def test_revocation_fichier_illisible_echec_ferme_et_conserve(tmp_path, caplog, contenu):
    """Fichier illisible au redémarrage : les révocations qu'il portait sont
    perdues, donc toute session ouverte AVANT le démarrage est refusée
    (reconnexion de tous) ; le fichier est mis de côté, jamais écrasé par la
    révocation suivante ; une erreur est journalisée une fois."""
    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "revoquees.json"
    horloge = [1_000_000.0]
    RegistreRevocations(fichier, horloge=lambda: horloge[0]).revoquer("sid-vole", 1_003_600.0)
    illisible = {
        "tronque": fichier.read_bytes()[:-3],
        "liste": b'["sid-vole"]',
        "binaire": b"\xff\xfe\x00",
    }[contenu]
    fichier.write_bytes(illisible)
    horloge[0] += 60.5  # redémarrage une minute plus tard
    with caplog.at_level(logging.ERROR, logger="app.core.revocation"):
        relu = RegistreRevocations(fichier, horloge=lambda: horloge[0])
        relu.charger()
        relu.charger()
    erreurs = [r.getMessage() for r in caplog.records if r.name == "app.core.revocation"]
    assert len(erreurs) == 1 and "illisible" in erreurs[0]
    assert str(tmp_path) not in erreurs[0]  # nom du fichier seul, jamais le chemin
    # Sessions authentifiées avant le démarrage : refusées ; après : acceptées
    assert relu.anterieure_a_une_perte(999_000.0)
    assert relu.anterieure_a_une_perte(None)
    assert not relu.anterieure_a_une_perte(1_000_060.0)  # même seconde que le démarrage
    assert not relu.anterieure_a_une_perte(1_000_100.0)
    # Fichier d'origine conservé, à côté ; la révocation suivante ne l'écrase pas
    assert not fichier.exists()
    mis_de_cote = list(tmp_path.glob("revoquees.json.illisible-*"))
    assert [p.read_bytes() for p in mis_de_cote] == [illisible]
    relu.revoquer("sid-nouveau", horloge[0] + 3600)
    assert mis_de_cote[0].read_bytes() == illisible
    assert json.loads(fichier.read_text(encoding="utf-8")) == {"sid-nouveau": horloge[0] + 3600}


def test_revocation_fichier_absent_ou_memoire_seule_sans_echec_ferme(tmp_path):
    """Premier démarrage (fichier absent), chemin vide ou chemin qui ne peut
    pas porter de fichier (dossier ; dossier parent qui est un fichier) :
    rien n'a été perdu, aucune session n'est refusée pour ce motif, rien
    n'est renommé."""
    from app.core.revocation import RegistreRevocations

    bloquant = tmp_path / "fichier"
    bloquant.write_text("", encoding="utf-8")
    dossier = tmp_path / "dossier"
    dossier.mkdir()
    for chemin in (tmp_path / "absent.json", "", bloquant / "sous" / "r.json", dossier):
        registre = RegistreRevocations(chemin, horloge=lambda: 1_000_000.0)
        registre.charger()
        assert not registre.anterieure_a_une_perte(1.0)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["dossier", "fichier"]


def test_revocation_deux_fichiers_illisibles_dans_la_meme_seconde(tmp_path):
    """Deux démarrages sur un fichier illisible dans la même seconde : la
    première copie mise de côté n'est pas écrasée par la seconde."""
    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "revoquees.json"
    for contenu in ("{premier", "{second"):
        fichier.write_text(contenu, encoding="utf-8")
        RegistreRevocations(fichier, horloge=lambda: 1_000_000.0).charger()
    copies = {p.name: p.read_text(encoding="utf-8")
              for p in tmp_path.glob("revoquees.json.illisible-*")}
    assert copies == {
        "revoquees.json.illisible-19700112T134640Z": "{premier",
        "revoquees.json.illisible-19700112T134640Z-1": "{second",
    }


def test_revocation_fichier_illisible_impossible_a_mettre_de_cote(tmp_path, monkeypatch):
    """Si le fichier illisible ne peut pas être renommé, il n'est jamais
    écrasé : les révocations suivantes restent en mémoire."""
    from pathlib import Path

    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "revoquees.json"
    fichier.write_text("{tronqué", encoding="utf-8")

    def _refus(self, cible):
        raise PermissionError("verrouillé")

    monkeypatch.setattr(Path, "rename", _refus)
    registre = RegistreRevocations(fichier, horloge=lambda: 1_000_000.0)
    registre.revoquer("a", 1_003_600.0)
    assert registre.est_revoquee("a")
    assert fichier.read_text(encoding="utf-8") == "{tronqué"
    assert registre.anterieure_a_une_perte(999_999.0)


def test_revocation_dossier_inaccessible_eacces_jamais_d_exception(tmp_path, monkeypatch,
                                                                  caplog):
    """Dossier du registre non traversable (montage créé par root en 0700,
    volume réseau en erreur) : ``stat`` échoue en EACCES, y compris dans la
    mise de côté du fichier. Aucune exception ne sort du registre : ERROR
    journalisée une fois, échec fermé, fichier laissé en place et jamais
    écrasé, révocations gardées en mémoire."""
    from app.core.revocation import RegistreRevocations
    from tests.conftest import refuser_acces_sous

    fichier = tmp_path / "revoquees.json"
    fichier.write_text(json.dumps({"sid-vole": 1_003_600.0}), encoding="utf-8")
    with monkeypatch.context() as m:
        refuser_acces_sous(m, tmp_path)
        registre = RegistreRevocations(fichier, horloge=lambda: 1_000_000.0)
        with caplog.at_level(logging.ERROR, logger="app.core.revocation"):
            registre.charger()
            registre.charger()
        assert registre.anterieure_a_une_perte(999_999.0)  # échec fermé
        assert not registre.anterieure_a_une_perte(1_000_000.0)
        assert not registre.est_revoquee("sid-vole")  # contenu inaccessible
        registre.revoquer("sid-nouveau", 1_003_600.0)
        assert registre.est_revoquee("sid-nouveau")  # en mémoire
    erreurs = [r.getMessage() for r in caplog.records if r.name == "app.core.revocation"]
    assert len(erreurs) == 1
    assert "illisible (PermissionError)" in erreurs[0] and "laissé en place" in erreurs[0]
    assert str(tmp_path) not in erreurs[0]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["revoquees.json"]
    assert json.loads(fichier.read_text(encoding="utf-8")) == {"sid-vole": 1_003_600.0}


def _registre_tronque_puis_redemarrage(fichier, horloge):
    """Révocation de ``sid-vole`` (session ouverte à 999 000), registre tronqué
    (arrêt brutal de l'hôte), puis redémarrage une minute plus tard."""
    from app.core.revocation import RegistreRevocations

    RegistreRevocations(fichier, horloge=lambda: horloge[0]).revoquer(
        "sid-vole", 999_000.0 + 12 * 3600
    )
    fichier.write_bytes(fichier.read_bytes()[:-3])
    horloge[0] += 60.0
    redemarre = RegistreRevocations(fichier, horloge=lambda: horloge[0])
    redemarre.charger()
    assert redemarre.anterieure_a_une_perte(999_000.0)
    return redemarre


@pytest.mark.parametrize("deconnexion_entre_deux", [False, True],
                         ids=["fichier_absent", "registre_reecrit"])
def test_revocation_perte_persistante_jusqu_a_la_duree_absolue(tmp_path,
                                                                deconnexion_entre_deux):
    """La perte d'un registre illisible survit aux redémarrages suivants :
    au second, le fichier d'origine est absent (mis de côté) ou réécrit avec
    les seules nouvelles révocations, mais la copie d'une session ouverte
    avant la perte reste refusée — jusqu'à ce que la durée absolue d'une
    session l'ait de toute façon expirée."""
    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "revoquees.json"
    horloge = [1_000_000.0]
    premier = _registre_tronque_puis_redemarrage(fichier, horloge)  # perte à 1 000 060
    if deconnexion_entre_deux:
        premier.revoquer("sid-autre", horloge[0] + 3600)
    horloge[0] += 600.0  # second redémarrage, dix minutes plus tard
    second = RegistreRevocations(fichier, horloge=lambda: horloge[0])
    second.charger()
    assert second.anterieure_a_une_perte(999_000.0)  # copie volée : toujours refusée
    assert second.anterieure_a_une_perte(None)
    assert not second.anterieure_a_une_perte(1_000_060.0)  # ouverte après la perte
    assert not second.anterieure_a_une_perte(1_000_300.0)
    assert second.est_revoquee("sid-autre") is deconnexion_entre_deux
    # Durée absolue écoulée depuis la perte : plus aucune session antérieure
    # ne peut être valide, la perte est oubliée
    horloge[0] = 1_000_060.0 + 12 * 3600
    troisieme = RegistreRevocations(fichier, horloge=lambda: horloge[0])
    troisieme.charger()
    assert not troisieme.anterieure_a_une_perte(999_000.0)
    assert not list(tmp_path.glob("revoquees.json.perte*"))


def test_revocation_perte_impossible_a_noter_fichier_laisse_en_place(tmp_path):
    """Si la perte ne peut pas être notée à côté du registre, le fichier
    illisible n'est pas mis de côté : il reste la trace de la perte, et le
    redémarrage suivant échoue fermé à son tour."""
    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "revoquees.json"
    (tmp_path / "revoquees.json.perte").mkdir()  # emplacement de la note occupé
    horloge = [1_000_000.0]
    premier = _registre_tronque_puis_redemarrage(fichier, horloge)
    tronque = fichier.read_bytes()
    premier.revoquer("sid-autre", horloge[0] + 3600)
    assert premier.est_revoquee("sid-autre")  # en mémoire
    assert fichier.read_bytes() == tronque  # jamais réécrit
    assert not list(tmp_path.glob("revoquees.json.illisible-*"))
    horloge[0] += 600.0
    second = RegistreRevocations(fichier, horloge=lambda: horloge[0])
    assert second.anterieure_a_une_perte(999_000.0)


@pytest.mark.parametrize("registre_present", [True, False], ids=["registre", "sans_registre"])
@pytest.mark.parametrize("note", ["{corrompue", '"texte"', "true", "1e999"])
def test_revocation_note_de_perte_illisible_echec_ferme(tmp_path, caplog, note,
                                                        registre_present):
    """Note de perte illisible, registre lisible ou absent (mis de côté par un
    démarrage précédent) : échec fermé depuis ce démarrage (une ERROR), puis
    note réécrite pour les redémarrages suivants."""
    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "revoquees.json"
    if registre_present:
        fichier.write_text(json.dumps({"sid-a": 1_003_600.0}), encoding="utf-8")
    (tmp_path / "revoquees.json.perte").write_text(note, encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="app.core.revocation"):
        registre = RegistreRevocations(fichier, horloge=lambda: 1_000_000.0)
        registre.charger()
    erreurs = [r.getMessage() for r in caplog.records if r.name == "app.core.revocation"]
    assert len(erreurs) == 1 and "perte" in erreurs[0]
    assert str(tmp_path) not in erreurs[0]
    assert registre.anterieure_a_une_perte(999_999.0)
    assert not registre.anterieure_a_une_perte(1_000_000.0)
    assert registre.est_revoquee("sid-a") is registre_present  # révocations gardées
    relu = RegistreRevocations(fichier, horloge=lambda: 1_000_600.0)
    assert relu.anterieure_a_une_perte(999_999.0)
    assert not relu.anterieure_a_une_perte(1_000_000.0)


@pytest.mark.parametrize("note", ["2000000", "1e20"])
def test_revocation_note_de_perte_dans_le_futur_bornee_au_demarrage(tmp_path, caplog,
                                                                    note):
    """Horloge revenue en arrière : une note de perte postérieure au démarrage
    ne refuse jamais une session ouverte depuis (pas de boucle de connexion),
    et un instant démesuré n'empêche pas le chargement."""
    from app.core.revocation import RegistreRevocations

    fichier = tmp_path / "revoquees.json"
    (tmp_path / "revoquees.json.perte").write_text(note, encoding="utf-8")
    registre = RegistreRevocations(fichier, horloge=lambda: 1_000_000.0)
    with caplog.at_level(logging.WARNING, logger="app.core.revocation"):
        registre.charger()
    assert any("perdu lors d'un démarrage précédent" in r.getMessage()
               for r in caplog.records if r.name == "app.core.revocation")
    assert registre.anterieure_a_une_perte(999_999.0)
    assert not registre.anterieure_a_une_perte(1_000_000.0)


@pytest.mark.parametrize("duree_absolue, encore_refusee", [(3600, False), (12 * 3600, True)])
def test_revocation_note_de_perte_bornee_par_la_duree_absolue_reglee(
    tmp_path, monkeypatch, duree_absolue, encore_refusee
):
    """Le registre de l'application oublie une perte notée quand
    SESSION_ABSOLUTE_MAX_AGE_SECONDS s'est écoulée depuis : plus aucune
    session antérieure ne peut alors être valide."""
    from app import dependencies

    fichier = tmp_path / "revoquees.json"
    monkeypatch.setenv("SESSIONS_REVOQUEES_FILE", str(fichier))
    monkeypatch.setenv("SESSION_ABSOLUTE_MAX_AGE_SECONDS", str(duree_absolue))
    perte = time.time() - 2 * 3600
    (tmp_path / "revoquees.json.perte").write_text(json.dumps(perte), encoding="utf-8")
    registre = dependencies.get_registre_revocations()
    assert registre.anterieure_a_une_perte(perte - 60) is encore_refusee


def test_revocation_sans_ecriture_possible_reste_en_memoire(tmp_path, caplog):
    """Système de fichiers en lecture seule (pas de volume /app/data) : la
    déconnexion révoque quand même, en mémoire ; un seul avertissement."""
    from app.core.revocation import RegistreRevocations

    bloquant = tmp_path / "fichier"
    bloquant.write_text("", encoding="utf-8")
    registre = RegistreRevocations(bloquant / "sous" / "revoquees.json",
                                   horloge=lambda: 0.0)
    with caplog.at_level(logging.WARNING, logger="app.core.revocation"):
        registre.revoquer("a", 100)
        registre.revoquer("b", 100)
    assert registre.est_revoquee("a") and registre.est_revoquee("b")
    assert len([r for r in caplog.records if r.name == "app.core.revocation"]) == 1


def test_revocation_memoire_seule_si_chemin_vide(tmp_path, monkeypatch):
    from app.core.revocation import RegistreRevocations

    monkeypatch.chdir(tmp_path)
    registre = RegistreRevocations("", horloge=lambda: 0.0)
    registre.revoquer("a", 100)
    assert registre.est_revoquee("a")
    assert list(tmp_path.iterdir()) == []


def test_revocation_memoire_bornee(tmp_path):
    from app.core.revocation import RegistreRevocations

    registre = RegistreRevocations(tmp_path / "r.json", horloge=lambda: 0.0, max_entrees=5)
    for i in range(20):
        registre.revoquer(f"sid-{i}", 100 + i)
    assert registre.nombre() == 5
    assert registre.est_revoquee("sid-19") and not registre.est_revoquee("sid-0")
    registre.revoquer("x" * 65, 1000)  # sid démesuré (cookie forgé) : ignoré
    assert registre.nombre() == 5


def test_open_user_session_pose_un_identifiant_aleatoire():
    a, b = _req(), _req()
    open_user_session(a, "a@exemple.fr")
    open_user_session(b, "a@exemple.fr")
    assert a.session["sid"] != b.session["sid"]
    assert len(a.session["sid"]) >= 16
