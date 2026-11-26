# Authentification — SSO OIDC uniquement

> **Document de conception historique (juin 2026), complété en novembre 2026 — l'état
> réel est décrit dans [`AGENTS.md`](../AGENTS.md) (droits, liste fermée), le
> [`README.md`](../README.md) (SSO de développement) et
> [`CHECKLIST_PASSATION_FNCCR.md`](CHECKLIST_PASSATION_FNCCR.md).** Les §1 à §6 sont à
> jour du code au 25/11/2026.

> Mise a jour : 2026-06-13
> Cette application utilise desormais un seul mode d'authentification :
> SSO OIDC (Authorization Code + PKCE S256).

## 1. Decision actuelle

- Seul mode de connexion : SSO OIDC (Keycloak de France Data Réseau). Pas
  d'interrupteur de mode : le SSO est actif dès que `OIDC_ISSUER` et `OIDC_CLIENT_ID`
  sont renseignés, et l'application refuse de démarrer en production sans eux.
- Le login applicatif par mot de passe est retiré : aucun formulaire d'identifiants,
  pas de `POST /login` (405), aucun secret de connexion stocké par l'application.
- Le login par magic link est retiré : l'application n'envoie aucun email.
- Le point d'entree utilisateur est la page login, qui demarre ensuite le flux OIDC.
- Le role applicatif reste resolu via BDD_Utilisateurs (email comme cle de correspondance).
- Liste fermée : les comptes sont créés par un administrateur (`MAINTENANCE.md` §E).

## 2. Flux d'authentification

1. L'utilisateur ouvre la page login.
2. L'utilisateur clique sur le bouton SSO.
3. L'application appelle /auth/sso.
4. Le service OIDC genere state, nonce et PKCE (code_verifier/code_challenge S256).
5. Redirection vers l'IdP France Data Réseau.
6. L'IdP renvoie vers /auth/callback avec le code d'autorisation.
7. L'application echange le code (avec code_verifier), valide l'id_token, verifie email_verified.
8. Si l'email est connu dans BDD_Utilisateurs, ouverture de session.
9. Sinon, retour a la page login (liste fermee : comptes crees par un administrateur ;
   /inscription repond 404 tant que INSCRIPTION_OUVERTE vaut false).

## 3. Invariants de securite

- PKCE S256 actif.
- state et nonce verifies.
- Session regeneree a la connexion.
- Email non verifie cote IdP refuse.
- Messages d'erreur sobers (pas de details techniques sensibles).
- En cas d'indisponibilite OIDC au demarrage du flux, retour vers login avec message utilisateur, sans 500.
- Nonce obligatoire dans l'id_token ; state, nonce et verifier à usage unique ; jetons
  (CSRF, state, nonce) comparés à temps constant sur des octets (un jeton non ASCII
  donne un refus propre, jamais une 500).
- **Validation de l'id_token** (`app/services/oidc_service.py`, PyJWT ; avant le
  25/11/2026 : bibliothèque non maintenue, retirée pour ses dépendances vulnérables
  sans correctif) :
  - signature vérifiée avec la clé publique de l'IdP désignée par le `kid` de l'en-tête,
    prise dans le JWKS (`jwks_uri` de la découverte `.well-known/openid-configuration`) ;
    clés de chiffrement (`use` ≠ `sig`) écartées ; sans `kid`, accepté seulement si le
    JWKS ne contient qu'une clé de signature ;
  - **algorithmes asymétriques seulement** (RS256/384/512, PS256/384/512,
    ES256/384/512), et parmi ceux que l'IdP annonce
    (`id_token_signing_alg_values_supported`, RS256 s'il n'en annonce aucun) : `none`
    et HS* sont toujours refusés (pas de confusion d'algorithme avec la clé publique) ;
    l'algorithme de l'en-tête doit être celui de la clé (`alg` du JWK, type de clé) ;
  - `iss` = `OIDC_ISSUER` (égalité stricte), `aud` contient `OIDC_CLIENT_ID` ; `exp`,
    `iat` (pas dans le futur) et `nbf` contrôlés avec une **tolérance d'horloge de
    60 s** ; `iss`, `sub`, `aud`, `exp`, `iat` obligatoires ; `azp` (partie autorisée),
    s'il est présent, égal à `OIDC_CLIENT_ID`, et exigé quand `aud` cite plusieurs
    clients (OpenID Connect Core §3.1.3.7) : un jeton délivré à un autre client est
    refusé même si `aud` cite aussi le nôtre ; puis nonce, email et `email_verified`
    comme ci-dessus ;
  - découverte et JWKS en cache 300 s ; **rotation des clés** : un `kid` inconnu
    provoque un seul rechargement du JWKS (au plus une tentative toutes les 10 s,
    échouée ou non), puis refus ;
  - **téléchargements partagés** : les appels simultanés (callbacks à cache froid,
    jetons à `kid` inconnu, `/auth/sso` au moment où la découverte expire) attendent
    le téléchargement déjà en cours, résultat ou erreur, au lieu d'en lancer un chacun ;
    un appel abandonné (client parti) ne l'annule pas pour les autres. Pas de verrou :
    le téléchargement en cours et les caches ne sont lus et posés que depuis la boucle
    d'événements (mono-worker), sans attente intermédiaire, et les caches sont toujours
    remplacés d'un bloc ;
  - appels à l'IdP asynchrones (httpx) : un IdP lent ne gèle pas la boucle
    d'événements ; chaque appel (découverte, JWKS, **échange du code**) est borné
    (10 s par opération, 15 s au total, corps de la réponse compris : une réponse
    livrée au goutte-à-goutte ne retient pas le callback) et aucune redirection n'est
    suivie ;
  - un IdP injoignable (découverte ou JWKS indisponible, invalide ou trop lent) est
    journalisé à part (« IdP injoignable »), distinct d'un jeton invalide (« id_token
    invalide (<nom de l'erreur>) ») ; jamais de jeton, d'URL ni de trace au journal
    (le logger `httpx`, qui écrit sinon chaque requête en INFO avec son URL, est
    relevé au niveau WARNING : `app/core/journaux.py`) ;
  - une réponse de l'IdP hors contrat est refusée sobrement, jamais par une erreur
    500 : corps JSON qui n'est pas un objet, JSON imbriqué au-delà de la limite de
    récursion du décodeur (découverte, JWKS, échange du code), point d'accès de la
    découverte mal formé (schéma autre que http(s), hôte absent, syntaxe invalide :
    rejeté dès la découverte, « momentanément indisponible »).
- Durée absolue de session : `SESSION_ABSOLUTE_MAX_AGE_SECONDS` (12 h par défaut) depuis
  la connexion, en plus de l'inactivité (`SESSION_MAX_AGE_SECONDS`).
- Déconnexion en POST avec jeton CSRF ; `GET /logout` ne déconnecte plus (retour à l'accueil).
  Un jeton périmé (onglet chargé avant une reconnexion) est toléré seulement si le
  navigateur atteste que le formulaire vient de l'application (`Sec-Fetch-Site:
  same-origin`, ou `Origin` égale à `APP_PUBLIC_URL`) ; sinon 403. La déconnexion
  **révoque** la session côté serveur (identifiant aléatoire de session inscrit au
  registre `SESSIONS_REVOQUEES_FILE`) : une copie du cookie n'est plus acceptée — tant
  que le processus tourne, et après un redémarrage seulement si ce fichier est
  inscriptible (volume sur `/app/data`) ; sinon une copie redevient valide si le
  redémarrage a lieu moins d'une heure après sa dernière utilisation, jusqu'à 12 h après
  la connexion. Un registre **illisible** au démarrage (fichier tronqué ou corrompu) est
  signalé aussitôt (ERROR), mis de côté (`<nom>.illisible-<horodatage>`, jamais écrasé)
  et l'application échoue **fermé** : toute session ouverte avant le démarrage est
  refusée (`SESSION_EXPIREE motif=registre_illisible`, reconnexion de tous). La perte
  est **notée** à côté du registre (`<nom>.perte`, instant à partir duquel les sessions
  sont acceptées) avant la mise de côté : l'échec fermé vaut aussi aux redémarrages
  suivants, qui trouvent le fichier d'origine absent ou réécrit avec les seules
  nouvelles révocations, jusqu'à ce que la durée absolue d'une session
  (`SESSION_ABSOLUTE_MAX_AGE_SECONDS`) se soit écoulée depuis la perte ; la note est
  alors supprimée. Si elle ne peut pas être écrite, le fichier illisible reste en
  place et porte la perte au redémarrage suivant ; une note illisible fait échouer
  fermé depuis le démarrage en cours (ERROR). Un registre
  **inaccessible** (`stat` en échec autre que « absent » : dossier `/app/data` que
  l'utilisateur du conteneur ne peut pas traverser, erreur d'un volume réseau) est
  traité de même, le fichier laissé en place et jamais réécrit : aucune exception ne
  sort du registre, connexion et déconnexion fonctionnent (révocations en mémoire). La réponse
  porte aussi `Clear-Site-Data: "cache"` (la carte, seule page connectée cachable,
  n'est plus réaffichée par un retour arrière).
- Reconnexion : la session que remplace une nouvelle connexion est révoquée elle aussi
  (une copie de son cookie n'est plus acceptée). `/auth/sso` avec une session valide
  renvoie à l'accueil sans démarrer de flux, comme `/login` : une page tierce qui y
  envoie le navigateur (le cookie `SameSite=Lax` part sur une navigation de premier
  niveau) ne peut plus provoquer de reconnexion silencieuse, qui changeait la session
  et son jeton CSRF (formulaires des autres onglets refusés).
  **Déconnexion locale seulement** (comme le dépôt de référence) : la session ouverte
  chez l'IdP n'est pas fermée ; tant qu'elle dure, un nouveau clic sur « Se connecter
  avec France Data Réseau » reconnecte le même compte sans saisie (constaté sur le
  parcours de bout en bout). Sur un poste partagé, fermer aussi la session de l'IdP.
  Propager la déconnexion à l'IdP (point de fin de session) est une décision à prendre
  (`CHECKLIST_PASSATION_FNCCR.md` §2).
- Limite de débit par IP sur `/auth/sso` et `/auth/callback` : 20 requêtes par minute
  et par adresse (`LIMITE_SSO`, une IPv6 compte pour son préfixe /64) ; au-delà, page
  « Trop de tentatives » (429, `Retry-After`). L'adresse est celle que transmet
  nginx-proxy (`FORWARDED_ALLOW_IPS`, voir `05_DEPLOIEMENT.md`).
- Journal d'accès (uvicorn) : la query string y est masquée (`?<masqué>`,
  `FiltreAccesSansRequete`, `app/core/journaux.py`) ; le code d'autorisation, le `state`
  et le `session_state` du retour sur `/auth/callback` n'y sont jamais écrits.
- Journal d'audit (logger `audit`) : LOGIN_OK, LOGIN_ECHEC (`mode=oidc`, motif `idp` ou
  `compte_absent`), LOGOUT, SESSION_EXPIREE, DROITS_MODIFIES — jamais l'email en clair :
  empreinte HMAC-SHA256 à
  clé (`AUDIT_CLE_EMPREINTE`, à défaut dérivée de `SECRET_KEY`), tronquée à 16
  caractères (voir `app/core/audit.py`). Sans la clé, l'empreinte ne se recalcule pas :
  la recherche des lignes d'un compte se fait DANS le conteneur
  (`docker compose exec app python -c "from app.core.audit import empreinte_email;
  print(empreinte_email('prenom.nom@exemple.fr'))"`). Ne jamais transmettre la clé avec
  des journaux exportés. Changer la clé rompt la continuité des recherches dans les
  journaux antérieurs : noter la date du changement. Les journaux restent des données
  personnelles pseudonymisées (IP, id des comptes dans LOGIN_OK, AUDIT_ECRITURE,
  DROITS_MODIFIES) : durée de conservation et accès restreint s'appliquent.

## 4. Configuration

Variables principales :

- APP_PUBLIC_URL (en production : https hors localhost, refus de démarrer sinon)
- OIDC_ISSUER (obligatoire en production)
- OIDC_CLIENT_ID (obligatoire en production)
- OIDC_CLIENT_SECRET (optionnel pour un client public)
- OIDC_REQUIRE_EMAIL_VERIFIED (vrai par défaut)

Notes :

- Le SSO est actif dès que OIDC_ISSUER et OIDC_CLIENT_ID sont renseignés. Hors
  production, vides, la page de connexion indique qu'aucun moyen de connexion n'est
  configuré ; en production, l'application refuse de démarrer.
- OIDC_ISSUER est l'émetteur exact des jetons (`iss`, comparaison stricte), sans « / »
  final : pour Keycloak, `https://<hôte>/realms/<realm>`.
- Les redirect URI doivent etre coherentes entre APP_PUBLIC_URL et la configuration client de l'IdP.
- En client public, OIDC_CLIENT_SECRET peut rester vide.

## 5. Roles applicatifs

BDD_Utilisateurs reste la source de verite des droits.

- Administrateur
- Editeur
- Lecteur (attribuable ; peut demander à devenir Éditeur)
- Extention (sic — état « demande en cours », écrit par la demande de modification)
- En attente
- Visiteur : valeur héritée, lue comme Lecteur, jamais écrite

Le role n'est pas derive de l'IdP, il est applique par l'application apres mapping email.
Détail et matrice d'accès : `AGENTS.md`, section Droits.

## 6. Points operationnels

- Le SSO depend de la disponibilite de l'IdP. Les mots de passe des utilisateurs, leur
  réinitialisation, la double authentification éventuelle et le verrouillage des comptes
  relèvent de l'IdP (Keycloak), pas de l'application.
- Le runbook de depannage doit couvrir : metadata OIDC inaccessible, redirect URI invalide, horloge systeme desync.
- Les tests couvrent le chemin nominal, les erreurs de callback, et le mode client public PKCE.
- Session volée (cookie copié) : la déconnexion révoque la session courante, une
  reconnexion la session qu'elle remplace (la copie du cookie n'est plus acceptée ;
  après un redémarrage, seulement si
  `SESSIONS_REVOQUEES_FILE` est inscriptible — volume sur `/app/data`). Poste compromis ou
  session restée ouverte ailleurs : passer le compte « En attente » dans
  BDD_Utilisateurs coupe l'accès sous 5 min (cache ;
  pendant une panne de Grist, voir `MAINTENANCE.md` §E), et terminer ses sessions
  côté Keycloak (sinon un nouveau passage par le SSO le reconnecte sans saisie dès
  que le compte est réactivé).
  Pour invalider TOUTES les sessions : nouvelle `SECRET_KEY` dans le `.env`, puis
  recréation du conteneur (`--force-recreate` : un simple `docker restart` ne relit pas
  le `.env`) — tout le monde se reconnecte (`SETUP_GRIST.md` §5). Dans tous les cas, une session
  expire au plus tard `SESSION_ABSOLUTE_MAX_AGE_SECONDS` après la connexion.
