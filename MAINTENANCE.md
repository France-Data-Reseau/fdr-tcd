# MAINTENANCE — à lire avant de modifier ce projet

> Document destiné aux développeurs qui reprendront ce projet. Les règles
> ci-dessous ne sont pas des préférences de style : les enfreindre casse des
> mécanismes de sécurité ou des données de manière silencieuse. Complément :
> `AGENTS.md` (invariants), `docs_architecture/` (index dans le `README.md`),
> `docs_architecture/05_DEPLOIEMENT.md` (déploiement et exploitation de la
> plateforme).

Les commandes d'exploitation ci-dessous se lancent sur le serveur, dans le
dossier des fichiers compose, avec :

```bash
DC="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
```

## A. Le « secret de fabrication » : MONO-WORKER

L'application tourne avec **UN SEUL processus uvicorn** (pas de `--workers N`,
pas de réplique du conteneur). Quatre mécanismes critiques vivent **dans la
mémoire de ce processus** :

1. le **cache des tables Grist** (`app/repositories/cache.py`, TTL
   `CACHE_TTL_SECONDS`, 5 min par défaut) : lecture unique par table quand
   aucune copie fraîche n'existe, générations, invalidation par les écritures
   de `repositories/base.py`, copie de secours servie en mode dégradé ;
2. les **verrous d'écriture par table** (`app/repositories/base.py`) : ils
   sérialisent les séquences lecture → modification → écriture des RefList
   (aucune liaison écrasée par une écriture concurrente) ;
3. les **compteurs de limitation de débit** : slowapi par IP (`/auth/sso` et
   `/auth/callback`, `/inscription`, `/demande-modification`,
   `/api/cartographie/donnees` ; une IPv6 compte pour son préfixe /64). Une
   adresse bloquée se débloque seule à la fin de la fenêtre (une minute), ou
   tout de suite par un redémarrage du conteneur ;
4. le **registre des sessions révoquées** à la déconnexion
   (`app/core/revocation.py`) : consulté en mémoire à chaque requête, recopié
   dans `SESSIONS_REVOQUEES_FILE` (`/app/data/sessions_revoquees.json`) pour
   survivre à un redémarrage. Sans volume inscriptible sur `/app/data`
   (système de fichiers en lecture seule), il reste en mémoire seule (un
   WARNING au premier échec d'écriture) et les révocations sont perdues à
   chaque redémarrage. Volume : `fdr_data`, déclaré dans `docker-compose.yml`.
   Fichier illisible au démarrage (ERROR « Registre des sessions révoquées
   illisible ») : il est renommé en `sessions_revoquees.json.illisible-<date>`
   (à garder pour analyse, puis à supprimer). Les révocations qu'il portait
   sont perdues : la perte est notée dans `sessions_revoquees.json.perte`, et
   toute session ouverte avant elle est refusée, y compris après d'autres
   redémarrages, pendant la durée absolue d'une session (12 h) ; tout le
   monde doit se reconnecter une fois. Ne pas supprimer ce fichier `.perte` :
   il disparaît seul après ce délai (d'ici là, WARNING « perdu lors d'un
   démarrage précédent » à chaque démarrage). Aucune autre action n'est
   nécessaire. Même ERROR
   avec « (PermissionError) » ou une autre erreur système et « fichier laissé
   en place » : le dossier `/app/data` n'est pas accessible à l'utilisateur
   du conteneur (uid 1000), par exemple un montage créé par root en 0700.
   L'application fonctionne (révocations en mémoire seule) ; rendre le
   dossier à l'uid 1000 puis redémarrer.

**Si vous passez à plusieurs workers ou répliques**, ces mécanismes
casseront de manière asynchrone et aléatoire : données périmées servies après
une écriture, liaisons RefList écrasées, limites de débit inopérantes,
cookie copié encore accepté après une déconnexion. Le passage à N workers
exige d'introduire un magasin partagé (Redis) pour les quatre — c'est un
chantier, pas un réglage.

L'absence de Redis est un **choix délibéré** : à l'échelle de l'application
(~260 collectivités, ~10 utilisateurs), un process unique suffit largement,
et chaque service en moins sur le serveur est un service qu'on n'exploite pas.

Verrous en place : `CMD` du Dockerfile sans `--workers`, note dans AGENTS.md,
`mem_limit` dans le compose.

## B. Migration / changement de domaine

Si l'application change de nom d'hôte :

1. **`.env` à modifier** (sur le serveur, `chmod 600`) :
   - `APP_PUBLIC_URL` — **critique** : la redirect URI du SSO
     (`<APP_PUBLIC_URL>/auth/callback`) est construite EXCLUSIVEMENT depuis
     cette variable, jamais depuis le header Host (anti-empoisonnement). La
     redirect URI déclarée dans le client OIDC du Keycloak doit suivre, sinon
     plus personne ne peut se connecter. En https et hors localhost, sinon
     l'application refuse de démarrer. L'application n'envoie aucun email.
   - `VIRTUAL_HOST` (repris pour `LETSENCRYPT_HOST` par
     `docker-compose.prod.yml`) : nom d'hôte servi par nginx-proxy.
   - `SECRET_KEY` peut rester inchangée. La changer déconnecte tout le monde
     (procédure : [`SETUP_GRIST.md`](SETUP_GRIST.md) §5).
2. **DNS** : enregistrement A vers le serveur AVANT le premier démarrage
   (certificat Let's Encrypt du premier coup).
3. **Recréer le conteneur** (`$DC up -d --force-recreate app`) : nginx-proxy
   et son compagnon Let's Encrypt lisent `VIRTUAL_HOST` / `LETSENCRYPT_HOST`.
4. **Livraison** : la CI publie l'image dans GHCR ; la plateforme la tire
   ([`05_DEPLOIEMENT.md`](docs_architecture/05_DEPLOIEMENT.md) et
   [`CHECKLIST_PASSATION_FNCCR.md`](docs_architecture/CHECKLIST_PASSATION_FNCCR.md)).

## C. Lexique des dettes techniques ASSUMÉES (ne pas « corriger »)

| Dette | Explication | Si vous y touchez |
|---|---|---|
| **« Extention »** (sic) | Valeur de droit présente telle quelle dans les données Grist (`BDD_Utilisateurs.droits`), écrite par la « Demande de modification » d'un Lecteur. L'orthographe est volontairement conservée — constante `DROIT_EXTENTION` dans `app/repositories/types.py`. | Corriger l'orthographe dans le code SANS migrer les données casse silencieusement les contrôles d'accès des utilisateurs concernés. |
| **Droits hérités → français** | Le document peut encore contenir `Administrator`, `Editor`, `Viewer`, `Pending` et `Visiteur`. L'app les **traduit à la lecture** (`utilisateur_repository._normalise` : `Viewer` et `Visiteur` → `Lecteur`) et n'écrit QUE les valeurs françaises attribuables (`Administrateur`, `Editeur`, `Lecteur`, `En attente`). | Supprimer la normalisation rend invisibles les utilisateurs porteurs d'une valeur héritée. Nettoyage ponctuel possible via l'API (jamais l'interface Grist), avec l'accord de Victor. |
| **Champs formule jamais écrits** | `BDD_Collectivites` : `num_dep`, `region`. `BDD_Projets` : `themes`, `partenaires`, `cas_usages`, `region` et les colonnes compilées (`usages`, `connectivites_compilees`, `solutions_compilees`, `departements_compiles`, `avancement_compile`, `region_compilee`). `BDD_UsagesProjets.intitule`. Les colonnes `projets` de recherche inverse (`BDD_Departements`, `BDD_Solutions`). Tous sont signalés dans `repositories/types.py`. | Les envoyer dans un PATCH provoque une erreur Grist (ou pire, selon les versions). |
| **Colonnes historiques v1 de `BDD_Projets`** | `avancement`, `connectivites`, `solutions`, `region` ne sont plus écrites par la V2 : elles servent de repli aux colonnes compilées pour les projets sans usage, et la v1 les lit encore. | Les supprimer casserait la v1 et le repli (voir `COLONNES_A_SUPPRIMER_GRIST.md`). |
| **CSP : `unsafe-inline` pour les STYLES uniquement** | Les templates v1 (conservés iso-UX) utilisent massivement des attributs `style=""`. Les **scripts**, eux, sont 100 % externalisés (`static/js/`) et la CSP n'autorise AUCUN script inline. Polices : `font-src 'self'` (Inter auto-hébergée). | Ajouter un `<script>` inline dans un template ne fonctionnera pas (CSP), et `tests/unit/test_garde_fou_csp.py` le refuse. C'est voulu : créez un fichier sous `static/js/` et versionnez-le avec `version_statique()`. |

## D. Évolutions du schéma Grist

**Règle n°1 : ne jamais modifier le schéma via l'INTERFACE Grist** (changer le
type ou la cible d'une colonne par l'interface EFFACE les données ; via
l'API, elles sont préservées). Toute migration = script API + sauvegarde
préalable.

**Règle n°2 : Grist PROD en ajout seulement** — nouvelles tables, colonnes
et lignes, avec l'accord de Victor ; jamais de suppression de données ni de
colonnes. Chaque script se joue d'abord sur le document **DEV/staging**, puis
sur la PROD (partagée avec la v1).

**Avant de brancher cette version sur un document Grist**, y appliquer les
modifications de schéma qu'elle attend (décrites dans un document dédié,
préparé à part) : le contrôle ci-dessous doit répondre « Schéma Grist
conforme ».

**Vérifier la conformité** à tout moment (là où vivent les vraies clés, donc
dans le conteneur) :
```bash
$DC exec app python -m scripts.check_grist_schema   # 1 si divergence, 2 si vérification impossible
```
Le même contrôle tourne au démarrage de l'app, puis toutes les 6 h (journal
`CRITICAL` si une table ou colonne attendue a disparu — et seulement dans ce
cas). Une erreur HTTP de Grist pendant le contrôle n'est PAS une divergence :
`WARNING « Vérification du schéma Grist impossible (… HTTP 500) »` (panne
passagère, nouvel essai au cycle suivant), ou `ERROR` sur 401/403 (clé API
refusée) et 404 (document introuvable). Le schéma attendu vit
dans `scripts/check_grist_schema.py` (`SCHEMA_ATTENDU`) : il vérifie la
présence des colonnes, pas leur type ni leurs formules.

**Marche à suivre pour AJOUTER un champ** (ex. un champ sur la fiche projet) :
1. Ajouter la colonne dans Grist, par l'API (avec l'accord de Victor).
2. `app/repositories/types.py` : l'ajouter au TypedDict de la table
   (+ `SCHEMA_ATTENDU` du script si l'app en dépend).
3. `app/services/types.py` : l'ajouter au modèle Pydantic du formulaire
   (types, longueur max, `HttpUrl` si c'est une URL).
4. Le service concerné (`app/services/*_service.py`) : l'ajouter à la liste
   blanche `_fields()` — rien n'est écrit vers Grist hors de ces listes.
5. La route (`app/api/*.py`) : ajouter le paramètre `Form(...)`.
6. Le template : ajouter le champ HTML.
7. Les tests : cas nominal + rejet de valeur invalide.

**Retirer une colonne** : jamais sur la PROD (règle n°2). Si Victor le décide
un jour, suivre les prérequis de
[`COLONNES_A_SUPPRIMER_GRIST.md`](COLONNES_A_SUPPRIMER_GRIST.md) — en premier
lieu, la retirer de `SCHEMA_ATTENDU`.

### Sauvegardes

Le `.env` LOCAL ne contient que des clés factices (les tests simulent Grist) :
une sauvegarde se fait **dans le conteneur de production**, qui porte les
vraies clés. Le conteneur est en lecture seule : seul `/tmp` (tmpfs de
64 Mo) est inscriptible, et `docker cp` ne lit pas un tmpfs — les fichiers
sont rapatriés par `exec … tar` ou `cat` (toujours avec `-T` : sans lui, un
pseudo-terminal corrompt le binaire).

1. **Avant un script d'écriture** : l'option `--sauvegarde <fichier>` des
   scripts `migration_usages_projets` et `emojis_cas_usages` télécharge le
   document complet (`.grist`) AVANT toute écriture ; `--appliquer` la rend
   obligatoire. Le chemin suit **immédiatement** l'option (sinon le nom de
   l'option suivante est pris pour un nom de fichier). Commandes : §F.
2. **Sauvegarde seule** (document `.grist` complet + un classeur `.xlsx` par
   table) :
   ```bash
   $DC exec -T -w /tmp -e PYTHONPATH=/app app python -m scripts.export_grist
   mkdir -p sauvegardes_grist
   $DC exec -T app tar -C /tmp -cf - exports_grist | tar -C sauvegardes_grist -xf -
   $DC exec -T app rm -rf /tmp/exports_grist
   ```
   Les fichiers sont horodatés par le script (`fdr_AAAAMMJJ_HHMM.grist`).
   Descendre ensuite une copie HORS du serveur : à faire à chaque fois.
3. **Restauration** (procédure écrite, **non testée** à ce jour — à éprouver
   sur un document non-PROD) : importer le `.grist` comme nouveau document
   dans Grist, le partager en Éditeur avec le compte de service, vérifier
   `check_grist_schema` contre lui
   (`$DC exec -e GRIST_DOC_ID=<nouveau> app python -m scripts.check_grist_schema`),
   puis basculer `GRIST_DOC_ID` dans le `.env` et recréer le conteneur
   (`$DC up -d --force-recreate app`). La v1 lit le même document PROD : sa
   bascule ne relève pas de cette application (règle absolue n°1 d'`AGENTS.md`).

Aucune sauvegarde automatique n'existe à ce jour (rétention, copie hors du
serveur, contrôle d'intégrité : à organiser).

## E. Intégrer un utilisateur

La plateforme fonctionne en **liste fermée** : un compte = une ligne de
`BDD_Utilisateurs`, créée par un administrateur. L'identité est prouvée par
le SSO (Keycloak de France Data Réseau) ; l'application n'envoie aucun
email : prévenir la personne par un autre canal.

1. **Créer la ligne `BDD_Utilisateurs`** dans Grist : `email` (clé de
   correspondance, casse indifférente), `prenom`, `nom`, `organisation`,
   `droits` (`Administrateur`, `Editeur` ou `Lecteur`) et, pour un Éditeur,
   `collectivite` (sinon `/contribution` lui répond « aucune collectivité »).
   Saisir directement dans Grist est une écriture de données, pas une
   modification de schéma. Le compte est vu par l'application sous 5 min
   (cache `CACHE_TTL_SECONDS`).
2. **Compte de l'IdP** : la personne se connecte avec son compte du Keycloak
   de France Data Réseau ; l'email que l'IdP déclare vérifié doit être celui
   de la ligne. Sans compte dans l'IdP, le faire créer par son administrateur
   (l'application ne gère aucun secret de connexion). Sans ligne
   `BDD_Utilisateurs`, la connexion revient sur `/login` avec le message
   « Votre compte n'est pas encore autorisé sur la plateforme ».
3. Ensuite, les droits se changent dans la console `/admin` (journal d'audit
   `DROITS_MODIFIES`). Un administrateur ne peut pas se rétrograder lui-même.

**Retirer un accès** : passer la ligne en `En attente` (effet sous 5 min ;
depuis la console `/admin`, effet immédiat) et, si nécessaire, terminer les
sessions de la personne côté Keycloak.
**Exception — panne de Grist** : le mode dégradé sert la dernière copie de
`BDD_Utilisateurs` (moins d'une heure) ; un retrait fait dans l'interface
Grist juste avant une panne peut donc ne prendre effet qu'au retour de Grist
(au plus 1 h après la dernière lecture réussie). Pour couper un accès
immédiatement pendant une panne : redémarrer le conteneur (copie de secours
vidée — toutes les pages en 503 jusqu'au retour de Grist).

**`INSCRIPTION_OUVERTE`** (défaut `false`) : `/inscription` répond 404. À
`true`, le formulaire public de demande d'accès revient (comptes créés
« En attente », à valider dans `/admin`, aucune notification envoyée). Ne
l'ouvrir qu'avec l'accord de Victor : c'est un point d'entrée anonyme.

## F. Usages par projet (`BDD_UsagesProjets`)

**Modèle.** Une ligne de `BDD_UsagesProjets` = un cas d'usage mis en œuvre
dans un projet (couple `projet` ↔ `cas_usage`), avec ses propres
`departements`, `solutions`, `connectivites`, `avancement` (5 crans, ordre de
`AVANCEMENTS`), un `nom` propre au projet (vide = nom du cas d'usage) et une
`description`. La ligne est créée dès que le cas d'usage est lié au projet ;
si cette création échoue, le cas apparaît « À compléter » et la ligne est
créée à l'enregistrement de son formulaire (`/projet/{id}/usage/{cas_id}`).
**Retirer** un cas d'usage (`/projet/{id}/usage/{cas_id}/retirer`) le délie
du projet sans rien supprimer : la ligne d'usage est conservée, ignorée par
la compilation, et retrouvée si le cas est lié de nouveau.

**Compilation.** Colonnes formule de `BDD_Projets` (jamais écrites) :
`usages` (lignes du projet), `connectivites_compilees` et
`solutions_compilees` (union sur les usages), `departements_compiles`
(départements du projet + ceux des usages), `avancement_compile` (l'usage le
plus avancé), `region_compilee` (régions des départements compilés). Seuls
comptent les usages dont le cas d'usage est toujours lié au projet.

**Repli.** Un projet sans usage affiche ses valeurs historiques v1
(`connectivites`, `solutions`, `avancement`). Le premier usage d'un projet qui
n'a **jamais** eu de ligne d'usage reprend ces valeurs ; ensuite, un nouvel
usage part vide. Limite connue : retirer le **dernier** cas d'usage d'un
projet fait réapparaître ses valeurs historiques (figées le 23/11/2026).

**Coexistence avec la v1.** La v1 lit et écrit encore les colonnes
historiques. Pour un projet qui a des usages, l'avancement, les
connectivités et les solutions modifiés dans la v1 ne sont plus pris en
compte par la V2 ; les saisies par usage de la V2 n'apparaissent pas dans la
v1. Accepté jusqu'à l'arrêt de la v1.

**Commandes** (dans le conteneur, qui porte les variables `GRIST_*` ; ordre :
migration d'abord, puis emojis, facultatif) :
```bash
# 1. Migration : à blanc (aucune écriture), puis exécution avec sauvegarde
$DC exec app python -m scripts.migration_usages_projets
$DC exec app python -m scripts.migration_usages_projets --appliquer --sauvegarde /tmp/avant-usages.grist
#    options : --maj-formules (formules compilées à jour), --controle-complet
#    (contrôle compilé == historique sur tous les projets) ; code retour 1 si écart
# 2. Rapatrier la sauvegarde hors du conteneur, puis l'y effacer
$DC exec -T app cat /tmp/avant-usages.grist > sauvegardes_grist/BDD_TCD-avant-usages-AAAAMMJJ.grist
$DC exec -T app rm -f /tmp/avant-usages.grist
# 3. Contrôle du schéma : « Schéma Grist conforme » attendu
$DC exec app python -m scripts.check_grist_schema
# 4. Facultatif : colonne « emoji » de BDD_CasUsages (ne remplit que les cellules vides)
$DC exec app python -m scripts.emojis_cas_usages
$DC exec app python -m scripts.emojis_cas_usages --appliquer --sauvegarde /tmp/avant-emojis.grist
```
Les scripts sont relançables : table, colonnes et usages déjà présents sont
ignorés. Sur le document PROD, la migration a été appliquée le 23/11/2026 ;
tout autre document (DEV/staging compris) doit la recevoir avant d'être
branché sur cette version.

## G. Vérification avant toute livraison

```bash
uv run ruff check app tests scripts && uv run pyright && uv run pytest --cov
node --test tests/js/*.test.mjs   # tests JavaScript (pytest les lance aussi si Node est présent)
```
(Si `uv` n'est pas dans le PATH, l'appeler par son chemin complet ou par
`python -m uv`.) `--cov` fait échouer la suite sous le seuil de couverture de
`pyproject.toml`. Rien ne part en production sans cette séquence au vert ; la
CI la rejoue à chaque push et ne publie l'image GHCR qu'après son succès
(`main` → `staging`, étiquette `v*` → `latest` et semver). Déploiement,
vérifications et retour arrière :
[`05_DEPLOIEMENT.md`](docs_architecture/05_DEPLOIEMENT.md).
