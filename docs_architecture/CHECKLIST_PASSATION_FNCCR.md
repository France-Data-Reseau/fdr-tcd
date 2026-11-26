# Check-list de passation à la FNCCR

> Tout ce qui doit être fait ou vérifié avant de livrer l'application à la FNCCR
> (dépôt FNCCR, image GHCR, Keycloak de France Data Réseau). État au 25/11/2026,
> établi à partir du code de cette version (SSO seul mode de connexion). Cocher au fur
> et à mesure ; un point « fait » reste à **vérifier** sur l'environnement cible.

## 1. Mode de connexion : SSO OIDC seul (fait dans cette version)

- [x] Connexion par mot de passe retirée en entier, comme sur le dépôt de référence :
      route `POST /login` (répond 405), formulaire de `login.html` (template identique à
      celui du dépôt de référence : bouton SSO seul), `AUTH_MODE` et
      `AUTH_PASSWORDS_FILE`, service et script de définition des mots de passe, limites
      par email et plafond par compte, cookie « appareil connu », empreinte du hash en
      session, dépendance `argon2-cffi` (`uv.lock` relocké, `pip-audit` à 0), tests et
      documentation associés. Détail : [`CHANGELOG.md`](../CHANGELOG.md).
- [x] Conservé pour le SSO : durée absolue de session, registre des sessions révoquées
      (volume `/app/data`), déconnexion en POST avec jeton CSRF et `Clear-Site-Data`,
      contrôle de l'id_token par PyJWT, erreurs sobres, journal d'audit.
- [x] Limite de débit par IP sur `/auth/sso` et `/auth/callback` (20/min) ; refus de
      démarrer en production sans `OIDC_ISSUER` ni `OIDC_CLIENT_ID`.
- [ ] Volume monté sur `/app/data` (`fdr_data`, déclaré dans `docker-compose.yml`) :
      après une déconnexion, vérifier qu'aucun WARNING « Registre des sessions
      révoquées non écrit » n'apparaît dans les journaux (sinon la révocation est perdue
      à chaque redémarrage).

Contrôles rejoués sur cette version : `uv run ruff check app tests scripts`,
`uv run pyright`, `uv run pytest --cov` et `node --test tests/js/*.test.mjs` au vert
(`04_TESTS.md`).

## 2. Authentification FNCCR

- [ ] **Keycloak de France Data Réseau** : client déclaré avec la redirect URI
      `https://<hôte FNCCR>/auth/callback` ; `OIDC_ISSUER` (émetteur exact du realm),
      `OIDC_CLIENT_ID` (et `OIDC_CLIENT_SECRET` pour un client confidentiel) dans le
      `.env` ; `OIDC_REQUIRE_EMAIL_VERIFIED` à vrai. Les comptes de l'IdP (création,
      réinitialisation, double authentification) relèvent de son administrateur.
- [ ] **Algorithme de signature de l'id_token** : asymétrique (RS256 par défaut dans
      Keycloak ; PS* et ES* acceptés aussi). Un client réglé en HS256 (« ID Token
      Signature Algorithm ») est refusé par l'application (`02_AUTHENTIFICATION.md` §3)
      — à vérifier dans la configuration du client Keycloak FNCCR.
- [ ] **Nonce obligatoire** : fait (un id_token sans nonce ou avec un nonce faux est
      refusé, `tests/unit/test_correctifs_auth.py`) — à vérifier par un test de bout en
      bout contre le Keycloak FNCCR (connexion, retour sur `/auth/callback`, ouverture de
      session ; compte absent de `BDD_Utilisateurs` renvoyé sur `/login` avec message).
      Le même parcours est joué contre un IdP simulé à chaque exécution des tests
      (`tests/api/test_sso_bout_en_bout.py` : rôles, jetons falsifiés, rotation des
      clés, IdP injoignable ou lent).
- [ ] **Déconnexion** : locale seulement (comme le dépôt de référence) — la session
      Keycloak reste ouverte et un nouveau clic sur le bouton SSO reconnecte sans
      saisie. À décider (Victor / FNCCR) : propager la déconnexion à Keycloak (point de
      fin de session, redirect URI de retour à déclarer dans le client).
- [ ] **`INSCRIPTION_OUVERTE`** absent ou à `false` (défaut) : `/inscription` répond 404.
      Liste fermée : chaque utilisateur FNCCR a sa ligne `BDD_Utilisateurs`, avec l'email
      vérifié par l'IdP (`MAINTENANCE.md` §E).
- [ ] **Realm `fdr-realm.DEV-ONLY.json`** : développement local uniquement (compte de
      test aux identifiants publics). Ne jamais l'importer sur le Keycloak FNCCR ;
      décider s'il est retiré du dépôt livré.

## 3. Configuration de production

- [ ] **`ENVIRONMENT=production`** : posé par `docker-compose.prod.yml` — vérifier dans le
      journal de démarrage (« Démarrage : ENVIRONMENT=production, SSO=configuré … »).
- [ ] **`SECRET_KEY`** neuve, propre à la FNCCR, 32 caractères minimum, et
      **`AUDIT_CLE_EMPREINTE`** distincte (`SETUP_GRIST.md` §5).
- [ ] **`APP_PUBLIC_URL=https://<hôte>`** et variables Grist renseignées : en
      production, l'application refuse de démarrer avec une variable Grist vide ou
      une `APP_PUBLIC_URL` en http, vide ou sur localhost (valeur du modèle).
- [ ] **`FORWARDED_ALLOW_IPS` = IP (ou sous-réseau) de nginx-proxy** sur le réseau
      `lb_web`, dans le `.env` : exigé par `docker-compose.prod.yml` (refus de démarrer
      sans valeur). Vérifier ensuite que le journal d'audit porte l'adresse réelle des
      clients (`ip=`), pas celle du proxy (`05_DEPLOIEMENT.md` §2).
- [ ] **`pids_limit`** : 128 dans `docker-compose.prod.yml` (fait) ; avec `read_only`,
      `tmpfs /tmp`, `cap_drop: ALL`, `no-new-privileges`, `init` — vérifier par
      `docker inspect` sur la cible.
- [ ] **`FDR_APP_TAG`** sur une version semver, jamais `staging`.
- [ ] **Compte de service Grist dédié** à la FNCCR, Éditeur du seul document, durée de
      validité de 12 mois au plus, rotation documentée (`SETUP_GRIST.md`).
- [ ] Taille des requêtes plafonnée aussi côté nginx-proxy (`client_max_body_size`,
      256 Kio suffisent).

## 4. Données Grist

- [ ] **Modifications du schéma Grist attendues par cette version** : décrites dans un
      document dédié, préparé à part ; à appliquer par l'API (jamais l'interface), après
      sauvegarde, d'abord sur le document DEV/staging.
- [ ] **`migration_usages_projets` jouée sur le document DEV/staging** (sauvegarde
      préalable obligatoire, `MAINTENANCE.md` §F), puis démarrage de l'application sur ce
      document et **contrôle de l'absence de `CRITICAL`** dans les journaux
      (« Schéma Grist conforme ») ; `check_grist_schema` à 0. Ensuite seulement,
      facultatif : `emojis_cas_usages`.
- [ ] Rien n'est supprimé dans Grist (PROD en ajout seulement, `AGENTS.md` règle n°5).
- [ ] Vérifier que l'instance de pré-production FNCCR (image `staging`) ne lit pas le
      document PROD ; sinon, la repointer vers le document DEV ou l'arrêter (décision de
      Victor).
- [ ] Sauvegardes : quotidiennes, copiées hors du serveur, rétention définie (par exemple
      7 jours et 4 semaines), chiffrées, restauration testée sur un document non-PROD
      (`MAINTENANCE.md` §D). Le script `export_grist` écrit dans le dossier courant : dans
      un conteneur en lecture seule, le lancer avec `-w /tmp -e PYTHONPATH=/app`.
- [ ] Arrêt de la v1 : date fixée par Victor (fin de la coexistence décrite dans
      `COLONNES_A_SUPPRIMER_GRIST.md`).

## 5. CI et chaîne de livraison

- [x] **Publication GHCR conditionnée aux tests** (25/11/2026) : `docker-release.yml`
      n'est plus déclenché par un push ; le job `publication` de `ci.yml` l'appelle
      après le succès du job `verification` (lint, typage, tests et couverture, tests
      JavaScript), sur `main` ou une étiquette `v*`. À vérifier au premier push sur
      GitHub (la CI n'a pas encore tourné avec ce découpage).
- [ ] Protection de `main` et des tags `v*` (pas de push direct).
- [x] Bloc `permissions` minimal dans `ci.yml` (`contents: read` ; `packages: write`
      pour la seule publication) ; uv épinglé.
- [ ] Image de base épinglée par empreinte ; actions GitHub épinglées par SHA.
- [ ] Mise à jour Dependabot en attente intégrée.
- [ ] **Scan des dépendances** (`pip-audit`) : job `audit-dependances` de `ci.yml` en
      place, **vert au 25/11/2026** : 0 vulnérabilité connue, sans aucun
      `--ignore-vuln` (la bibliothèque OIDC non maintenue et ses dépendances vulnérables
      ont été remplacées par PyJWT, `02_AUTHENTIFICATION.md` §3 ; `argon2-cffi` est parti
      avec le mode mot de passe). Reste à décider (Victor) d'en faire un prérequis de
      `publication`, et à relancer l'audit avant chaque version. Commande locale
      équivalente :
      ```bash
      uv export --frozen --no-dev --no-emit-project --format requirements-txt -o requirements-audit.txt
      uvx --python 3.11 --from "pip-audit==2.9.0" pip-audit --disable-pip --require-hashes -r requirements-audit.txt
      ```
- [ ] **Scan de l'image** (Trivy), avant chaque version :
      ```bash
      trivy image --severity HIGH,CRITICAL ghcr.io/france-data-reseau/fdr-tcd:<version>
      ```

## 6. RGPD

- [ ] Mentions légales et politique de confidentialité (texte à fournir par Victor ou la
      FNCCR ; la page n'existe pas encore).
- [ ] Durées de conservation fixées : comptes, sauvegardes, journaux (dont le journal
      d'audit).
- [ ] Purge des comptes « En attente » jamais validés (procédure et fréquence).
- [ ] Registre des traitements tenu par la FNCCR.
- [x] Police Inter auto-hébergée (plus aucun appel à un service de polices tiers).

## 7. Exploitation

- [ ] Supervision externe de `/health`, échéance du certificat, alertes disque et
      `CRITICAL` (`05_DEPLOIEMENT.md` §5).
- [ ] Journal d'audit conservé hors du conteneur, 6 à 12 mois.
- [ ] Runbook de l'exploitant FNCCR complété à partir de `05_DEPLOIEMENT.md` §3 à §5 et
      de `MAINTENANCE.md` (commandes `docker compose … exec app`).

## 8. Documentation

- [x] **`AGENTS.md`**, section Authentification (SSO OIDC seul, aucun `AUTH_MODE`,
      `OIDC_ISSUER` et `OIDC_CLIENT_ID` obligatoires en production, parcours testé
      contre l'IdP simulé) et invariant mono-worker (compteurs de limitation de débit
      par IP, registre des sessions révoquées) : mis à jour (25/11/2026).
- [ ] **`AGENTS.md`**, règle absolue n°1 : cite encore le chemin de la v1 propre à son
      serveur (repris tel quel du dépôt de référence) — à reformuler avant la livraison.
- [x] **`MAINTENANCE.md`**, **`README.md`**, `.env.example`, `00` à `07` de
      `docs_architecture/`, `ECARTS_UX_V1_V2.md` : remis à jour pour le SSO seul et la
      cible nginx-proxy (25/11/2026).
- [ ] Docstrings périmées du code (hors du lot documentation du 25/11/2026) :
      `app/repositories/types.py` (« 12 tables », référence au kit hors dépôt,
      commentaire « legacy » faux pour `Extention`), `scripts/check_grist_schema.py`
      (référence à `SCHEMA_GRIST.md`), `scripts/extract_colonnes.py` et
      `scripts/export_grist.py` (listes de tables sans `BDD_UsagesProjets` ou
      `BDD_Regions`), en-têtes « Étape 2 / Étape 4 » de
      `collectivite_repository.py` et `projet_repository.py`.
- [ ] Guides utilisateur et administrateur : présents seulement sur la branche
      `origin/consolidation-sso` (avec les documents 10 à 13) — à relire et reporter.

## 9. Livraison au dépôt FNCCR (avant tout push)

- [x] **Historique livré** (26/11/2026) : voie 1, un seul commit au-dessus de `origin/main`. L'arbre de
      cette version est propre, mais son historique de travail depuis `origin/main`
      (`7399c4e`) contient des étapes propres à une autre instance : connexion par mot
      de passe ajoutée puis retirée, runbook et chemins de son serveur, messages de
      commit qui les citent. Deux voies :
      1. **un seul commit au-dessus de `origin/main`** (recommandé) :
         `git switch -c version-fnccr-livraison origin/main`, puis
         `git merge --squash version-fnccr`, puis, dans
         `docs_architecture/ECARTS_UX_V1_V2.md`, remplacer les empreintes `f601668`,
         `73be7e7`, `7d72796`, `1ca41bf`, `90aef8c`, `447cad1` et `76a4d0c` (absentes
         du dépôt FNCCR après la réécriture) par « version FNCCR du 25/11/2026 », et
         `git commit -F <message.txt>` avec un message rédigé à part, en français.
         **Jamais `git commit` seul** : l'éditeur s'ouvre sur le message pré-rempli
         par le squash (`.git/SQUASH_MSG`, plus de 1 200 lignes), qui reprend tous les
         messages de l'historique de travail : le valider livrerait exactement ce que
         le squash doit effacer. Contrôles : `git log origin/main..` ne compte qu'un commit ;
         `git diff version-fnccr` ne montre que ces empreintes ;
         `git log -1 --format=%B | grep -ciE 'fdr2|revorun|AUTH_MODE=password|OPERATIONS_VPS'`
         répond `0` ;
      2. **l'historique tel quel** : décision explicite de Victor, à noter ici. Elle
         livrerait aussi, dans les messages de commit, les étapes de l'autre instance.
