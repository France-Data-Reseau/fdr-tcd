"""Vérification du flux SSO local (Keycloak de développement).

Prérequis : application et Keycloak démarrés (``make up``), realm
``fdr-realm.DEV-ONLY.json`` importé, ``.env`` de développement (README, « SSO
de développement »). Le script ne remplit pas le formulaire de Keycloak ; sans
compte ni mot de passe, il vérifie :

1. la découverte OIDC répond, et son émetteur (``issuer``) est celui que
   l'application attend (``--oidc-issuer`` = OIDC_ISSUER du ``.env``) : sinon
   TOUS les id_token seraient refusés (émetteur différent) ;
2. la découverte annonce la signature RS256 ;
3. ``/login`` affiche le bouton SSO ;
4. ``/auth/sso`` redirige vers le point d'autorisation annoncé, avec
   ``client_id``, ``redirect_uri`` = ``<app>/auth/callback``,
   ``response_type=code``, PKCE S256, ``state`` et ``nonce`` ;
5. Keycloak accepte cette demande (client et redirect URI déclarés dans le
   realm) : il répond par sa page de connexion, pas par une page d'erreur.

Code retour : 0 si tout est conforme, 1 sinon.

Usage : ``uv run python -m scripts.check_sso_keycloak`` (ou ``make sso-check``)
"""

from __future__ import annotations

import argparse
import sys
from urllib.parse import parse_qs, urlsplit

import httpx


def _sans_barre(url: str) -> str:
    return url.strip().rstrip("/")


def verifier(
    client: httpx.Client,
    app_url: str,
    issuer: str,
    oidc_issuer: str,
    client_id: str,
) -> list[str]:
    """Contrôles 1 à 5 ; rend la liste des écarts (vide si tout est conforme).

    ``issuer`` : adresse où joindre Keycloak depuis ce poste ;
    ``oidc_issuer`` : émetteur attendu par l'application (OIDC_ISSUER)."""
    app_url, issuer, oidc_issuer = map(_sans_barre, (app_url, issuer, oidc_issuer))

    decouverte = client.get(f"{issuer}/.well-known/openid-configuration")
    if decouverte.status_code != 200:
        return [f"découverte OIDC : statut {decouverte.status_code}"]
    donnees = decouverte.json()
    if not isinstance(donnees, dict):
        return ["découverte OIDC : réponse inattendue"]
    point_autorisation = str(donnees.get("authorization_endpoint") or "")
    if not point_autorisation:
        return ["découverte OIDC : authorization_endpoint absent"]
    print("OK : découverte OIDC joignable")

    ecarts: list[str] = []
    annonce = _sans_barre(str(donnees.get("issuer") or ""))
    if annonce != oidc_issuer:
        ecarts.append(
            f"émetteur annoncé « {annonce} » différent de OIDC_ISSUER « {oidc_issuer} » "
            "(tous les id_token seraient refusés)"
        )
    else:
        print(f"OK : émetteur {annonce} = OIDC_ISSUER")
    if "RS256" not in (donnees.get("id_token_signing_alg_values_supported") or []):
        ecarts.append("découverte : signature RS256 non annoncée")

    login = client.get(f"{app_url}/login")
    if login.status_code != 200 or 'href="/auth/sso"' not in login.text:
        return [*ecarts, f"/login : bouton SSO absent (statut {login.status_code})"]
    print("OK : /login affiche le bouton SSO")

    redirection = client.get(f"{app_url}/auth/sso")
    location = redirection.headers.get("location", "")
    if redirection.status_code != 303 or not location:
        return [*ecarts, f"/auth/sso : statut {redirection.status_code}, redirection attendue"]
    cible = urlsplit(location)
    if f"{cible.scheme}://{cible.netloc}{cible.path}" != point_autorisation:
        return [*ecarts, f"/auth/sso redirige vers {cible.netloc}{cible.path}, "
                         f"attendu {point_autorisation}"]
    params = {k: v[0] for k, v in parse_qs(cible.query).items()}
    attendus = {
        "client_id": client_id,
        "redirect_uri": f"{app_url}/auth/callback",
        "response_type": "code",
        "code_challenge_method": "S256",
    }
    ecarts_demande = [
        f"/auth/sso : {nom} = « {params.get(nom, '')} », attendu « {valeur} »"
        + (" (APP_PUBLIC_URL ?)" if nom == "redirect_uri" else "")
        for nom, valeur in attendus.items() if params.get(nom) != valeur
    ] + [
        f"/auth/sso : paramètre {nom} absent"
        for nom in ("state", "nonce", "code_challenge") if not params.get(nom)
    ]
    if ecarts_demande:
        ecarts.extend(ecarts_demande)
    else:
        print(f"OK : /auth/sso redirige vers {cible.netloc}{cible.path} (PKCE S256, state, nonce)")

    # La demande telle que le navigateur la présenterait, envoyée à l'adresse
    # joignable depuis ce poste (Keycloak répond quel que soit l'hôte demandé)
    joignable = urlsplit(issuer)
    demande = cible._replace(scheme=joignable.scheme, netloc=joignable.netloc).geturl()
    page = client.get(demande)
    if page.status_code != 200 or "<form" not in page.text:
        ecarts.append(
            f"Keycloak refuse la demande d'autorisation (statut {page.status_code}) : "
            "client ou redirect URI non déclarés dans le realm (redirectUris) ?"
        )
    else:
        print("OK : Keycloak accepte la demande (page de connexion affichée)")
    return ecarts


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Vérification du flux SSO local (Keycloak de développement)."
    )
    # Même hôte que APP_PUBLIC_URL (redirectUris du realm fdr-realm.DEV-ONLY.json)
    parser.add_argument("--app-url", default="http://localhost:8001")
    # Adresse de Keycloak depuis ce poste
    parser.add_argument("--issuer", default="http://localhost:8080/realms/fdr")
    # Émetteur inscrit dans les jetons, = OIDC_ISSUER du .env (KC_HOSTNAME)
    parser.add_argument("--oidc-issuer", default="http://keycloak.localhost:8080/realms/fdr")
    parser.add_argument("--client-id", default="tcd")
    args = parser.parse_args()

    try:
        with httpx.Client(timeout=10.0, follow_redirects=False) as client:
            ecarts = verifier(client, args.app_url, args.issuer, args.oidc_issuer,
                              args.client_id)
    except (httpx.HTTPError, ValueError) as exc:
        print(f"ERREUR : réseau ou réponse illisible ({type(exc).__name__})")
        return 1
    for ecart in ecarts:
        print(f"ERREUR : {ecart}")
    if ecarts:
        return 1
    print("Étape manuelle suivante : se connecter sur Keycloak (testuser) et vérifier "
          "l'ouverture de session.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
