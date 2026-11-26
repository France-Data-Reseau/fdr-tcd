# 07. Strategie d'authentification

> Mise a jour : 2026-06-13, complétée le 25/11/2026 (SSO seul mode de connexion,
> durcissements de session).
> Document de pilotage pour maintenir l'authentification dans sa forme actuelle
> et encadrer une evolution future sans regression.

## 1. Etat courant

- Mode unique actif : SSO OIDC (Keycloak de France Data Réseau).
- Flux : Authorization Code + PKCE S256, nonce obligatoire.
- Aucun mode secondaire exposé aux utilisateurs : pas de formulaire d'identifiants ni
  de `POST /login`, aucun lien de connexion envoyé par email. Les secrets de connexion
  des utilisateurs sont gérés par l'IdP, jamais par l'application.
- Pas d'interrupteur de mode : le SSO est actif dès que `OIDC_ISSUER` et
  `OIDC_CLIENT_ID` sont renseignés, et ces deux variables sont obligatoires en
  production (refus de démarrer sinon).

## 2. Pipeline applicatif invariant

Quel que soit le mecanisme d'identite externe, l'application applique toujours le meme pipeline :

1. Recuperer un email verifie depuis l'IdP.
2. Mapper cet email sur BDD_Utilisateurs.
3. Ouvrir une session applicative (identite seulement).
4. Re-resoudre le role a chaque requete cote serveur.
5. Appliquer les controles d'acces (dont ownership).

Invariants :

- BDD_Utilisateurs est l'unique referentiel des roles.
- L'email est la cle de correspondance.
- Les valeurs de droits restent en francais (dont Extention).

## 3. Activation et configuration

Le SSO est operationnel quand ces variables sont coherentes :

- APP_PUBLIC_URL
- OIDC_ISSUER
- OIDC_CLIENT_ID
- OIDC_CLIENT_SECRET (optionnel si client public)

La configuration client IdP doit inclure la callback de l'application
(`<APP_PUBLIC_URL>/auth/callback`). `OIDC_ISSUER` est l'émetteur exact inscrit dans les
jetons (`iss`, comparaison stricte). Contrôle rapide d'un Keycloak local :
`scripts/check_sso_keycloak.py` (voir le `README.md`).

## 4. Garde-fous de securite

- PKCE S256 obligatoire.
- state/nonce verifies.
- Validation stricte de l'id_token (détail du contrôle : `02_AUTHENTIFICATION.md` §3).
- Refus des emails non verifies.
- Messages d'erreur non verbeux.
- En cas d'echec au demarrage du flux SSO : redirection login sans 500.
- Limite de débit par IP sur `/auth/sso` et `/auth/callback` (20/min, IPv6 par préfixe
  /64) ; IP réelle du client transmise par nginx-proxy (`FORWARDED_ALLOW_IPS`).
- Session : durée absolue (12 h par défaut), révocation à la déconnexion (registre sous
  `/app/data`), déconnexion en POST avec jeton CSRF et `Clear-Site-Data: "cache"`.

## 5. Evolution future (si demandee)

Si un second mode devait etre reintroduit, il doit respecter ces regles :

1. Produire uniquement un email verifie.
2. Reutiliser le meme pipeline de mapping et session.
3. Ne pas contourner les dependances d'acces serveur.
4. Conserver les tests de securite (CSRF, acces, ownership, rate limiting).
5. Ne pas introduire de secret en dur.

## 6. Checklist de non-regression

- Lint/typing/tests passent.
- Le callback OIDC couvre succes + echec.
- Le mode client public sans secret est teste.
- Les routes legacy d'auth ne reapparaissent pas (`POST /login` répond 405, aucun
  champ d'identifiants sur `/login` : `test_aucune_route_de_connexion_locale`).
