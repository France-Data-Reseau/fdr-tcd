# 06. Arborescence et rôle des fichiers

> Régénéré le 25/11/2026 à partir des fichiers versionnés (version FNCCR : SSO seul
> mode de connexion). L'application respecte une stricte séparation des
> responsabilités : présentation (routes, templates), logique métier (services), accès
> aux données (repositories, seule couche qui connaît Grist).

## À la racine du projet

| Fichier | Rôle |
|---|---|
| `README.md` | Présentation, installation, vérification, **index de la documentation** |
| `AGENTS.md` | Règles absolues et invariants du projet, à lire par toute personne qui modifie le code |
| `CHANGELOG.md` | Nouveautés et modifications de la version, par rapport au dépôt de référence |
| `MAINTENANCE.md` | Mono-worker, dettes assumées, schéma Grist, sauvegardes, intégration d'un utilisateur, usages par projet |
| `SETUP_GRIST.md` | Compte de service Grist, partage du document, rotation de la clé Grist et de `SECRET_KEY` |
| `COLONNES_A_SUPPRIMER_GRIST.md` | Inventaire des colonnes Grist devenues inutiles (aucune suppression : PROD en ajout seulement) |
| `.env.example` | Toutes les variables de l'application et du compose, valeurs par défaut et effet, aucune valeur réelle |
| `pyproject.toml`, `uv.lock`, `.python-version` | Dépendances (uv), réglages de pytest, de la couverture (seuil `fail_under`) et de ruff, version de Python (3.11) |
| `pyrightconfig.json`, `.pre-commit-config.yaml` | Typage statique, contrôles avant commit (ruff, pyright) |
| `Dockerfile`, `.dockerignore` | Image non-root, code en lecture seule, healthcheck sans I/O externe, `ARG GIT_SHA` |
| `docker-compose.yml` | Service `app` (image GHCR, `FDR_APP_TAG`), durcissement (`read_only`, `cap_drop`, `no-new-privileges`, `tmpfs /tmp`) |
| `docker-compose.prod.yml` | Surcharge de production (plateforme FNCCR) : `ENVIRONMENT=production`, nginx-proxy (`VIRTUAL_HOST`, `LETSENCRYPT_HOST`, réseau `lb_web`), `FORWARDED_ALLOW_IPS` obligatoire, `pids_limit`, limites de ressources |
| `docker-compose.dev.yml` | Développement local : build, port 8001, rechargement à chaud, Keycloak local |
| `fdr-realm.DEV-ONLY.json` | Realm Keycloak de **développement uniquement** (client public `tcd`, compte de test aux identifiants publics et temporaires) |
| `Makefile` | Raccourcis compose (`make up`, `make logs`, `make sso-check`, `ENV=prod`) |
| `.github/workflows/ci.yml` | CI à chaque push et pull request : ruff, pyright, pytest avec seuil de couverture, `node --test` ; audit des dépendances (`pip-audit`) ; publication de l'image après succès des contrôles (`04_TESTS.md`) |
| `.github/workflows/docker-release.yml` | Workflow réutilisable appelé par `ci.yml` (`main` ou étiquette `v*`) : image multi-architecture dans GHCR (`staging`, `latest`, semver, `sha`) |
| `.gitattributes`, `.gitignore` | Fins de ligne LF ; `.env`, `data/`, exports, rapports de couverture et matériel de travail jamais versionnés |

## `docs_architecture/`

| Fichier | Contenu |
|---|---|
| `00_SYNTHESE.md` | Synthèse de la proposition d'architecture (historique, juin 2026) |
| `01_ARCHITECTURE.md` | Couches, choix techniques, **table des routes réelles** |
| `02_AUTHENTIFICATION.md` | SSO OIDC (seul mode de connexion), validation de l'id_token, invariants de sécurité des sessions |
| `03_SECURITE.md` | Plan anti-exfiltration, droits, checklist de sécurité |
| `04_TESTS.md` | Outillage et **inventaire réel des tests** |
| `05_DEPLOIEMENT.md` | Déploiement de la plateforme FNCCR (image GHCR, nginx-proxy), image Docker, exploitation courante |
| `06_ARBORESCENCE.md` | Ce fichier |
| `07_STRATEGIE_AUTH.md` | Pipeline d'authentification invariant et règles d'évolution |
| `09_RENOMMAGE_COLONNES_GRIST.md` | Renommage des colonnes Grist (historique, appliqué) |
| `CHECKLIST_PASSATION_FNCCR.md` | Tout ce qui reste à faire avant de livrer à la FNCCR |
| `ECARTS_UX_V1_V2.md` | Registre des écarts d'interface validés par Victor, et propositions en attente |

## `app/` — cœur de l'application

### Fichiers centraux

- **`main.py`** : application FastAPI (sans `/docs` ni OpenAPI), journalisation,
  middlewares, routers, gestionnaires d'erreurs sobres (403, 404, 413, 422, 429, 500,
  503 Grist), vérification du schéma Grist en tâche de fond (démarrage puis toutes les
  6 h).
- **`dependencies.py`** : fabriques singletons des repositories et services (construites
  une seule fois), contrôle d'accès (`require_auth`, `require_editor`, `require_admin`,
  `require_collectivite_ownership`, `require_projet_ownership`), validité de session
  (durée absolue, révocation à la déconnexion).

### `app/api/` — routes (aucune logique métier)

| Module | Routes |
|---|---|
| `menu.py` | `/` (tuiles selon le rôle, pastille « En attente »), `/health` (GET, HEAD) |
| `auth.py` | `/login` (GET, bouton SSO seul), `/auth/sso` et `/auth/callback` (limités par IP), `/inscription` (404 si fermée), `/acces-refuse`, `/demande-modification`, `/logout` (POST) |
| `admin.py` | `/admin`, `/admin/utilisateur/{user_id}` |
| `completion.py` | `/contribution` (Éditeur redirigé sur sa collectivité) |
| `collectivites.py` | `/collectivite/nouveau`, `/collectivite/{record_id}` |
| `projets.py` | `/projet/nouveau`, `/projet/{record_id}` |
| `sous_objets.py` | `/projet/{id}/cas-usage/nouveau`, `/projet/{id}/usage/{cas_id}` (et `/retirer`), `/projet/{id}/partenaire/nouveau`, `/projet/{id}/programme/nouveau`, `/projet/{id}/document/nouveau` |
| `restitution.py` | `/cartographie`, `/api/cartographie/donnees` |

### `app/services/` — logique métier

| Module | Rôle |
|---|---|
| `types.py` | Modèles Pydantic des formulaires, droits attribuables (réexport des constantes) |
| `auth_service.py` | Inscription « En attente » (si ouverte), demande de modification (Lecteur → Extention) |
| `oidc_service.py` | Flux OIDC Authorization Code + PKCE, nonce obligatoire, email vérifié ; validation de l'id_token (PyJWT : JWKS par `kid`, algorithmes asymétriques, rotation des clés) |
| `admin_service.py` | Tri des utilisateurs, changement de droits, garde-fous, audit `DROITS_MODIFIES` |
| `collectivite_service.py` | Fiche collectivité : choix, projets liés, géocodage à l'écriture |
| `projet_service.py` | Fiche projet, sous-objets, usages par projet (liaison, valeurs initiales, retrait), références existantes |
| `restitution_service.py` | Payload de la carte : 9 tables lues en parallèle, valeurs compilées, aucun contact |
| `geo_service.py` | Résolution géographique héritée de la v1, référentiels lus dans Grist |
| `geocode_client.py` | Client api-adresse.data.gouv.fr borné (3 s, 5 appels simultanés, cache) |

### `app/repositories/` — accès aux données Grist

| Module | Rôle |
|---|---|
| `base.py` | CRUD générique, helpers `ref_ids` / `to_reflist` / `extract_values` / `first_value`, `GristError`, batching PATCH, verrous d'écriture par table, invalidation du cache, mode dégradé |
| `cache.py` | Cache TTL des tables, lecture unique par table, générations, copie de secours |
| `grist_session.py` | Client pygrister partagé : délais, relances bornées, pool borné, client thread-safe ; seul endroit où vivent la clé API et l'URL Grist |
| `types.py` | Noms des 13 tables, TypedDicts des records, droits, ordre des avancements |
| `utilisateur_repository.py` | Recherche par email, normalisation des droits à la lecture |
| `collectivite_repository.py`, `projet_repository.py` | Collectivités, projets |
| `usage_projet_repository.py` | `BDD_UsagesProjets` : lecture tolérante, lectures fraîches filtrées |
| `cas_usage_repository.py` | Cas d'usage par thème, liaison et déliaison multi-projets |
| `partenaire_repository.py`, `programme_repository.py`, `document_repository.py` | Sous-objets des projets |
| `reference_repository.py` | Référentiels (connectivités, départements, régions, contrats, solutions) et choix `widgetOptions` |
| `solution_repository.py` | Création de solutions depuis le formulaire d'usage |

### `app/core/` — socle

| Module | Rôle |
|---|---|
| `config.py` | Réglages (`.env`) ; refus de démarrer en production sans `SECRET_KEY` de 32 caractères, SSO configuré (`OIDC_ISSUER`, `OIDC_CLIENT_ID`), variables Grist non vides et `APP_PUBLIC_URL` en https hors localhost |
| `security.py` | En-têtes (CSP…), politique de cache, CSRF, session (identité seule), limitation de débit, comparaison de jetons |
| `middlewares.py` | Limite de taille des corps (413), journal d'audit des écritures, durée des appels `/api/*` |
| `audit.py` | Journal d'audit (logger `audit`), empreinte des emails, jamais d'email en clair |
| `revocation.py` | Registre des sessions révoquées à la déconnexion et à la reconnexion (mémoire, recopié sous `/app/data` ; fichier illisible : mis de côté, échec fermé, perte notée pour les redémarrages suivants) |
| `journaux.py` | Filtres de journalisation : masquage du DOC_ID et de l'URL Grist, `/health` retiré du journal d'accès, query string masquée dans ce journal ; requêtes sortantes de httpx (IdP, géocodage) hors du journal (niveau WARNING) |
| `statiques.py` | Version `?v=` des fichiers statiques et `Cache-Control` |
| `templating.py` | Environnement Jinja2 (autoescape) et contexte commun |
| `flash.py` | Messages flash en session |
| `emojis.py` | Emoji d'un cas d'usage (colonne Grist, table de référence, thème) |

## `templates/`

Vues Jinja2 reprises de la v1 (`base`, `login`, `inscription`, `acces_refuse`, `menu`,
`admin`, `accueil`, `collectivite`, `projet_form`, `cas_usage`, `partenaire`,
`programme`, `document`, `restitution`, `erreur`) et formulaire d'usage ajouté en V2
(`usage.html`). Écarts d'interface : `ECARTS_UX_V1_V2.md`.

## `static/`

- `style.css` : feuille de style v1 (avec les écarts validés) ;
- `js/` : scripts externalisés (CSP) — `app.js` (commun, saisie protégée),
  `restitution.js` (carte), `securite_html.js` (fonctions pures `esc`, `escAttr`,
  `urlSure`) et `filtres_restitution.js` (filtres de la carte, fonctions pures), chargés
  avant `restitution.js` ; `accueil.js` (recherche), `cas_usage.js` (filtre par thème),
  `usage.js` (curseur d'avancement) ;
- `vendor/leaflet/` : Leaflet 1.9.4 auto-hébergé ;
- `fonts/inter/` : police Inter auto-hébergée (licence OFL) ;
- `logo.jpg`, `logo_fdr.jpg` : logos FNCCR et France Data Réseau.

## `scripts/`

Outils d'administration (hors serveur web), lancés dans le conteneur par
`python -m scripts.<nom>` :

| Script | Rôle |
|---|---|
| `check_grist_schema.py` | Contrôle (lecture seule) des tables et colonnes de `SCHEMA_ATTENDU` ; code retour 1 si divergence |
| `export_grist.py` | Sauvegarde datée : `.grist` complet + un `.xlsx` par table (`MAINTENANCE.md` §D) |
| `migration_usages_projets.py` | Migration additive `BDD_UsagesProjets` et colonnes compilées ; à blanc par défaut, `--appliquer` exige `--sauvegarde` |
| `emojis_cas_usages.py` | Colonne additive `emoji` de `BDD_CasUsages` (cellules vides seulement) |
| `extract_colonnes.py` | Extraction (lecture seule) des colonnes, types et formules |
| `check_sso_keycloak.py` | Contrôle du flux de redirection SSO contre le Keycloak local |
| `deploiement.ps1`, `deploiement.sh` | Scripts d'une instance de travail, repris tels quels du dépôt de référence ; la plateforme FNCCR se déploie par l'image GHCR (`05_DEPLOIEMENT.md`) |

## `tests/`

- `conftest.py` : double de Grist (`FakeGristApi`), jeux de données synthétiques,
  hermétisme vis-à-vis du `.env`, réinitialisation des singletons, géocodage hors ligne ;
- `idp_simule.py` : fournisseur d'identité OpenID Connect simulé (découverte, JWKS,
  autorisation, échange du code avec PKCE, id_token RS256, rotation des clés, réponses
  falsifiées ou hors contrat), servi en mémoire au service OIDC réel ;
- `unit/` et `api/` (pytest), `js/` (`node:test`, fonctions pures du front) : inventaire
  détaillé dans [`04_TESTS.md`](04_TESTS.md).

## Hors dépôt

Le matériel de travail d'origine (`KIT_REBUILD_V2/` : `.grist` d'origine,
`SCHEMA_GRIST.md`, captures de l'interface v1 ; dossier `revues/`) est exclu par
`.gitignore` : il peut contenir des données réelles. Les documents cités par les textes
historiques et absents du dépôt (`PASSATION.md`, `REPRISE.md`,
`COORDINATION_V1_RENOMMAGE.md`) sont signalés « hors dépôt » dans le `README.md`.
