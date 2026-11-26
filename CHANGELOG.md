# Nouveautés et modifications

Ce fichier recense ce qui change pour la plateforme FNCCR par rapport à la branche
`main` du dépôt de référence (commit `7399c4e`, août 2026). Détail technique : les
documents cités de `docs_architecture/`.

## Version FNCCR — 25/11/2026

### Connexion : SSO OIDC seul, durci

- **Le SSO OIDC (Keycloak de France Data Réseau) reste le seul mode de connexion** :
  aucun formulaire d'identifiants, pas de `POST /login` (405), aucun lien envoyé par
  email, aucun secret de connexion stocké par l'application. L'écran de connexion est
  celui du dépôt de référence (bouton « Se connecter avec France Data Réseau »).
- **Autorisation dans Grist, liste fermée** : un email vérifié par l'IdP mais absent de
  `BDD_Utilisateurs` revient sur `/login` avec un message ; `/inscription` répond 404
  tant que `INSCRIPTION_OUVERTE` vaut `false` (défaut). Droits en français
  (`Administrateur`, `Editeur`, `Lecteur`, `Extention` (sic), `En attente`).
- **Validation de l'id_token par PyJWT**, en remplacement d'une bibliothèque OIDC non
  maintenue dont les dépendances avaient des vulnérabilités sans correctif : signature
  par la clé publique de l'IdP (JWKS, `kid`), algorithmes asymétriques seulement,
  `iss`, `aud`, `azp`, dates avec tolérance de 60 s, nonce obligatoire, state et PKCE
  à usage unique, email vérifié exigé ; rotation des clés de l'IdP gérée ; appels à
  l'IdP bornés dans le temps (`02_AUTHENTIFICATION.md` §3).
- **Sessions** : durée absolue de 12 h (`SESSION_ABSOLUTE_MAX_AGE_SECONDS`) en plus de
  l'inactivité ; **révocation à la déconnexion** (une copie du cookie n'est plus
  acceptée ; registre sous `/app/data`, volume `fdr_data`), et **à la reconnexion**
  pour la session remplacée ; `/auth/sso` ne relance pas de flux quand une session
  valide existe (une page tierce ne peut plus forcer une reconnexion silencieuse) ;
  registre illisible au démarrage : fichier mis de côté, jamais écrasé, et toutes les
  sessions antérieures au démarrage refusées (échec fermé, maintenu aux redémarrages
  suivants pendant la durée absolue d'une session : perte notée à côté du registre) ;
  registre inaccessible
  (dossier que l'utilisateur du conteneur ne peut pas traverser, erreur d'un volume
  réseau) : même échec fermé, fichier laissé en place, connexion et déconnexion
  toujours possibles ; déconnexion en POST avec
  jeton CSRF et `Clear-Site-Data: "cache"` (un lien ou une image piégée ne déconnecte
  plus ; `GET /logout` renvoie à l'accueil).
- **Journal d'accès** : la query string est masquée (`?<masqué>`) ; le code
  d'autorisation, le `state` et le `session_state` du retour de l'IdP n'y figurent
  plus.
- **Limite de débit par IP sur `/auth/sso` et `/auth/callback`** (20 par minute, IPv6
  regroupée par préfixe /64).
- **Refus de démarrer en production** sans `SECRET_KEY` d'au moins 32 caractères, ni
  sans `OIDC_ISSUER` et `OIDC_CLIENT_ID`, ni avec une variable Grist vide
  (`GRIST_API_KEY`, `GRIST_DOC_ID`, `GRIST_SERVER_URL`), ni sans `APP_PUBLIC_URL` en
  https hors localhost (redirect URI du SSO).
- **Journal d'audit** (logger `audit`) : connexions, échecs, déconnexions, sessions
  expirées, changements de droits, écritures — jamais d'email en clair (empreinte HMAC
  à clé, `AUDIT_CLE_EMPREINTE`).
- **Parcours SSO de bout en bout testé** contre un IdP OpenID Connect simulé
  (`tests/idp_simule.py` : découverte, JWKS, autorisation, échange du code avec PKCE,
  id_token RS256, rotation des clés) : connexion de chaque rôle, liste fermée, email
  non vérifié, state, nonce et code falsifiés ou rejoués, jetons forgés, IdP injoignable
  ou lent, déconnexion puis rejeu du cookie, jeton CSRF périmé. Une réponse de l'IdP
  hors contrat à l'échange du code (corps JSON qui n'est pas un objet) donnait une
  erreur 500 : elle est désormais refusée avec le message sobre habituel, de même
  qu'un JSON imbriqué au-delà de ce que le décodeur accepte (découverte, JWKS, échange
  du code) et qu'un point d'accès mal formé annoncé par la découverte.
- **SSO de développement** (Keycloak local) : le realm `fdr-realm.DEV-ONLY.json` émet
  `email_verified` dans l'id_token (sans ce claim, toute connexion locale était
  refusée) ; `docker-compose.dev.yml` n'utilise plus les options d'hôte retirées de
  Keycloak 26 ; `scripts/check_sso_keycloak.py` (messages en français) vérifie en plus
  l'émetteur, la `redirect_uri`, PKCE, `state`, `nonce` et l'acceptation de la demande
  par Keycloak.

### Fonctionnalités

- **Usages des cas d'usage par projet** (table `BDD_UsagesProjets`) : pour chaque cas
  d'usage d'un projet, avancement, connectivités, solutions, départements, nom propre
  et description ; valeurs compilées au niveau du projet (colonnes formule) et
  affichées sur la fiche projet et la carte ; ajout guidé de plusieurs cas d'usage,
  création d'une solution depuis le formulaire, retrait d'un cas ajouté par mégarde
  (rien n'est supprimé dans Grist) — `MAINTENANCE.md` §F.
- **Habillage France Data Réseau** : titre « Cartographie Collaborative des projets
  Territoires Connectés et Durables (TCD) », logo FDR, pied de page.
- **Carte** : filtre thème → cas d'usage, aperçu complet d'une collectivité au clic,
  regroupement des marqueurs superposés, curseur d'avancement dans l'ordre de
  maturité, emojis des cas d'usage.
- **Interface (changements approuvés)** : affichage mobile réparé, contrastes WCAG,
  messages d'erreur distincts sur la carte avec « Réessayer », avertissement de saisie
  non enregistrée, police Inter auto-hébergée. Registre complet :
  `docs_architecture/ECARTS_UX_V1_V2.md`.

### Robustesse et sécurité

- **Accès à Grist** : délais bornés (lecture 10 s jamais relancée, échéance totale par
  appel), relances limitées aux lectures, pool de connexions borné, lecture unique par
  table, **mode dégradé** (dernière copie de moins d'une heure servie si Grist est en
  panne), verrous d'écriture par table pour les liaisons, cache invalidé aussi pour les
  tables dont des formules dépendent.
- **Socle HTTP** : taille des requêtes limitée (413), erreurs sobres en page ou en JSON
  (jamais de doc ID, d'URL Grist, de clé ni de trace), CSP stricte sans aucun script
  inline (garde-fou sur les sources), politique de cache (`no-store` des pages
  connectées), fichiers statiques versionnés, journaux masqués.
- **Matrices de sécurité** (CSRF, anti-IDOR, rôles) générées depuis les routes : toute
  nouvelle route doit y être classée ; alertes `TENTATIVE_IDOR` avec l'id du compte,
  jamais son email.
- **Dépendances** : `uv.lock` à jour, `pip-audit` sans aucune vulnérabilité connue.

### Déploiement et exploitation

- Image non-root, code en lecture seule, seul `/app/data` inscriptible (volume
  `fdr_data`), uv épinglé, version visible dans `/health`.
- `docker-compose.prod.yml` (nginx-proxy) : **`FORWARDED_ALLOW_IPS` désormais
  obligatoire** (IP ou sous-réseau de nginx-proxy) ; avec « * », la limitation de débit
  par IP était contournable. `VIRTUAL_HOST` obligatoire lui aussi. `read_only`, `init`,
  `pids_limit`, limites de ressources.
- CI : lint, typage, tests avec seuil de couverture, tests JavaScript, audit des
  dépendances ; l'image n'est publiée dans GHCR qu'après le succès des contrôles.
- Documentation remise à jour pour une équipe externe : `README.md` (SSO de
  développement), `.env.example`, `MAINTENANCE.md`, `05_DEPLOIEMENT.md`,
  `CHECKLIST_PASSATION_FNCCR.md`.

### Configuration (`.env`)

| Variable | Changement |
|---|---|
| `OIDC_ISSUER`, `OIDC_CLIENT_ID` | **obligatoires en production** |
| `GRIST_API_KEY`, `GRIST_DOC_ID`, `GRIST_SERVER_URL` | vides : **refus de démarrer en production** (une variable absente du `.env` est transmise vide par docker compose) |
| `APP_PUBLIC_URL` | **https hors localhost exigée en production** (refus de démarrer sinon) |
| `SECRET_KEY` | 32 caractères minimum en production |
| `AUDIT_CLE_EMPREINTE` | nouvelle : clé de l'empreinte des emails du journal d'audit (32 caractères minimum en production ; vide : dérivée de `SECRET_KEY`) |
| `SESSION_ABSOLUTE_MAX_AGE_SECONDS` | nouvelle : durée absolue d'une session (12 h) |
| `SESSIONS_REVOQUEES_FILE` | nouvelle : registre des sessions révoquées (`data/sessions_revoquees.json`, sous `/app/data` dans l'image) |
| `INSCRIPTION_OUVERTE` | nouvelle : `/inscription` fermée par défaut |
| `MAX_REQUEST_BYTES` | nouvelle : taille maximale d'une requête (256 Kio) |
| `GRIST_TIMEOUT_READ` | défaut ramené de 30 s à 10 s |
| `GRIST_TIMEOUT_TOTAL`, `GRIST_POOL_TIMEOUT`, `CACHE_STALE_MAX_SECONDS` | nouvelles : échéance totale d'un appel, attente du pool, âge maximal de la copie du mode dégradé |
| `FORWARDED_ALLOW_IPS`, `VIRTUAL_HOST` (compose) | **obligatoires** avec `docker-compose.prod.yml` (refus de démarrer sinon) |

### Prérequis Grist

Cette version attend, en plus du schéma de la version précédente, la table
`BDD_UsagesProjets` (`projet`, `cas_usage`, `nom`, `intitule`, `description`,
`avancement`, `connectivites`, `solutions`, `departements`) et les colonnes compilées
de `BDD_Projets` (`usages`, `connectivites_compilees`, `solutions_compilees`,
`departements_compiles`, `avancement_compile`, `region_compilee`). La colonne `emoji`
de `BDD_CasUsages` est facultative. Les modifications à appliquer au document Grist
cible sont décrites dans un document dédié, préparé à part ; elles se font par l'API,
jamais par l'interface, après sauvegarde, en ajout seulement. Contrôle :
`python -m scripts.check_grist_schema` doit répondre « Schéma Grist conforme ».
