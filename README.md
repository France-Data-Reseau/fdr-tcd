# FNCCR · France Data Réseau — Cartographie Collaborative des projets Territoires Connectés et Durables (TCD)

Application web de saisie et de restitution cartographique des projets
« Territoires Connectés Durables ». Reconstruction propre de la v1, à
iso-fonctionnalités et iso-UX/UI (écarts validés par Victor :
[`ECARTS_UX_V1_V2.md`](docs_architecture/ECARTS_UX_V1_V2.md)). La base de données est
un document **Grist** externe (13 tables `BDD_*`) — aucune base locale.

- Connexion : **SSO OIDC uniquement** (Keycloak de France Data Réseau) ; les droits
  viennent de la table Grist `BDD_Utilisateurs` (liste fermée).
- Règles pour les contributeurs (humains et IA) : [`AGENTS.md`](AGENTS.md) — à lire
  avant toute modification.
- Nouveautés de cette version : [`CHANGELOG.md`](CHANGELOG.md).
- Index complet de la documentation : [ci-dessous](#documentation).

## Stack

Python 3.11 · FastAPI · Jinja2 (server-rendered) · pygrister (API Grist) ·
pydantic-settings · httpx + PyJWT (SSO OIDC) · uv · ruff · pyright · pytest (+ pytest-cov) · Node (`node:test`,
tests JavaScript du front).

## Installation locale

```bash
# 1. Dépendances (uv crée le venv et installe Python 3.11 si besoin)
uv sync

# 2. Configuration
cp .env.example .env   # puis remplir GRIST_API_KEY, GRIST_DOC_ID, GRIST_SERVER_URL
                       # (document DEV/staging, jamais la PROD — voir SETUP_GRIST.md)

# 3. Lancer
uv run uvicorn app.main:app --reload
# → http://localhost:8000 (vivacité : GET /health)
```

Sans `OIDC_ISSUER` ni `OIDC_CLIENT_ID`, l'application démarre hors production mais la
page de connexion n'offre aucun moyen de se connecter : pour se connecter en local,
utiliser le SSO de développement ci-dessous. En production, ces deux variables sont
obligatoires (refus de démarrer sinon).

Toutes les variables, leur valeur par défaut et leur effet : [`.env.example`](.env.example).

## Vérification

```bash
uv run ruff check app tests scripts   # lint
uv run pyright                        # typage statique
uv run pytest --cov                   # tests (Grist simulé, aucune donnée réelle) et seuil de couverture
node --test tests/js/*.test.mjs       # tests JavaScript (Node requis)
```

Rien ne part en déploiement sans cette séquence au vert : la CI la rejoue à chaque push
et ne publie l'image qu'après son succès (détail :
[`04_TESTS.md`](docs_architecture/04_TESTS.md)).

## SSO de développement (Keycloak local)

`docker-compose.dev.yml` démarre l'application (build local, port 8001, rechargement à
chaud) et un Keycloak de développement (port 8080) qui importe au démarrage le realm
[fdr-realm.DEV-ONLY.json](fdr-realm.DEV-ONLY.json) (monté sous le nom
`fdr-realm.json`) — **développement local uniquement, à ne jamais importer sur un
Keycloak partagé ou de production**. Ce realm `fdr` contient :
- client OIDC public `tcd` (PKCE, sans secret), redirect URI autorisées
  `http://localhost:8000/*` et `http://localhost:8001/*` ;
- utilisateur de test `testuser` / `test123` (sans droit d'administration du realm ;
  mot de passe temporaire : Keycloak demande d'en choisir un nouveau à la première
  connexion), email `test@collectivite.fr`.

1. Préparer le **document Grist de développement** (DEV/staging, jamais la PROD) :
   y créer la ligne `BDD_Utilisateurs` de `test@collectivite.fr`, avec les droits
   `Administrateur` (liste fermée : sans cette ligne, la connexion revient sur `/login`).

2. Configurer le `.env` local (valeurs de dev) :

```env
APP_PUBLIC_URL=http://localhost:8001
OIDC_ISSUER=http://keycloak.localhost:8080/realms/fdr
OIDC_CLIENT_ID=tcd
OIDC_CLIENT_SECRET=
GRIST_DOC_ID=<document de développement>
```

- `APP_PUBLIC_URL` doit figurer dans les `redirectUris` du realm (`localhost:8000` ou
  `localhost:8001`), sinon Keycloak refuse la redirection ;
- `OIDC_ISSUER` est l'émetteur que Keycloak inscrit dans ses jetons
  (`KC_HOSTNAME=http://keycloak.localhost:8080` dans `docker-compose.dev.yml`) ; le
  conteneur de l'application le joint grâce à `extra_hosts` ;
- le client `tcd` est public (PKCE) : pas de secret ;
- la portée `email` du realm émet `email` et `email_verified` dans l'id_token :
  l'application refuse un email non marqué vérifié (`OIDC_REQUIRE_EMAIL_VERIFIED`, vrai
  par défaut).

3. Démarrer les services de dev (application sur le port 8001, Keycloak sur 8080) :

```bash
make up          # = docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

4. Vérifier le flux de redirection SSO (le script interroge Keycloak sur
   `localhost:8080` et l'application sur `localhost:8001`) :

```bash
uv run python -m scripts.check_sso_keycloak      # ou : make sso-check
# options : --app-url http://localhost:8001 --issuer http://localhost:8080/realms/fdr
#           --oidc-issuer http://keycloak.localhost:8080/realms/fdr --client-id tcd
```

   Sans compte ni mot de passe (il ne remplit pas le formulaire de Keycloak), le script
   vérifie que la découverte OIDC répond et que son émetteur est bien `OIDC_ISSUER`
   (`--oidc-issuer`), que `/login` affiche le bouton SSO, que `/auth/sso` redirige vers
   le point d'autorisation avec `redirect_uri` = `<--app-url>/auth/callback`, PKCE
   S256, `state` et `nonce`, et que Keycloak accepte cette demande (page de connexion,
   pas de page d'erreur « redirect_uri »). Code retour 1 et message en cas d'écart.

5. Test manuel de bout en bout :
- ouvrir http://localhost:8001/login
- cliquer sur « Se connecter avec France Data Réseau »
- se connecter sur Keycloak avec `testuser` / `test123`, puis choisir le nouveau
  mot de passe demandé
- vérifier le retour sur `/auth/callback` et l'ouverture de session (menu applicatif) ;
- avec un email absent de `BDD_Utilisateurs`, la connexion revient sur `/login` avec le
  message « Votre compte n'est pas encore autorisé sur la plateforme ».

Ajouter un utilisateur (ligne `BDD_Utilisateurs`) : [`MAINTENANCE.md`](MAINTENANCE.md) §E.
Détail du flux et des contrôles de l'id_token :
[`02_AUTHENTIFICATION.md`](docs_architecture/02_AUTHENTIFICATION.md).

## Structure

```
app/
├── main.py            # app FastAPI (fin) : middlewares + routers + handlers + lifespan
├── dependencies.py    # fabriques singletons + dépendances d'accès
├── core/              # config (.env), sécurité, middlewares, journaux, statiques, templating
├── api/               # routes (fines) — un module par domaine
├── repositories/      # accès Grist : un repository par table, cache TTL,
│                      # erreurs sobres ; les idiomes Grist ne sortent pas d'ici
└── services/          # logique métier
templates/  static/    # UI v1 reprise (écarts validés : ECARTS_UX_V1_V2.md)
scripts/               # check_grist_schema, export_grist, migration_usages_projets,
                       # emojis_cas_usages, extract_colonnes, check_sso_keycloak,
                       # deploiement.ps1/.sh
tests/                 # unit/ + api/ (sécurité : matrices CSRF, IDOR, rôles ; garde-fous
                       # CSP et étanchéité des couches) + js/ (node:test)
```

Détail fichier par fichier : [`06_ARBORESCENCE.md`](docs_architecture/06_ARBORESCENCE.md).

## Limites assumées (lire avant de « moderniser »)

- **Mono-worker** : cache mémoire, verrous d'écriture par table et limitation de débit
  supposent un seul process uvicorn. Passer à N workers exige un magasin partagé
  (Redis) pour ces mécanismes.
- **Grist sans transactions** : les écritures multi-tables ne sont pas
  atomiques (ordre d'écriture pensé pour minimiser les états incohérents).
- **Grist PROD en ajout seulement** : aucune suppression de données ni de colonnes
  ([`COLONNES_A_SUPPRIMER_GRIST.md`](COLONNES_A_SUPPRIMER_GRIST.md)).
- **Aucun envoi d'email** : ni notification, ni lien de connexion.

## Déploiement

La CI GitHub Actions publie l'image multi-architecture dans GHCR après le succès des
contrôles (`staging` pour `main`, `latest` et semver pour les étiquettes `v*`). La
plateforme FNCCR la lance avec `docker-compose.yml` + `docker-compose.prod.yml`,
derrière nginx-proxy (`VIRTUAL_HOST`, `LETSENCRYPT_HOST`, `FORWARDED_ALLOW_IPS` = IP de
nginx-proxy, volume `/app/data`, mono-worker) :
[`05_DEPLOIEMENT.md`](docs_architecture/05_DEPLOIEMENT.md) et
[`CHECKLIST_PASSATION_FNCCR.md`](docs_architecture/CHECKLIST_PASSATION_FNCCR.md).
La v1 (`fdr.revorun.eu`) n'est jamais touchée.

## Documentation

**À jour du code (25/11/2026)**

| Document | Contenu |
|---|---|
| [`AGENTS.md`](AGENTS.md) | Règles absolues, tables, droits, invariants d'architecture |
| [`CHANGELOG.md`](CHANGELOG.md) | Nouveautés et modifications de cette version |
| [`MAINTENANCE.md`](MAINTENANCE.md) | Mono-worker, dettes assumées, schéma Grist, sauvegardes, intégrer un utilisateur, usages par projet |
| [`SETUP_GRIST.md`](SETUP_GRIST.md) | Compte de service Grist, partage du document, rotation de la clé Grist et de `SECRET_KEY` |
| [`COLONNES_A_SUPPRIMER_GRIST.md`](COLONNES_A_SUPPRIMER_GRIST.md) | Colonnes Grist devenues inutiles et prérequis (aucune suppression aujourd'hui) |
| [`.env.example`](.env.example) | Toutes les variables, valeur par défaut et effet |
| [`01_ARCHITECTURE.md`](docs_architecture/01_ARCHITECTURE.md) | Couches, choix techniques, routes réelles |
| [`04_TESTS.md`](docs_architecture/04_TESTS.md) | Outillage et inventaire réel des tests |
| [`06_ARBORESCENCE.md`](docs_architecture/06_ARBORESCENCE.md) | Rôle de chaque fichier |
| [`07_STRATEGIE_AUTH.md`](docs_architecture/07_STRATEGIE_AUTH.md) | Pipeline d'authentification et règles d'évolution |
| [`CHECKLIST_PASSATION_FNCCR.md`](docs_architecture/CHECKLIST_PASSATION_FNCCR.md) | Tout ce qui reste à faire avant la passation |
| [`ECARTS_UX_V1_V2.md`](docs_architecture/ECARTS_UX_V1_V2.md) | Écarts d'interface validés et propositions en attente |

**Historiques (conception de juin 2026, bandeau en tête, corrigés sur les points devenus faux)**

| Document | Contenu |
|---|---|
| [`00_SYNTHESE.md`](docs_architecture/00_SYNTHESE.md) | Synthèse de la proposition d'architecture et décisions d'origine |
| [`02_AUTHENTIFICATION.md`](docs_architecture/02_AUTHENTIFICATION.md) | SSO OIDC, seul mode de connexion, et invariants de session (§1 à §6 à jour) |
| [`03_SECURITE.md`](docs_architecture/03_SECURITE.md) | Plan anti-exfiltration, checklist de sécurité |
| [`05_DEPLOIEMENT.md`](docs_architecture/05_DEPLOIEMENT.md) | Déploiement de la plateforme FNCCR (GHCR, nginx-proxy), image Docker, exploitation (réécrit le 25/11/2026) |
| [`09_RENOMMAGE_COLONNES_GRIST.md`](docs_architecture/09_RENOMMAGE_COLONNES_GRIST.md) | Renommage des colonnes Grist (appliqué) |

**Hors dépôt** (cités par les documents historiques, non versionnés)

- `KIT_REBUILD_V2/` (dont `SCHEMA_GRIST.md` et `reference_ui/`) et `revues/` : matériel
  de travail exclu par `.gitignore`, susceptible de contenir des données réelles. Le
  schéma de référence est désormais `SCHEMA_ATTENDU` (`scripts/check_grist_schema.py`).
- `PASSATION.md`, `REPRISE.md`, `COORDINATION_V1_RENOMMAGE.md` : copies de travail
  non versionnées, non relues.
- Guides utilisateur et administrateur, documents `10` à `13` (dont la mise en
  production) : seulement sur la branche `origin/consolidation-sso`, à relire avant
  report.
