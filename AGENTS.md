# Règles du projet — FNCCR Cartographie TCD V2

Application FastAPI/Jinja2 dont la base de données est un document **Grist**
(13 tables `BDD_*`, accès via pygrister, liste ci-dessous). Index de la
documentation : [`README.md`](README.md). Architecture et décisions :
`docs_architecture/`. Schéma Grist de référence : `SCHEMA_ATTENDU` dans
[`scripts/check_grist_schema.py`](scripts/check_grist_schema.py) et les
TypedDicts de [`app/repositories/types.py`](app/repositories/types.py)
(le kit d'origine `KIT_REBUILD_V2/SCHEMA_GRIST.md` est **hors dépôt**).

## Règles absolues

1. **Ne jamais toucher** à l'app v1 (`fdr.revorun.eu`, service Docker `fdr`,
   `~/stack/app_form_fnccr` sur le VPS).
2. **Ne jamais modifier le schéma Grist** sans accord explicite de Victor.
   Toute migration passerait par l'API, jamais par l'interface (elle EFFACE les données).
3. **Aucun secret en dur** — tout vient du `.env` (voir `.env.example`).
4. **UX/UI strictement identique à la v1** (`KIT_REBUILD_V2/reference_ui/`, hors dépôt).
   Tout changement visuel = à proposer à Victor, jamais imposé.
   Les écarts déjà validés par Victor sont tenus dans
   [`docs_architecture/ECARTS_UX_V1_V2.md`](docs_architecture/ECARTS_UX_V1_V2.md).
5. **Grist PROD : modifications en ajout seulement, jamais de suppression de
   données ou de colonnes** (décision de Victor, novembre 2026). Ajouts permis,
   avec son accord : tables, colonnes, lignes. Les suppressions envisagées sont
   seulement listées dans [`COLONNES_A_SUPPRIMER_GRIST.md`](COLONNES_A_SUPPRIMER_GRIST.md).
   Tout script d'écriture se joue d'abord sur le document DEV/staging, et
   toujours après une sauvegarde `.grist` complète (`--sauvegarde`).
   L'application elle-même ne supprime aucune ligne : retirer un cas d'usage
   d'un projet le délie sans rien effacer.

## Tables Grist (13)

Constantes `TABLE_*` de `app/repositories/types.py` :

| Table | Rôle |
|---|---|
| `BDD_Collectivites` | Collectivités : identité, compétences, coordonnées stockées |
| `BDD_Projets` | Projets. Colonnes historiques v1 (`avancement`, `connectivites`, `solutions`, `region`) et colonnes **compilées** (formules) depuis les usages |
| `BDD_UsagesProjets` | Un cas d'usage mis en œuvre dans un projet : avancement, connectivités, solutions, départements, nom propre, description |
| `BDD_CasUsages` | Référentiel des cas d'usage (thème, `emoji` facultatif, RefList `projets`) |
| `BDD_Partenaires`, `BDD_Programmes`, `BDD_Documents` | Sous-objets des projets (le document est un lien, jamais un fichier) |
| `BDD_Solutions`, `BDD_Connectivites`, `BDD_Contrats` | Référentiels |
| `BDD_Departements`, `BDD_Regions` | Référentiels géographiques (coordonnées de repli des préfectures et chefs-lieux) |
| `BDD_Utilisateurs` | Comptes et droits (liste fermée) |

`BDD_Contacts` n'existe plus (fonction retirée en septembre 2026 ; les
contacts vivent dans un document Grist séparé, hors application).

## Droits

Vocabulaire **exclusivement français**, constantes de `app/repositories/types.py` :

| Valeur | Statut | Accès |
|---|---|---|
| `Administrateur` | attribuable | tout, toutes collectivités, console `/admin` |
| `Editeur` | attribuable | cartographie + contribution sur **sa** collectivité |
| `Lecteur` | attribuable | cartographie seule ; peut demander à devenir Éditeur |
| `Extention` (sic) | écrit par « Demande de modification » (Lecteur → Extention) | comme Lecteur, en attendant la décision d'un administrateur |
| `En attente` | attribuable | aucun (`/acces-refuse`) |
| `Visiteur` | **hérité**, jamais écrit | lu comme `Lecteur` |

- « Extention » (sic) est une **valeur de données Grist — ne pas corriger
  l'orthographe**, les contrôles d'accès en dépendent.
- Ne pas « corriger » `Lecteur` en `Visiteur` : `Visiteur` est une valeur
  héritée, normalisée en `Lecteur` à la lecture (des tests le vérifient).
- Les valeurs anglaises héritées (`Administrator`, `Editor`, `Viewer`,
  `Pending`) sont normalisées à la lecture, jamais écrites. Une valeur
  inconnue ou vide est lue comme `En attente`.

## Invariants d'architecture

- **Étanchéité des couches** : les idiomes Grist/pygrister — tuples
  `(status, data)`, listes `['L', id…]` — ne remontent JAMAIS au-dessus de
  `app/repositories/`. Les services manipulent des données propres.
  - **Autorisés hors repositories** : les helpers de
    `app/repositories/base.py` qui encapsulent ce format (`ref_ids`,
    `to_reflist`, `extract_values`, `first_value`) et l'exception
    `GristError`.
  - **Interdits hors repositories** : un `'L'` littéral (écrire
    `['L', …]` ou tester `valeur[0] == "L"`), un tuple `(status, data)`, un
    appel direct à pygrister ou à l'API Grist.
  - Exception assumée : les scripts autonomes de migration
    (`scripts/migration_usages_projets.py`, `scripts/emojis_cas_usages.py`)
    parlent directement à l'API Grist ; ils ne font pas partie de l'application.
  - Vérifié par `tests/unit/test_etancheite_couches.py` (analyse AST de `app/`) :
    pygrister n'est importé hors de la couche que par `app/dependencies.py`
    (racine de composition), et la liste des modules et templates qui utilisent
    les helpers est **figée** (`PERIMETRE_HELPERS`, `PERIMETRE_TEMPLATES`). La
    modifier est une décision d'architecture, pas un ajustement de test.
- **Invalidation du cache** : déclenchée par les méthodes d'écriture de
  `repositories/base.py`, jamais par les services (les tables dont des
  formules dépendent sont déclarées dans `tables_dependantes`).
- **Mono-worker** : le cache mémoire des tables (et sa lecture unique par
  table), les verrous d'écriture par table (séquences RefList
  lecture → modification → écriture), les compteurs de limitation de débit
  (par IP) et le registre des sessions révoquées reposent sur « 1 process ».
  Ne JAMAIS ajouter `--workers` au CMD uvicorn sans introduire un magasin
  partagé pour ces mécanismes.
- **Pas de transactions Grist** : les écritures multi-tables doivent être
  ordonnées pour minimiser les états incohérents, et journaliser l'état atteint
  en cas d'échec partiel.
- **Champs formule jamais écrits** (signalés dans `repositories/types.py`),
  dont les colonnes compilées de `BDD_Projets` (`usages`,
  `connectivites_compilees`, `solutions_compilees`, `departements_compiles`,
  `avancement_compile`, `region_compilee`) et `BDD_UsagesProjets.intitule`.
- **Droits en français uniquement** : voir la section Droits ci-dessus.
- **Erreurs sobres** : jamais de doc ID, d'URL Grist, de clé API ni de
  stacktrace dans les messages ou les logs orientés utilisateur (filtre
  `FiltreMasquageGrist`, `app/core/journaux.py`).
- **CSP stricte** : aucun `<script>` inline, attribut `on…=` ni URL
  `javascript:` dans `templates/` et les scripts servis, aucun `eval` ni
  `new Function` dans `static/js/` (garde-fou
  `tests/unit/test_garde_fou_csp.py`) ; tout nouveau script va dans
  `static/js/`, versionné par `version_statique()`. L'échappement HTML côté
  navigateur passe par `static/js/securite_html.js` (`esc`, `escAttr`, `urlSure`).
- **Toute route est classée** dans les matrices de
  `tests/api/test_matrice_securite.py` (CSRF, anti-IDOR, rôles) : une route
  ajoutée sans classement fait échouer les tests.

## Authentification

- **Liste fermée** : un compte = une ligne `BDD_Utilisateurs` créée par un
  administrateur (procédure : `MAINTENANCE.md` §E). `/inscription` répond 404
  tant que `INSCRIPTION_OUVERTE` vaut `false` (défaut).
- **SSO OIDC seul** (Keycloak de France Data Réseau) : aucun formulaire
  d'identifiants, aucun `AUTH_MODE` ; `OIDC_ISSUER` et `OIDC_CLIENT_ID`
  obligatoires en production. Parcours complet testé contre un IdP simulé
  (`tests/idp_simule.py`, `tests/api/test_sso_bout_en_bout.py`).
- **Aucun envoi d'email** : ni notification, ni lien de connexion (fonction
  retirée en septembre 2026, ne pas la réintroduire sans décision de Victor).
  Aucun message ne doit promettre un email.

## Schéma Grist

- `scripts/check_grist_schema.py` vérifie la présence des tables et colonnes
  de `SCHEMA_ATTENDU` : en ligne de commande (code retour 1 si divergence),
  au démarrage puis toutes les 6 h (journal `CRITICAL`).
- Une colonne dont l'application dépend s'ajoute à `SCHEMA_ATTENDU` ; avant
  toute suppression (si Victor la décide un jour), la colonne sort d'abord de
  `SCHEMA_ATTENDU`, sinon le démarrage suivant journalise un `CRITICAL`.

## Vérification (avant tout commit / build de déploiement)

```bash
uv run ruff check app tests scripts
uv run pyright
uv run pytest --cov                  # seuil de couverture : pyproject.toml
node --test tests/js/*.test.mjs      # tests JavaScript (Node requis)
```

La CI (`.github/workflows/ci.yml`) rejoue cette séquence ; l'image n'est
publiée qu'après son succès (détail : `docs_architecture/04_TESTS.md`).

## Données

- Aucune donnée réelle (emails, téléphones du document Grist) dans les
  fixtures de tests — jeux synthétiques uniquement.
- L'API de restitution n'expose jamais les emails/téléphones des contacts.
- Aucun identifiant de document Grist, aucune adresse IP, aucun email réel
  dans les fichiers du dépôt.

## Documentation

- Textes, messages et journaux en français.
- Ne citer dans le dépôt aucun programme ou outil de référence ayant servi à
  concevoir l'application (consigne de Victor pour les documents partagés).
