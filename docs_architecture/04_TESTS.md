# Stratégie de tests

> **Document de conception historique (juin 2026), dont les tableaux ont été régénérés
> le 25/11/2026 à partir du code réel — l'inventaire ci-dessous fait foi ; la règle de
> vérification avant livraison est dans [`AGENTS.md`](../AGENTS.md).** Les fichiers
> prévus en juin et jamais créés (`test_auth_service.py`, `test_restitution_service.py`,
> `test_form_types.py`, `test_headers.py`, `test_rate_limit.py`,
> `test_collectivite_projet_routes.py`) ont disparu des tableaux : leurs sujets sont
> couverts par les fichiers listés.

> Révisé suite aux revues du 2026-06-12 (dossier `revues/`, hors dépôt) : cas GET dans
> les tests IDOR (B2), tests rate-limit/proxy (S3), OIDC/PKCE, headers (R3).

Objectif : pas 100 % de couverture, mais **les chemins critiques** — services,
repositories (Grist simulé), routes, et tests de sécurité.

## Outillage

- **pytest + pytest-asyncio** (config dans `pyproject.toml`).
- **Grist simulé** : `FakeGristApi` (`tests/conftest.py`) remplace pygrister ; certains
  tests de robustesse lancent un petit serveur HTTP local sur `127.0.0.1`. Aucun appel
  au vrai Grist, à l'IdP ni à l'API de géocodage.
- **IdP OpenID Connect simulé** : `tests/idp_simule.py` (découverte, JWKS, autorisation
  avec contrôle du client et de la redirect URI, échange du code à usage unique avec
  PKCE S256, id_token RS256, rotation des clés, réponses falsifiées à la demande,
  corps bruts hors contrat par point d'accès).
  Servi en mémoire à `OidcService` (`httpx.MockTransport`) : le parcours SSO complet
  passe par les routes et le service réels.
- `TestClient` FastAPI ; sessions ouvertes par rôle (`connecter`), jeton CSRF extrait des
  pages (`extraire_csrf`).
- **Hermétisme** : la suite ne lit ni le `.env` local ni les variables du poste ; les
  réglages sensibles (dont un SSO vide, `ENVIRONMENT=test`) sont imposés avant l'import
  de l'app.
- **Isolation** : les fabriques singletons de `dependencies.py` sont réinitialisées entre
  les tests (`cache_clear`), sinon les tests fuient l'un dans l'autre.
- **JavaScript** : les fonctions pures du front (`static/js/securite_html.js` :
  échappement et URL sûres ; `static/js/filtres_restitution.js` : filtres de la carte)
  ont leurs propres tests `node:test` dans `tests/js/` (`node --test tests/js/*.test.mjs`,
  sans DOM ; `charger.mjs` charge un script de `static/js/` dans un contexte isolé). Les
  autres scripts du front sont exécutés sous Node avec un DOM simulé
  (`test_correctifs_front.py`, modules chargés dans l'ordre du template). pytest lance
  aussi `node --test` (`test_modules_js.py`) ; sans Node, ces tests sont ignorés.
- **Couverture** : `pytest-cov`, lignes **et** branches de `app/` ; seuil dans
  `pyproject.toml` (`[tool.coverage.report] fail_under`) : **91,7 %**, seuil fixe, au
  moins 2,5 points sous les mesures de cette version ; à relever quand la couverture
  progresse. Mesure du 25/11/2026 sur cette version (SSO seul) : **95,50 %** après les
  correctifs propres à cette version issus de la seconde relecture (95,42 % après le
  report des correctifs communs ; 95,38 % avant ; 94,29 % sur une exécution lancée en
  même temps que d'autres analyses : la mesure varie d'une exécution à l'autre, des tests
  à délais pouvant suivre d'autres chemins ; avant les tests transverses : 93,88 %).
- Exécution : `uv run pytest --cov` ; lint `uv run ruff check app tests scripts` ;
  typage `uv run pyright` ; JavaScript `node --test tests/js/*.test.mjs`. État au
  25/11/2026 : **1 253 tests Python collectés et réussis** et **22 tests JavaScript**.

## CI (`.github/workflows/ci.yml`)

À chaque push (branches et étiquettes) et à chaque pull request :

| Job | Contenu |
|---|---|
| `verification` | `uv sync --frozen` (uv épinglé, version de `uv.lock`), ruff, pyright, `pytest --cov` (échoue sous le seuil), `node --test tests/js/*.test.mjs` (Node 22) |
| `audit-dependances` | `uv export --frozen --no-dev` puis `pip-audit` (version épinglée, `--require-hashes`) sur les dépendances de production. **Vert au 25/11/2026** (0 vulnérabilité connue après la mise à jour de `uv.lock`, sans exception `--ignore-vuln` ; 19 dans 9 paquets avant) ; ne bloque pas la publication — en faire un prérequis est une décision de Victor |
| `publication` | Seulement sur un push de `main` ou d'une étiquette `v*`, **après le succès de `verification`** : appelle le workflow réutilisable `docker-release.yml` (image GHCR) |

Droits du jeton réduits à `contents: read` ; seul le job `publication` reçoit en plus
`packages: write`.

## tests/unit/ — logique pure et accès données

| Fichier | Tests | Ce qui est testé |
|---|---|---|
| `test_cache.py` | 7 | Cache TTL : expiration, invalidation ciblée par table |
| `test_chemins_echec_unitaires.py` | 46 | Session HTTP Grist bâtie depuis les réglages (relances sur GET et 502-504 seulement, aucune relance sur délai de lecture, relance sur connexion coupée, pool et attente bornés, délais de connexion et de lecture) ; client de géocodage via un transport simulé (département tiré du contexte ou du code commune, Corse 2A/2B, outre-mer, géométries invalides ignorées, NaN/infini, réponses malformées → `GEOCODAGE_ECHOUE` sans exception, requête vide sans appel) ; coordonnées stockées |
| `test_config.py` | 26 | Refus de démarrer en production sans `SECRET_KEY` ou sans SSO configuré (`OIDC_ISSUER`, `OIDC_CLIENT_ID`), avec une variable Grist vide, ou sans `APP_PUBLIC_URL` en https hors localhost (vide, http, localhost, boucle locale, syntaxe invalide), message sans valeur saisie ; clé éphémère et SSO facultatif en développement |
| `test_correctifs_auth.py` | 140 | Jetons comparés en octets ; sessions (durée absolue, identifiant aléatoire, régénération) ; clé de limitation par adresse (IPv6 par préfixe /64) ; registre des sessions révoquées ; empreinte HMAC à clé ; journal d'audit ; flux OIDC complet avec des id_token réellement signés (RS256, PS256, ES256), IdP simulé par `httpx.MockTransport` : state, nonce, PKCE, audience, partie autorisée (`azp` d'un autre client, `azp` absent avec plusieurs audiences), émetteur, dates (`exp`, `iat`, `nbf`, tolérance de 60 s), claims obligatoires, email vérifié ; jetons forgés refusés (`alg: none`, HS256 signé avec la clé publique, algorithme non annoncé ou différent de celui de la clé, clé de chiffrement, signature d'une autre clé, jeton malformé) ; `kid` inconnu → un seul rechargement du JWKS (rotation acceptée, tentatives espacées de 10 s même en échec), cache des clés et expiration ; registre des sessions révoquées illisible (tronqué, liste, binaire : échec fermé, fichier mis de côté et jamais écrasé, même s'il ne peut pas être renommé ; dossier non traversable (EACCES) : échec fermé, fichier laissé en place, jamais d'exception ; perte notée et maintenue aux redémarrages suivants (fichier d'origine absent ou réécrit) jusqu'à la durée absolue réglée, puis oubliée ; note impossible à écrire (fichier illisible laissé en place), illisible (échec fermé, note réécrite) ou postérieure au démarrage (bornée : jamais de boucle de connexion) ; absent, dossier ou chemin impossible : aucune perte) ; téléchargements partagés par les appels simultanés (une découverte et un JWKS pour 30 callbacks à cache froid, un rechargement pour 50 jetons à `kid` inconnu, une découverte pour 50 `/auth/sso`, une tentative pour 20 appels contre un JWKS en erreur), appel annulé sans effet sur les autres, tâche d'une boucle abandonnée jamais attendue ; IdP injoignable, trop lent (échéance totale, échange du code compris) ou découverte/JWKS invalides journalisés à part ; journaux sans jeton, URL ni email (tous loggers, racine en INFO comme en production, JWKS en erreur 503 compris) ; validations concurrentes et boucle d'événements jamais figée |
| `test_correctifs_front.py` | 29 | Feuille de style (ordre des media queries, contrastes, police auto-hébergée) ; scripts sous Node, chargés dans l'ordre du template : erreurs de la carte (401, 429, indisponibilité, Réessayer), focus rendu après « Réessayer », repères d'avancement sans focus, garde de saisie non enregistrée |
| `test_correctifs_grist.py` | 69 | RefList relues sans cache et sous verrou de table ; lecture unique par table et générations du cache ; forme des réponses contrôlée avant mise en cache ; mode dégradé (copie de secours gardée après une liaison en échec, erreur 5xx à corps HTML) ; Retry-After ignoré ; session HTTP (pas de relance sur délai de lecture, attente du pool bornée) ; client pygrister et fabriques thread-safe |
| `test_correctifs_plateforme.py` | 37 | Limite de taille des corps (flux en morceaux) ; filtres de journalisation (masquage Grist, `/health`, query string masquée dans le journal d'accès, vérifiée sur un serveur uvicorn réel : ni code ni `state` du retour SSO) ; requêtes httpx absentes du journal de production (processus neuf configuré comme sous uvicorn, racine en INFO) ; configuration (lignes commentées de `.env.example` égales aux défauts du code) ; vérification du schéma en tâche de fond (erreur HTTP ≠ divergence) ; version des fichiers statiques ; Dockerfile et compose (volume sur `/app/data` pour le registre des sessions révoquées, `FORWARDED_ALLOW_IPS` et `VIRTUAL_HOST` exigés en production) |
| `test_correctifs_services.py` | 39 | Client de géocodage (aucun réseau) ; GeoResolver ; géocodage à l'écriture de la fiche collectivité (décision sur la fiche relue) ; valeurs initiales d'un usage ; normalisation des noms |
| `test_echeance_totale_grist.py` | 20 | Échéance totale d'un appel Grist (`GRIST_TIMEOUT_TOTAL`) sur des serveurs locaux : corps et en-têtes livrés au goutte-à-goutte coupés à l'échéance, sans relance (pas même celle d'un 503 dont la vidange, ou l'attente avant l'essai suivant, franchit l'échéance), corps sans longueur jamais rendu tronqué, lecture concurrente de la table libérée, place rendue au pool ; échéance franchie pendant l'établissement d'une connexion (résolution DNS ou connexion TCP lentes, simulées) : erreur transitoire et copie de secours servie, jamais l'erreur urllib3 brute (page 500) ; réponses normales intactes (connexion réutilisée, gzip, `chunked`) |
| `test_ecriture_en_echec_cache.py` | 16 | Écriture en échec (connexion refusée, 502, délai dépassé) sur `create`, `update`, `update_many` : copie de secours gardée (table et tables dépendantes), relecture forcée ; écriture confirmée ou succès partiel : invalidation complète ; lecture en vol antérieure jamais mise en cache |
| `test_etancheite_couches.py` | 11 | **Étanchéité des couches** (analyse AST de `app/` hors `app/repositories/`) : aucun `'L'` littéral, aucun appel direct au client pygrister ni tuple `(status, data)`, pygrister importé seulement par `app/dependencies.py`, seuls `ref_ids`, `to_reflist`, `extract_values`, `first_value` et `GristError` importables de `base.py`. Périmètre des modules et templates utilisateurs de ces helpers **figé** (`PERIMETRE_HELPERS`, `PERIMETRE_TEMPLATES`) : l'étendre ou le réduire est une décision d'architecture |
| `test_garde_fou_csp.py` | 57 | **Garde-fou CSP sur les sources** (tous les templates, tous les scripts servis, Leaflet compris) : `<script>` sans `src`, attributs `on…=` (aussi dans du HTML construit par un script), `setAttribute('on…')`, URL `javascript:`/`vbscript:` (même coupées par des blancs), `eval`, `new Function`, minuteurs à chaîne de code ; le détecteur est lui-même testé |
| `test_geo_service.py` | 12 | Géo-résolution : cas réels v1 (acronymes, régions, validation départementale, replis) |
| `test_modules_js.py` | 5 | Lance `node --test tests/js/` (si Node est présent) ; chaque module a ses tests ; `restitution.html` charge `securite_html.js` et `filtres_restitution.js` avant `restitution.js`, avec `?v=` et `defer`, sans redéfinition |
| `test_oidc_service.py` | 3 | PKCE (`code_challenge`/`code_verifier`), client public sans secret |
| `test_sso_local.py` | 5 | **Cohérence de la procédure SSO locale** (README) : la portée `email` du realm de développement émet `email` et `email_verified` (booléen) dans l'id_token, client public PKCE S256 dont les `redirectUris` couvrent `APP_PUBLIC_URL`, utilisateur de test à email vérifié ; même émetteur dans le README, `.env.example`, `KC_HOSTNAME` et le script de vérification ; aucune option d'hôte retirée de Keycloak 26 |
| `test_repositories.py` | 20 | Repository de base : helpers `ref_ids`/`to_reflist`/extraction tolérante, batching PATCH homogène et repli unitaire, erreurs sobres, **invalidation du cache déclenchée par les écritures de `base.py`** |
| `test_usages_projets_unitaires.py` | 32 | Repository des usages, formulaire d'usage, emojis, cohérence entre `migration_usages_projets.py` et l'application |
| `test_utilisateur_repository.py` | 8 | Recherche par email insensible à la casse ; normalisation des droits (anglais et `Visiteur` → français, valeur inconnue → `En attente`) |

## tests/api/ — routes et sécurité

| Fichier | Tests | Ce qui est testé |
|---|---|---|
| `test_acces.py` | 5 | Matrice d'accès : sans session → `/login` ; rôles re-résolus à chaque requête |
| `test_admin_routes.py` | 8 | Console admin : accès réservé, validation des comptes, changement de droits, garde-fou anti-auto-rétrogradation |
| `test_auth_routes.py` | 8 | Page de connexion, routes OIDC désactivées sans configuration, flux SSO, déconnexion, inscription (ouverte explicitement pour le test), demande de modification |
| `test_chemins_echec.py` | 22 | Pannes ciblées du double Grist : échec partiel journalisé (`RECORD_ORPHELIN`, `USAGE_MANQUANT`, `SOLUTION_NON_RATTACHEE`, message exact) ; échecs d'écriture et de lecture (500, 502, 401, 403, connexion impossible, délai dépassé) → 503 sobre en HTML ou JSON, sans doc ID, URL Grist, clé ni trace dans la réponse ou le journal ; `/acces-refuse` ; compte « En attente » redirigé ; 422 sobre (ni nom ni valeur du champ) |
| `test_collectivite_routes.py` | 10 | `/contribution` et fiche collectivité : parcours, validation, choix configurés |
| `test_correctifs_auth.py` | 43 | Inscription fermée (404), CSRF non ASCII, SSO seul mode de connexion (bouton SSO seul sur `/login`, `POST /login` en 405), limite par IP sur `/auth/sso` et `/auth/callback` (429 et `Retry-After`, autre adresse non concernée, préfixe IPv6 /64), durée absolue et identifiant de session, déconnexion en POST (révocation de la session, copie du cookie refusée, jeton périmé de même origine), registre des révocations tronqué au redémarrage (copie refusée, fichier conservé, nouvelle connexion acceptée ; copie toujours refusée au redémarrage suivant, registre réécrit ou non) et lu au démarrage, dossier du registre non traversable (EACCES : démarrage signalé, pages connectées et déconnexion sans erreur 500), journal d'audit |
| `test_correctifs_front.py` | 17 | Pages rendues : accessibilité (dialogue, libellés), CSP, police auto-hébergée, garde de saisie |
| `test_correctifs_grist.py` | 8 | Réponse Grist hors contrat → 503 sobre ; carte servie en mode dégradé ; liaison qui n'efface pas un ajout externe ; lecture fraîche filtrée à l'enregistrement d'un usage |
| `test_correctifs_plateforme.py` | 27 | Limite des corps (413) ; erreurs sobres 422/500/429 (avec `Retry-After`) ; CSP et `Cache-Control` (`/cartographie` et ses données en `private, no-cache`, `Clear-Site-Data` à la déconnexion) ; `/health` en HEAD ; démarrage ; journal d'audit ; statiques versionnés ; `X-Forwarded-For` selon les proxies de confiance |
| `test_correctifs_services.py` | 28 | Pas de projet orphelin créé par un non-administrateur ; cas d'usage homonyme lié au lieu d'être dupliqué ; valeurs initiales d'un usage ; références inexistantes ignorées ; géocodage à l'écriture et sur la carte |
| `test_csrf.py` | 5 | Tout POST sans jeton ou avec un jeton invalide → 403 ; en-têtes de sécurité ; 5/min sur l'inscription (ouverte pour le test) |
| `test_ecriture_pendant_panne.py` | 2 | Fiche projet enregistrée pendant une panne (502 ou connexion refusée) : 503 sobre, rien d'écrit, la carte reste servie en mode dégradé pour l'éditeur et pour un visiteur |
| `test_health.py` | 3 | `/health` sans I/O externe, version exposée ; `/favicon.ico` en 204 (pas d'erreur 404 dans la console) |
| `test_idor.py` | 9 | Éditeur hors périmètre → **404 en GET ET en POST** sur collectivité, projet et sous-objets ; Administrateur exempté |
| `test_integration_correctifs.py` | 5 | Cohérence entre lots : CSP et police, déconnexion POST et statiques versionnés, valeurs initiales et enregistrement d'un usage, journal d'audit commun |
| `test_matrice_securite.py` | 335 | **Matrices générées depuis `app.routes`** (une nouvelle route GET ou POST non classée fait échouer le test). CSRF sur les 14 routes POST : sans jeton ou avec 5 jetons falsifiés → 403 sans aucune écriture ; contre-épreuve avec le vrai jeton. Anti-IDOR : 10 attaques sur le projet d'une autre collectivité et sur un projet inexistant → 404, aucune écriture, `TENTATIVE_IDOR` journalisé avec l'id du compte (jamais l'email, en GET comme en POST). Rôles × routes pour 8 profils (anonyme, « En attente », droit inconnu, Lecteur, `Visiteur` hérité, `Extention`, Éditeur, Administrateur). Demande de modification : seuls Lecteur et `Visiteur` écrivent `Extention`. Déconnexion POST pour chaque rôle. Corps trop gros → 413 sur chaque POST |
| `test_projet_routes.py` | 5 | Fiche projet : création, édition, RefList, formules jamais écrites |
| `test_restitution_api.py` | 10 | Page `/cartographie`, API `/api/cartographie/donnees` (structure v1), 401 sans session, absence de données sensibles |
| `test_retrait_usage_formules.py` | 7 | Retrait d'un cas d'usage, colonnes compilées calculées en exécutant le texte réel des formules de la migration : « ajout, ajout, retrait » et « ajout, retrait, ajout » gardent les valeurs v1 (carte comprise) ; aucun report si un usage lié est déjà rempli ou si l'usage retiré est vide ; panne au report journalisée, cas quand même retiré |
| `test_sous_objets.py` | 7 | Sous-formulaires : cas d'usage (liaison multi-projets, création), partenaire, programme, document |
| `test_sso.py` | 11 | SSO désactivé par défaut ; bouton et redirection vers l'IdP ; IdP indisponible ; callback (compte connu, « En attente », email inconnu, échec IdP) ; redirect URI bâtie sur `APP_PUBLIC_URL` ; client public sans secret |
| `test_sso_bout_en_bout.py` | 53 | **Parcours SSO complet** (routes et `OidcService` réels, IdP simulé) : demande d'autorisation conforme (`redirect_uri` sur `APP_PUBLIC_URL`, PKCE S256, state, nonce) ; connexion de chaque rôle (Administrateur, Editeur, Visiteur lu Lecteur, Extention, En attente vers `/acces-refuse`, casse différente entre IdP et Grist) ; email inconnu de Grist, email non vérifié (même Administrateur), annulation sur l'IdP ; réponses falsifiées (`exp` passé, `aud`, `iss`, `alg: none`, HS256 sur la clé publique, nonce faux ou absent, clé inconnue, autre clé sous le `kid` publié, sans id_token, corps JSON non objet) ; state falsifié (code jamais présenté), nonce rejoué, URL de retour rejouée, code intercepté présenté par un autre navigateur (PKCE puis usage unique) ; rotation des clés (un seul rechargement du JWKS) ; IdP injoignable (démarrage, échange du code) ou lent (échéance bornée) ; réponses hors contrat refusées sobrement (JSON imbriqué au-delà de la limite du décodeur en découverte, JWKS ou échange du code ; point d'accès de la découverte mal formé) ; déconnexion puis rejeu du cookie, jeton CSRF périmé ; `/auth/sso` avec une session valide (aucun flux, aucun appel à l'IdP, même jeton CSRF), reconnexion qui révoque la session remplacée ; `scripts/check_sso_keycloak.py` (conforme, émetteur différent, redirect URI non déclarée, `APP_PUBLIC_URL` différente) |
| `test_usages_projets.py` | 43 | Formulaire d'usage (valeurs, avancement, nom propre, solution ajoutée), périmètre et CSRF, liaison et enchaînement des formulaires, retrait et ré-ajout, reprise de l'historique, affichage sur la fiche et la carte |

## tests/js/ — fonctions pures du front (`node:test`)

| Fichier | Tests | Ce qui est testé |
|---|---|---|
| `securite_html.test.mjs` | 12 | `esc` et `escAttr` (null, nombres, caractères spéciaux, attributs), `urlSure` : http(s) acceptées, `javascript:`, `data:`, `vbscript:`, URL relatives ou malformées refusées, URL piégée qui reste dans son attribut |
| `filtres_restitution.test.mjs` | 10 | `filtrerCollectivites`, `projetRetenu`, `casVisible` : filtres de la carte (comportement identique à l'ancienne boucle de `restitution.js`) |
| `charger.mjs` | — | Chargeur commun : exécute un script de `static/js/` dans un contexte isolé, sans DOM |

## Règles

- **Aucune donnée réelle dans les fixtures** (emails, téléphones) — jeux de données
  synthétiques uniquement.
- Les idiomes Grist (`(status, data)`, `['L', id…]`) ne doivent **jamais** apparaître dans
  les tests de services : s'ils y apparaissent, l'abstraction repository est percée
  (règle inscrite dans AGENTS.md, vérifiée sur `app/` par `test_etancheite_couches.py`).
- Une nouvelle route doit être classée dans les tables de `test_matrice_securite.py`
  (CSRF, IDOR, rôles) ; un nouveau script va dans `static/js/` (jamais inline :
  `test_garde_fou_csp.py`).
- Chaque étape de développement se termine par : app qui démarre + pytest vert (au-dessus
  du seuil de couverture) + ruff propre + pyright propre + `node --test` vert.
- Pas de test automatisé dans un navigateur réel. Le parcours SSO a été joué le
  25/11/2026 dans un navigateur réel sans interface (application lancée par uvicorn,
  un seul worker, en développement puis en production derrière HTTPS local, IdP simulé
  servi en HTTP) ; le même parcours est rejoué à chaque exécution par
  `test_sso_bout_en_bout.py`.
