# Architecture technique

> **Document de conception historique (juin 2026), corrigé le 25/11/2026 — l'état
> réel des fichiers est décrit dans [`06_ARBORESCENCE.md`](06_ARBORESCENCE.md), les
> invariants dans [`AGENTS.md`](../AGENTS.md).** Les sections ci-dessous ont été
> remises en accord avec le code (performance, cache, routes, livraison) ; la liste
> de fichiers prévue en juin est remplacée par la table des routes réelles (§3).

> Révisé suite aux revues du 2026-06-12 (dossier `revues/`, hors dépôt) : ownership
> étendu aux lectures (B2), contrainte mono-worker explicitée (D6), règles
> d'étanchéité des couches.

## 1. Vue d'ensemble — couches

Architecture en couches, à étanchéité stricte :

```
Routes (fines, app/api/) → Services (logique métier) → Repositories (1 par table Grist, pygrister)
Schemas Pydantic (validation formulaires, services/types.py) | Core (config, sécurité, templates)
```

- **Routes** (`app/api/`) : extraction du formulaire → modèle Pydantic → appel service →
  redirect 303 + flash. Zéro logique métier. Fonctions `def` synchrones (threadpool FastAPI)
  — exceptions : l'API de la carte (`/api/cartographie/donnees`), `/health` et le flux
  OIDC sont `async def`.
- **Services** (`app/services/`) : règles métier — agrégation de la carte, liaisons RefList,
  usages par projet, workflow de validation des comptes, géo-résolution, OIDC (seul mode
  de connexion).
- **Repositories** (`app/repositories/`) : un par table `BDD_*`, pattern repository classique —
  `Protocol` + implémentation `Grist*Repository(BaseGristRepository)`, retours
  `(status, data)` vérifiés, TypedDicts dans `types.py`. Seule couche qui connaît les noms de
  colonnes Grist.
- **Core** (`app/core/`) : config pydantic-settings, sécurité (CSRF, en-têtes, sessions,
  limitation de débit), middlewares (taille des corps, journal d'audit, durées),
  journaux (masquage Grist), fichiers statiques versionnés, flash, environnement Jinja2.
- **Injection** (`app/dependencies.py`) : fabriques singletons `get_*_repository()` /
  `get_*_service()` + dépendances d'accès (`require_auth` / `require_editor` /
  `require_admin` / `require_collectivite_ownership` / `require_projet_ownership`).

**Règles d'étanchéité et invariants** (inscrits dans `AGENTS.md`) :
1. Les idiomes pygrister/Grist — tuples `(status, data)`, listes `['L', id…]` — ne remontent
   **jamais** au-dessus des repositories. Les helpers `ref_ids`, `to_reflist`,
   `extract_values`, `first_value` de `repositories/base.py` sont la seule porte autorisée.
2. L'**invalidation du cache vit dans les méthodes d'écriture de `repositories/base.py`**,
   pas dans les services — sinon chaque nouveau POST est une occasion de l'oublier.
3. **Grist n'a pas de transactions** : une création multi-tables (projet + liaisons) peut
   échouer à mi-chemin. Les services écrivent dans un ordre qui minimise les états
   incohérents et journalisent l'état atteint en cas d'échec partiel.
4. **Mono-worker = invariant** (D6) : cache mémoire, verrous d'écriture par table et
   compteurs de limitation de débit reposent sur « 1 process ». `CMD` uvicorn sans
   `--workers`.
5. Contrôle de périmètre (anti-IDOR) sur les routes paramétrées de contribution **en
   lecture (GET) comme en écriture (POST)** pour les Éditeurs (B2) ; hors périmètre → **404**.

## 2. Choix techniques justifiés

| Sujet | Choix | Justification |
|---|---|---|
| Framework | FastAPI + Jinja2 + uvicorn (Python 3.11) | Iso-v1 : templates repris. |
| Client Grist | **pygrister 0.9.x** | Pattern repository éprouvé. Synchrone : compensé (voir Performance). `requests.Session` injectée : délais (connexion 5 s, lecture 10 s jamais relancée, échéance totale par appel de 20 s — `GRIST_TIMEOUT_TOTAL` — qui coupe une réponse livrée au goutte-à-goutte), relances bornées (connexion impossible ; 502/503/504 sur les lectures seulement), pool de 8 connexions avec attente bornée, client thread-safe. |
| SSO OIDC | httpx (découverte, JWKS, échange du code) + **PyJWT** pour l'id_token (`services/oidc_service.py`) | Bibliothèque maintenue, appuyée sur `cryptography`. Contrôle explicite : signature par `kid`, algorithmes asymétriques seulement, `iss`/`aud`/dates, rotation des clés (`02_AUTHENTIFICATION.md` §3). Remplace depuis le 25/11/2026 une bibliothèque OIDC non maintenue dont les dépendances avaient des vulnérabilités sans correctif. |
| Config | pydantic-settings (`core/config.py`) | Tout en `.env`, y compris l'URL Grist. **Refus de démarrer en prod sans `SECRET_KEY` d'au moins 32 caractères, ni sans SSO configuré (`OIDC_ISSUER`, `OIDC_CLIENT_ID`), ni avec une variable Grist vide, ni sans `APP_PUBLIC_URL` en https hors localhost.** Liste complète : `.env.example`. |
| Validation | Pydantic v2, un modèle par formulaire (`services/types.py`) | Types, longueurs max, emails/URLs valides, listes d'IDs entiers. Références inexistantes ignorées à l'écriture. |
| Cache | Cache TTL mémoire **des tables** (5 min, `CACHE_TTL_SECONDS`), choix `widgetOptions` compris. Invalidation ciblée par table après écriture (et tables dont des formules dépendent). Lecture unique par table quand aucune copie fraîche n'existe ; mode dégradé : dernière copie de moins d'une heure servie si Grist est en panne. Une écriture refusée (panne) ne supprime pas cette copie : elle force seulement la relecture ; seule une écriture confirmée l'invalide. **Pas de cache du payload de la carte** : il est recalculé à chaque appel à partir des tables en cache. | La v1 rechargeait TOUT le cache après chaque POST. 1 worker uvicorn → pas besoin de Redis. |
| Performance | Routes sync en threadpool. Carte : **9 tables** lues en parallèle (`asyncio.to_thread` + `gather`) — collectivités, projets, cas d'usage, usages, partenaires, programmes, documents, connectivités, départements — servies par le cache ; index construits à chaque calcul (dictionnaires par id) ; coordonnées lues depuis Grist, géocodage borné (3 s, 5 appels simultanés au plus, cache positif et négatif de 10 min) pour les collectivités sans coordonnées stockées, avec ou sans projet (la mini-carte « Ma Collectivité » se centre sur chacune). Durée de chaque appel `/api/*` journalisée (`DUREE_API`). | Pas de N+1. Échelle réelle (23/11/2026) : 258 collectivités, 155 projets, 375 usages ; payload ≈ 230 Kio (≈ 29 Kio compressé), construit en quelques millisecondes à chaud. Au-delà d'environ 10 fois ce volume, le modèle « tout relire, tout recalculer » plafonne : la piste est de mémoïser le payload avec un ETag, sans toucher aux services. |
| Anti-IDOR | Dépendances centralisées `require_collectivite_ownership` / `require_projet_ownership` sur TOUTE route paramétrée de contribution — **lectures GET comprises** (B2) ; hors périmètre → 404 | Contrôle au cas par cas de la v1 → généralisé. |
| Limitation de débit | slowapi par IP : `GET /auth/sso` et `GET /auth/callback` (20/min, `LIMITE_SSO`), `POST /inscription`, `POST /demande-modification` (5/min), `/api/cartographie/donnees` (30/min). uvicorn `--proxy-headers`, proxies de confiance dans `FORWARDED_ALLOW_IPS` (IP de nginx-proxy, exigée par `docker-compose.prod.yml` ; sinon limites globales ou contournables derrière le proxy). IPv6 regroupée par préfixe /64. | Faiblesse v1 n°1. |
| Lint/typage/tests | ruff + pyright + pre-commit ; CI GitHub Actions : pytest avec seuil de couverture, tests JavaScript `node --test`, audit `pip-audit` ; image publiée seulement après le succès des contrôles ([`04_TESTS.md`](04_TESTS.md)) | Critère d'acceptation. |
| Docker | python:3.11-slim, uv épinglé, non-root, code en lecture seule (seul `/app/data` appartient à l'utilisateur), `HEALTHCHECK` sans I/O externe, `ARG GIT_SHA` exposé par `/health`, CMD mono-worker + `--proxy-headers`. Livraison : la CI publie l'image dans GHCR après le succès des contrôles ; la plateforme FNCCR la tire et la lance derrière nginx-proxy ([`05_DEPLOIEMENT.md`](05_DEPLOIEMENT.md)). | Ce qui tourne = ce qui a été testé ; la version est visible. |
| Géocodage | Logique `geo_resolver` v1 conservée ; départements et régions lus dans `BDD_Departements` / `BDD_Regions` ; coordonnées géocodées **à l'enregistrement** de la fiche collectivité et stockées dans Grist | Échec de géocodage ≠ échec de page. |

**Pièges Grist intégrés** : batching PATCH à champs homogènes avec repli unitaire ;
helpers `ref_ids`/`to_reflist` `['L', id…]` ; champs formule jamais écrits ; extraction
tolérante listes/scalaires ; choix lus depuis `widgetOptions` ; RefList relues sans cache
et sous verrou de table avant modification ; toute migration de schéma passe par l'API,
jamais l'interface. Hors de `app/repositories/`, seuls les helpers `ref_ids`,
`to_reflist`, `extract_values`, `first_value` et l'exception `GristError` sont permis,
dans un périmètre figé vérifié par `tests/unit/test_etancheite_couches.py` (voir
`AGENTS.md`).

**Assainissements sans impact visuel** (templates par ailleurs repris) :
1. **Tout** le JS inline est externalisé dans `static/js/` (`app.js`, `restitution.js`,
   `accueil.js`, `cas_usage.js`, `usage.js`) : la CSP interdit tout script inline
   (garde-fou sur les sources : `tests/unit/test_garde_fou_csp.py`). L'échappement
   (`esc`, `escAttr`, `urlSure`) et les filtres de la carte sont des fonctions pures
   isolées dans `securite_html.js` et `filtres_restitution.js`, chargés avant
   `restitution.js` et testés sous Node (`tests/js/`).
2. Leaflet 1.9.4 auto-hébergé dans `static/vendor/` ; police Inter auto-hébergée dans
   `static/fonts/` ; les **tuiles** restent servies par OpenStreetMap → autorisé dans
   `img-src`.
3. `scripts/check_grist_schema.py` tourne aussi **en tâche de fond au démarrage, puis
   toutes les 6 h** : si une table ou une colonne de `SCHEMA_ATTENDU` manque, journal
   `CRITICAL` — on ne découvre pas une colonne renommée via les retours utilisateurs.
   Une erreur HTTP de Grist pendant le contrôle n'est pas une divergence (`WARNING`,
   ou `ERROR` sur clé refusée / document introuvable).

## 3. Routes réelles

| Méthode et chemin | Accès | Module |
|---|---|---|
| `GET`/`HEAD /health` | public (vivacité, sans Grist) | `menu.py` |
| `GET /favicon.ico` | public ; 204 sans contenu (pas d'icône, comme la v1 ; évite une erreur 404 dans la console) | `menu.py` |
| `GET /` | session | `menu.py` |
| `GET /login` | public ; bouton SSO seul (aucun formulaire d'identifiants, pas de `POST /login`) | `auth.py` |
| `GET /auth/sso`, `GET /auth/callback` | SSO configuré (404 sinon) ; 20/min par IP | `auth.py` |
| `GET`/`POST /inscription` | 404 tant que `INSCRIPTION_OUVERTE` vaut `false` | `auth.py` |
| `GET /acces-refuse` | public | `auth.py` |
| `POST /demande-modification` | session ; CSRF ; 5/min | `auth.py` |
| `POST /logout` (`GET /logout` → `/`) | CSRF si session ; `Clear-Site-Data: "cache"` (la carte, cachable, n'est plus réaffichée par un retour arrière) | `auth.py` |
| `GET /admin`, `POST /admin/utilisateur/{user_id}` | Administrateur | `admin.py` |
| `GET /contribution` | Éditeur (redirigé sur sa collectivité), Administrateur | `completion.py` |
| `GET`/`POST /collectivite/nouveau`, `/collectivite/{record_id}` | Éditeur dans son périmètre, Administrateur | `collectivites.py` |
| `GET`/`POST /projet/nouveau`, `/projet/{record_id}` | idem | `projets.py` |
| `GET`/`POST /projet/{projet_id}/cas-usage/nouveau` | idem | `sous_objets.py` |
| `GET`/`POST /projet/{projet_id}/usage/{cas_id}` | idem (formulaire d'usage) | `sous_objets.py` |
| `POST /projet/{projet_id}/usage/{cas_id}/retirer` | idem (délie le cas, rien n'est supprimé) | `sous_objets.py` |
| `GET`/`POST /projet/{projet_id}/partenaire/nouveau`, `…/programme/nouveau`, `…/document/nouveau` | idem | `sous_objets.py` |
| `GET /cartographie` | session (hors « En attente ») ; `Cache-Control: private, no-cache`, seule page connectée sans `no-store` (retour arrière sur la carte restauré par le navigateur, Firefox compris, filtres et onglet conservés) | `restitution.py` |
| `GET /api/cartographie/donnees` | session (401 JSON sinon, en `no-store`) ; 30/min ; `Cache-Control: private, no-cache` (même raison) | `restitution.py` |
| `/static/…` | public ; `immutable` quand l'URL porte `?v=` | `core/statiques.py` |

Aucune route de documentation d'API (`/docs`, `/openapi.json` : 404). Arborescence
complète et rôle de chaque fichier : [`06_ARBORESCENCE.md`](06_ARBORESCENCE.md).
Aucune donnée réelle dans les fixtures (jeux synthétiques uniquement).
