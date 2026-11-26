# Sécurité — plan anti-exfiltration et checklist

> **Document de conception historique (juin 2026), corrigé le 25/11/2026 — l'état réel
> est décrit dans [`AGENTS.md`](../AGENTS.md), [`MAINTENANCE.md`](../MAINTENANCE.md),
> [`SETUP_GRIST.md`](../SETUP_GRIST.md) (clés et secrets) et
> [`CHECKLIST_PASSATION_FNCCR.md`](CHECKLIST_PASSATION_FNCCR.md) (points restant
> ouverts).** Les affirmations devenues fausses ont été corrigées dans le texte : routes
> renommées, droit `Lecteur`, inscription fermée, absence de tout envoi d'email,
> rotation de `SECRET_KEY` sans liste de clés, SSO OIDC seul mode de connexion,
> HSTS posé par nginx-proxy.

> Révisé suite aux revues du 2026-06-12 (dossier `revues/`, hors dépôt) : périmètre
> étendu aux lectures (B2), sessions précisées (S5), headers répartis (S6), CSP fondée sur
> l'inventaire réel des templates (S7), URLs validées (S8), sauvegarde et clé API (D1/D2),
> RGPD (R4).

## 1. « Pas de faille permettant de siphonner les données Grist »

Le « joyau » est la clé API Grist (lecture/écriture totale du document). Vecteurs
d'exfiltration et verrous :

| Vecteur | Verrou |
|---|---|
| Vol de la clé API | Elle ne vit que dans `repositories/grist_session.py` côté serveur ; jamais dans le front, les logs, ni les messages d'erreur (erreurs Grist reformulées sans URL ni doc ID — la v1 loguait l'URL complète à chaque requête) |
| Endpoint « proxy » trop générique | Aucun n'existe : pas de route qui relaie une table/colonne arbitraire vers Grist. Chaque réponse est construite **champ par champ en liste blanche** dans les services |
| `/api/cartographie/donnees` aspiré par un compte Lecteur | Session obligatoire (401 sinon), payload limité aux champs v1 — **aucun email ni téléphone** ; rate limiting modéré (30/min par IP) ; réponse 200 **et page `/cartographie`** en `Cache-Control: private, no-cache` (aucun cache partagé, revalidation à chaque usage — un `no-store` sur l'une ou l'autre empêche le navigateur, Firefox au moins, de restaurer la carte au retour arrière), réponse 401 et toutes les autres pages connectées (`/`, `/admin`…) en `no-store`. Contrepartie : le HTML de la carte (nom de l'utilisateur, aucun email ni téléphone) peut rester dans le cache privé du navigateur jusqu'à la déconnexion, qui le vide (`Clear-Site-Data: "cache"`, honoré en HTTPS : un retour arrière après déconnexion ne réaffiche pas la carte). Limite : une session expirée sans déconnexion explicite laisse ce cache en place |
| IDOR en **écriture** (forger des IDs hors périmètre) | Dépendances centralisées `require_collectivite_ownership` et `require_projet_ownership` (`app/dependencies.py`) sur toutes les routes d'écriture paramétrées, **sous-objets compris** (la v1 ne couvrait que la collectivité) |
| IDOR en **lecture** (B2 — énumérer des IDs en GET pour reconstituer l'annuaire des contacts affiché par les pages de complétion) | `require_collectivite_ownership` / `require_projet_ownership` s'appliquent **aussi aux GET paramétrés de complétion** (`/collectivite/{id}`, `/projet/{id}`, sous-objets) pour les Éditeurs — Administrateur exempté. Réponse hors périmètre : **404** (uniformise existant/inexistant, freine l'énumération ; un 403 confirmerait l'existence de l'ID). Alerte serveur `TENTATIVE_IDOR` avec l'id du compte (jamais son email). Testé dans `test_idor.py` et `test_matrice_securite.py`, cas GET et POST |
| Création de comptes en masse | Liste fermée : `/inscription` répond 404 (`INSCRIPTION_OUVERTE=false`, défaut). Si elle est rouverte : rate-limitée + validation admin obligatoire (`En attente` ne voit rien) |
| Injection via formulaires | Pydantic strict : seuls les champs attendus sont transmis ; champs formule jamais écrits ; noms de tables = constantes internes |
| XSS stocké via champs URL (`href="javascript:…"`) | Tout champ URL ressorti en lien (site web, url partenaire, document en ligne, info programme) validé `HttpUrl` http/https par Pydantic (S8) |
| Connexion SSO usurpée (id_token forgé, rejoué ou destiné à un autre client) | id_token validé par l'application (PyJWT) : signature par la clé publique de l'IdP (JWKS, par `kid`), algorithmes asymétriques seulement (`none` et HS* refusés), `iss`, `aud` (contient `OIDC_CLIENT_ID`), `azp` (s'il est présent, égal à `OIDC_CLIENT_ID` ; exigé si `aud` cite plusieurs clients — un jeton délivré à un autre client est refusé), `exp`/`iat`/`nbf` (tolérance 60 s), nonce lié au parcours, state et PKCE à usage unique, email vérifié exigé. Détail : `02_AUTHENTIFICATION.md` §3 ; tests (jetons forgés, rotation des clés) dans `tests/unit/test_correctifs_auth.py` |
| Session volée/forgée | Cookies signés `Secure`/`HttpOnly`/`SameSite=Lax`, `SECRET_KEY` obligatoire en prod (32 caractères minimum), expiration glissante 1 h et durée absolue 12 h, régénération à la connexion ; **révocation à la déconnexion** : chaque session porte un identifiant aléatoire inscrit au registre des sessions révoquées (`app/core/revocation.py`) par POST /logout, et par une reconnexion pour la session qu'elle remplace — une copie du cookie n'est plus acceptée ; `/auth/sso` ne relance pas de flux si une session valide existe (pas de reconnexion silencieuse forcée par une page tierce). Registre illisible au démarrage : mis de côté (jamais écrasé) et échec **fermé** (toute session antérieure au démarrage refusée, y compris aux redémarrages suivants pendant la durée absolue d'une session : perte notée dans `<nom>.perte`) ; registre inaccessible (dossier non traversable, volume en erreur) : même échec fermé, fichier laissé en place, sans jamais bloquer connexion ni déconnexion. **Limite** : la révocation ne survit à un redémarrage que si `SESSIONS_REVOQUEES_FILE` est inscriptible (volume sur `/app/data`, déclaré dans `docker-compose.yml`) ; sinon, une copie redevient valide si le redémarrage a lieu moins d'une heure (inactivité) après sa dernière utilisation, et ce jusqu'à 12 h après la connexion. La déconnexion en POST, elle, protège contre la déconnexion forcée (CSRF). Procédure « session volée » dans `02_AUTHENTIFICATION.md` §6 |
| XSS → vol de session | Jinja autoescape + `esc()` côté JS (acquis v1 ; avec `escAttr()` et `urlSure()`, isolé dans `static/js/securite_html.js` et testé sous Node) + CSP stricte (voir §2-S7) |

## 2. Faiblesses v1 → réponses V2 (SECURITE_NOTES.md, hors dépôt, enrichies par les revues)

| # | Faiblesse v1 | Réponse V2 |
|---|---|---|
| 1 | Pas de rate limiting | slowapi par IP : flux SSO (`/auth/sso` et `/auth/callback`, 20/min), inscription (si ouverte), élévation, API de la carte. **Derrière le proxy (S3)** : uvicorn lancé avec `--proxy-headers`, proxies de confiance dans `FORWARDED_ALLOW_IPS` (« * » dans l'image ; IP ou sous-réseau de nginx-proxy, **exigé** par `docker-compose.prod.yml`), key function slowapi sur l'IP transmise — sinon les limites seraient globales, ou contournables avec « * » (uvicorn retiendrait l'adresse la plus à gauche de `X-Forwarded-For`, choisie par le client) ; une IPv6 compte pour son préfixe /64 (`cle_ip`). Testé en local (`test_xff_*`, `tests/api/test_correctifs_plateforme.py` ; `test_flux_sso_limite_par_ip`, `tests/api/test_correctifs_auth.py`) ; pas de test réel en production |
| 2 | Énumération d'emails au login | Plus aucune saisie d'email à la connexion : l'identité est prouvée par l'IdP (SSO) avant toute réponse de l'application ; réponses neutres à l'inscription (si elle est rouverte) |
| 3 | Anti-IDOR au cas par cas | `require_collectivite_ownership` / `require_projet_ownership` centralisés : écritures ET lectures paramétrées de complétion, sous-objets compris ; 404 hors périmètre |
| 4 | Validation minimale (`form.get` partout) | Pydantic par formulaire (`services/types.py`), `HttpUrl` pour les champs URL |
| 5 | Pas de CSP | CSP stricte **après assainissement complet** : inventaire réel des templates v1 = 5 blocs `<script>` inline + 1 handler `onclick` (base, accueil, cas_usage, restitution ×2) → tous externalisés vers `static/js/` ; Leaflet auto-hébergé ; tuiles carto = OpenStreetMap ; `img-src 'self' data: https:` (les logos des collectivités sont des URL https quelconques), `font-src 'self'` (police auto-hébergée), `object-src 'none'`, `base-uri` et `form-action` limités à `'self'` (S7). + X-Content-Type-Options, Referrer-Policy, Permissions-Policy |
| 6 | Logs verbeux (doc ID, emails) | Logger sobre : pas de doc ID ; **aucun email en clair dans aucun journal** (audit ou non) — id du compte, ou empreinte HMAC à clé de l'email (`app/core/audit.py`) ; journal d'accès uvicorn sans query string (`?<masqué>` : ni code d'autorisation ni `state` du retour SSO) ; requêtes sortantes de httpx (IdP, géocodage) non journalisées : logger `httpx` au niveau WARNING (ses lignes INFO citaient l'URL) |
| 7 | Pas de timeout/retry homogènes | `requests.Session` unique : timeout global, retries bornés, `pool_maxsize ≥ 8` (lectures parallèles), erreurs propres |
| 8 | `SECRET_KEY` régénérée si absente | Refus de démarrer en production sans `SECRET_KEY` d'au moins 32 caractères. Rotation par remplacement de l'unique clé : toutes les sessions tombent (procédure : `SETUP_GRIST.md` §5). Aucune liste de clés n'est implémentée |
| 9 | Pas de tests de sécurité | Tests dédiés : accès, IDOR (GET+POST), CSRF, headers, rate limit, jetons ; matrices CSRF, IDOR et rôles générées depuis les routes (`test_matrice_securite.py`) ; garde-fou CSP sur les sources (voir 04_TESTS.md) |
| 10 | Géocodage non borné | Délai de 3 s par appel, 5 appels simultanés au plus + échec géocodage ≠ échec de page |

**Propriété des headers (S6)** — deux émetteurs de CSP s'intersectent et cassent
sournoisement. Répartition : **CSP, X-Content-Type-Options, Referrer-Policy = l'app**
(qui connaît ses scripts) ; **HSTS = le proxy frontal** (qui termine TLS : nginx-proxy
pour la plateforme FNCCR).

**Sessions (S5)** — les cookies signés sont sans état côté serveur. La session ne
stocke donc que **l'identité (email)**, l'instant de l'authentification, un identifiant
aléatoire (révoqué à la déconnexion : registre en mémoire, recopié dans
`SESSIONS_REVOQUEES_FILE` sous `/app/data` — invariant mono-worker ; recopie possible
seulement si `/app/data` est un volume inscriptible, sinon révocations perdues au
redémarrage) ; le **rôle est re-résolu à chaque requête** via le
repository utilisateurs (cache 5 min) → toute rétrogradation/désactivation par l'admin
prend effet en ≤ 5 min. **Exception — panne de Grist** : le mode dégradé sert la dernière
copie de `BDD_Utilisateurs` (moins d'une heure) ; un droit retiré directement dans
l'interface Grist juste avant une panne peut rester accordé jusqu'à 1 h après la dernière
lecture réussie (consultation seulement : les écritures échouent pendant la panne). Un
retrait fait depuis la console de l'application vide le cache et n'est pas concerné.
Couper un accès immédiatement pendant une panne : voir `MAINTENANCE.md` §E (« Retirer un
accès »). **À trancher par Victor** : exclure `BDD_Utilisateurs` du mode dégradé (toutes
les pages en 503 pendant une panne) ou plafonner l'âge de sa copie au TTL. Expiration
glissante 1 h, durée absolue 12 h.

## 3. Droits — vocabulaire français (décision Victor)

- État réel (novembre 2026) : valeurs attribuables `Administrateur`, `Editeur`,
  `Lecteur`, `En attente` (`DROITS_ATTRIBUABLES`) ; `Extention` écrit par la demande
  de modification ; `Visiteur` hérité, lu comme `Lecteur`. Constantes dans
  `repositories/types.py`, réexportées par `services/types.py`. Détail : `AGENTS.md`.
- Conception d'origine : 5 valeurs françaises `Administrateur`, `Editeur`,
  `Visiteur`, `Extention`, `En attente`.
- `Extention` est une coquille **présente dans les données Grist** : commentaire explicite
  à côté de la constante (« ne pas corriger l'orthographe : valeur de données ») pour
  qu'aucun correctif bien intentionné ne casse les contrôles d'accès (R6).
- L'app n'écrit **jamais** de valeur anglaise ; les valeurs héritées (`Administrator`,
  `Editor`, `Viewer`, `Pending`, et `Visiteur`) sont normalisées à la lecture, jamais
  réécrites en base ; une valeur inconnue est lue comme `En attente`.
- **Option sur accord de Victor** : nettoyage one-shot via l'API (jamais l'interface —
  piège n°1). Le script sera **dry-run par défaut** (liste des records impactés), exécution
  réelle sur double confirmation, et **précédé d'un export du document Grist** (voir §5).

## 4. Données et exploitation (D1, D2, R4)

- **Sauvegarde Grist (D1)** : l'app détient une clé en écriture totale et pratique le PATCH
  par lots — un bug peut corrompre la seule source de données. Avant le go-live et avant
  tout script one-shot : **export daté du document** (snapshot natif Grist + téléchargement
  `.grist`/xlsx via l'API — script `scripts/export_grist.py`). Idéalement : export
  périodique conservé hors VPS. **→ qui déclenche / où stocker : Victor.**
- **Clé API (D2)** : recommandation = **compte de service dédié**, accès limité à ce seul
  document (pas une clé personnelle/admin de l'instance). Procédure de création, de
  partage et de rotation : `SETUP_GRIST.md`. **→ à vérifier pour chaque instance** :
  un compte de service propre, jamais la clé de la v1.
- **RGPD (R4)** : emails/téléphones de contacts et comptes utilisateurs = données
  personnelles. À prévoir : mentions légales + politique de confidentialité (page statique),
  durée de rétention des comptes « En attente » jamais validés, et confirmation que le
  sous-objet « document » est bien un **lien** (pas d'upload de fichier — c'est le cas en
  v1, le champ `Document_fichier_` Attachments de Grist n'est pas exposé par l'app).

## 5. Matrice des droits (rappel, identique v1)

| Rôle | Cartographie | Complétion | Admin |
|---|---|---|---|
| Administrateur | ✅ | ✅ toutes collectivités | ✅ |
| Editeur | ✅ | ✅ SA collectivité uniquement (lecture ET écriture) | ❌ |
| Lecteur (et `Visiteur` hérité) | ✅ | ❌ (bouton grisé + demande d'élévation) | ❌ |
| Extention | ✅ | ❌ (demande en cours) | ❌ |
| En attente | ❌ (acces-refuse) | ❌ | ❌ |

Appliquée **côté serveur** (dépendances) ET côté affichage (templates).

## 6. Checklist de revue finale — état au 2026-06-13, mis à jour le 2026-11-25

1. ☑ Auth réelle en place (SSO OIDC + PKCE), `BDD_Utilisateurs` = référentiel des rôles
2. ☑ Sessions signées, cookies `Secure`/`HttpOnly`/`SameSite=Lax`, HSTS (proxy frontal : nginx-proxy), régénération à la connexion
3. ☑ CSRF vérifié sur 100 % des POST (matrice générée depuis les routes : sans jeton ou jeton falsifié → 403 sans écriture)
4. ☑ Anti-IDOR centralisé : écritures ET lectures paramétrées, sous-objets compris, 404 hors périmètre (tests verts)
5. ☑ Rate limiting : flux SSO, inscription, élévation, API de la carte (IP) — `--proxy-headers` posé, `FORWARDED_ALLOW_IPS` exigé par `docker-compose.prod.yml`, testé en local ; ☐ reste un test réel `X-Forwarded-For` derrière nginx-proxy en production
6. ☑ Pas d'énumération d'emails : aucune saisie d'email à la connexion (SSO), réponses neutres à l'inscription
7. ☑ Validation Pydantic sur chaque formulaire, `HttpUrl` sur les champs URL
8. ☑ CSP stricte (zéro script inline, vérifié sur les sources par `test_garde_fou_csp.py` ; `unsafe-inline` styles seulement — justifié dans `MAINTENANCE.md` §C ; police auto-hébergée), X-Content-Type-Options, Referrer-Policy — un seul émetteur par header
9. ☑ Clé API jamais dans les logs/front/erreurs ; logs sobres ; ☐ compte de service dédié à l'instance (jamais la clé de la v1) : à vérifier au déploiement
10. ☑ Refus de démarrage en prod sans `SECRET_KEY` ni SSO configuré ; `debug=False`
11. ☑ Timeouts/retries Grist + api-adresse ; aucune stacktrace côté utilisateur
12. ☑ Conteneur non-root, port 8000 jamais publié, `.env` chmod 600, aucune donnée réelle dans les fixtures
13. ☑ Aucun envoi d'email par l'application (fonction retirée en septembre 2026)
14. ☑ Exports Grist datés réalisés (12/06 et 23/11/2026, sur le VPS) ; ☐ sauvegarde PÉRIODIQUE + copie hors VPS : à organiser (action Victor, voir `MAINTENANCE.md` §D)
15. ☑ Limites de ressources + rotation des logs posées ; SHA visible dans `/health`
16. ☑ Mono-worker verrouillé (CMD sans `--workers`, AGENTS.md/MAINTENANCE.md)
17. ☐ **Mentions légales / politique de confidentialité : NON FAITES** (texte à fournir par Victor — données personnelles en prod, à traiter rapidement)
18. ☑ Dépendances de production sans vulnérabilité connue au 25/11/2026 (`pip-audit` sur l'export de `uv.lock`, job `audit-dependances` de la CI, aucune exception `--ignore-vuln`) ; ☐ en faire un prérequis de la publication : décision de Victor
