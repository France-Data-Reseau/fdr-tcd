# Colonnes à supprimer dans Grist — doc PROD « BDD_TCD »

Liste tenue pendant les évolutions : **rien n'est supprimé**. Règle en
vigueur (`AGENTS.md`, règle absolue n°5) : **Grist PROD en ajout seulement,
jamais de suppression de données ni de colonnes**. Toutes les modifications
faites par l'application et les scripts sont **additives** (nouvelles tables,
nouvelles colonnes, nouvelles lignes). Cette liste prépare une décision
future de Victor ; elle n'autorise aucune suppression.

## 0. Prérequis communs à toute suppression

1. **Retirer d'abord la colonne de `SCHEMA_ATTENDU`**
   (`scripts/check_grist_schema.py`), ainsi que du TypedDict de
   `app/repositories/types.py` et de tout code qui la lit, puis livrer cette
   version. Sinon, le démarrage suivant (et le contrôle toutes les 6 h)
   journalise `CRITICAL Colonne absente` — réversible, mais c'est une alerte
   de production.
2. Vérifier que **la v1** ne la lit plus (tant qu'elle tourne sur le même
   document) — sinon attendre son arrêt.
3. Vérifier qu'aucune **formule** ne la référence (`scripts/extract_colonnes.py`,
   lecture seule, donne les formules de chaque table).
4. Sauvegarde complète du document (`.grist`) juste avant, copiée hors du
   serveur (`MAINTENANCE.md` §D).
5. Suppression par l'**API**, jamais par l'interface ; d'abord sur le
   document DEV/staging, puis contrôle (`check_grist_schema`, application),
   puis sur la PROD.

## 1. Inutiles côté V2

| Table | Colonne | Constat | Prérequis particuliers |
|---|---|---|---|
| `BDD_Projets` | `contacts` | Fonction contacts retirée de l'application (les contacts vivent dans le doc séparé « TCD - Liste de contact »). Absente de `SCHEMA_ATTENDU`. | Vérifier que la v1 ne la lit plus. |
| `BDD_CasUsages` | `connectivites` | Jamais renseignée (0 cas d'usage sur 46). Les connectivités sont portées par chaque usage d'un projet (`BDD_UsagesProjets`). | **Exigée par `SCHEMA_ATTENDU`** et présente dans `CasUsageRecord` : l'en retirer d'abord (§0.1). |
| `BDD_Projets` | `programmes` | Jamais lue ni écrite par la V2 : le lien est tenu par `BDD_Programmes.projets`. | **Exigée par `SCHEMA_ATTENDU`** (§0.1). Usage par la v1 à vérifier. |
| `BDD_Projets` | `documents` | Jamais lue ni écrite par la V2 : le lien est tenu par `BDD_Documents.projet`. | **Exigée par `SCHEMA_ATTENDU`** (§0.1). Usage par la v1 à vérifier. |

## 2. Remplacées par `BDD_UsagesProjets` — à supprimer quand la v1 sera arrêtée

La v1 lit encore ces colonnes : les supprimer avant son arrêt la casserait.
Toutes sont **exigées par `SCHEMA_ATTENDU`** (§0.1).

| Table | Colonne | Remplacée par |
|---|---|---|
| `BDD_Projets` | `connectivites` | `connectivites_compilees` (calculée depuis les usages du projet) |
| `BDD_Projets` | `solutions` | `solutions_compilees` |
| `BDD_Projets` | `avancement` | `avancement_compile` (l'usage le plus avancé) |
| `BDD_Projets` | `region` | `region_compilee` (départements du projet + de ses usages) |
| `BDD_Projets_summary_avancement` | *(table de synthèse entière)* | Groupée sur l'ancienne colonne `avancement` : à recréer sur `avancement_compile` si besoin. |

> ⚠️ **Prérequis avant de supprimer `connectivites`, `solutions` et `avancement`** :
> - 70 projets n'ont aucun cas d'usage : leurs colonnes compilées reprennent
>   ces anciennes valeurs (repli). Les supprimer ferait disparaître ces
>   informations. (Dès qu'un tel projet reçoit son premier cas d'usage dans
>   l'application, l'usage créé reprend ces valeurs : plus de perte.)
> - Retirer le repli dans les formules `*_compile*`, qui référencent ces
>   colonnes (sinon elles passeraient en erreur). Le repli joue aussi quand
>   le **dernier** cas d'usage d'un projet est retiré : il fait alors
>   réapparaître les valeurs historiques figées le 23/11/2026. Aligner cette
>   condition avant toute suppression.
> - L'application lit les colonnes historiques en repli si les colonnes
>   compilées manquent (`restitution_service._compile`, valeurs initiales
>   d'un premier usage dans `projet_service`) : retirer ce code dans la même
>   livraison que la sortie de `SCHEMA_ATTENDU`.
> - Les colonnes de recherche inverse du §3 lisent ces colonnes : les
>   réécrire sur les usages ou les retirer de `SCHEMA_ATTENDU` avant.

> ℹ️ **Pendant la coexistence avec la v1** : pour un projet qui a des cas
> d'usage, l'avancement, les connectivités et les solutions modifiés dans la
> v1 ne sont plus pris en compte par la V2 (elle lit les usages) ; à l'inverse,
> les saisies par usage de la V2 n'apparaissent pas dans la v1. Accepté :
> la v1 va s'arrêter.

## 3. Colonnes de recherche inverse figées depuis le 23/11/2026 (à réécrire, pas à supprimer)

Ces formules lisent les colonnes historiques de `BDD_Projets` : elles ne
tiennent pas compte des usages saisis depuis la migration. La V2 ne les lit
pas pour la carte, mais `SCHEMA_ATTENDU` exige leur présence. Les réécrire sur
`BDD_UsagesProjets` (ex. `BDD_UsagesProjets.lookupRecords(solutions=CONTAINS($id))`)
est une modification de formule, donc de schéma : accord de Victor requis.

| Table | Colonne | Lit aujourd'hui |
|---|---|---|
| `BDD_Solutions` | `projets` | `BDD_Projets.solutions` |
| `BDD_Departements` | `projets` | `BDD_Projets.departements` (sans les départements des usages) |
| `BDD_Connectivites` | `projets` | `BDD_Projets.connectivites` (formule à confirmer avec `extract_colonnes.py`) |
| `BDD_Projets_summary_avancement` | *(table)* | `BDD_Projets.avancement` |

## 4. À conserver (pour mémoire)

| Table | Colonne | Pourquoi la garder |
|---|---|---|
| `BDD_CasUsages` | `projets` | Lien projet ↔ cas d'usage toujours tenu à jour : les formules `BDD_Projets.cas_usages` et `themes`, et le filtre des usages compilés, en dépendent. |
| `BDD_Projets` | `departements` | Départements propres au projet (ils s'ajoutent à ceux des usages). |

*Migration appliquée sur le document PROD le 2026-11-23 : table
`BDD_UsagesProjets` (370 usages) et colonnes compilées créées ; contrôle
compilé = historique sur les 155 projets (0 écart). Sauvegardes préalables du
document : `BDD_TCD-avant-*-20261123.grist`, à conserver hors du serveur.*
