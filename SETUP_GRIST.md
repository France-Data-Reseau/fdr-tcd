# Accès à Grist : compte de service, clés et secrets de l'application

L'application lit et écrit **un seul** document Grist, avec la clé d'API d'un
**compte de service** dédié à l'instance (une instance = un compte : deux
instances de l'application n'en partagent jamais). Jamais une clé personnelle,
jamais une clé d'administrateur de l'instance Grist, jamais la clé de la v1.

Aucune valeur réelle (clé, identifiant de document, login) ne doit figurer
dans ce dépôt : tout vit dans le `.env` du serveur (`chmod 600`).

## 1. Créer le compte de service

Avec la clé d'API **personnelle** d'un propriétaire du document, exportée
dans le shell le temps de l'opération (puis `unset GRIST_PERSONAL_API_KEY`) :

```bash
export GRIST_PERSONAL_API_KEY=votre_cle_api_personnelle
```

Lister les comptes de service existants :

```bash
curl -X GET "https://grist.francedatareseau.fr/api/service-accounts" \
-H "Authorization: Bearer ${GRIST_PERSONAL_API_KEY}" \
-H "Content-Type: application/json"
```

Créer le compte, avec une **durée de validité raisonnable : 12 mois au
plus** (remplacer la date) :

```bash
curl -X POST "https://grist.francedatareseau.fr/api/service-accounts" \
-H "Authorization: Bearer ${GRIST_PERSONAL_API_KEY}" \
-H "Content-Type: application/json" \
-d '{"label":"FDR TCD", "description":"application TCD - lecture et écriture", "expiresAt":"AAAA-MM-JJ"}'
```

Bien noter les champs `login` et `key` de la réponse : ils ne seront pas
affichés à nouveau. La clé va directement dans le `.env` du serveur (§3),
jamais dans un fichier versionné, un ticket ou une messagerie. Inscrire
l'échéance dans un agenda partagé, avec un rappel un mois avant : une clé
expirée coupe toute l'application (pages en 503) alors que `/health` continue
de répondre 200.

## 2. Partager le document — et lui seul

Ajouter le `login` du compte de service comme **Éditeur** du **seul**
document cible (ni l'espace de travail, ni l'organisation) :

- dans Grist : document → *Gérer les utilisateurs* → ajouter le login →
  rôle *Éditeur* ;
- ou par l'API, avec la clé personnelle d'un propriétaire :
  ```bash
  curl -X PATCH "https://grist.francedatareseau.fr/api/docs/<DOC_ID>/access" \
  -H "Authorization: Bearer ${GRIST_PERSONAL_API_KEY}" \
  -H "Content-Type: application/json" \
  -d '{"delta": {"users": {"<login du compte de service>": "editors"}}}'
  ```

Le rôle Éditeur suffit : l'application écrit des lignes, et les scripts de
migration (ajout de tables et de colonnes) passent aussi avec ce rôle. Un rôle
Propriétaire n'est pas nécessaire.

## 3. Renseigner le `.env` et tester

Variables (voir `.env.example`) :

| Variable | Valeur |
|---|---|
| `GRIST_SERVER_URL` | `https://grist.francedatareseau.fr` |
| `GRIST_DOC_ID` | identifiant du document cible (DEV/staging pour les essais, puis PROD) |
| `GRIST_API_KEY` | la `key` du compte de service |

Éditer le fichier avec un éditeur (`nano`, `vi`), pas avec `echo … >>` (la
clé finirait dans l'historique du shell). Puis recréer le conteneur — un
simple `docker restart` ne relit pas le `.env` :

```bash
DC="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
$DC up -d --force-recreate app
$DC exec app python -m scripts.check_grist_schema   # « Schéma Grist conforme », code retour 0
```

Vérifier aussi qu'aucune erreur n'apparaît au démarrage
(`$DC logs --since 5m app 2>&1 | grep -E "CRITICAL|ERROR"`) et ouvrir
`/cartographie` avec un compte : `/health` ne touche pas Grist et ne prouve
rien sur la clé.

## 4. Rotation de la clé Grist

À faire avant l'échéance, au départ d'une personne qui a eu accès au `.env`,
ou au moindre doute de fuite. Ordre impératif :

1. **Générer** : créer un nouveau compte de service (§1) et lui partager le
   document en Éditeur (§2). Cette voie évite toute coupure. Si l'instance
   permet seulement de régénérer la clé du compte existant, l'ancienne clé
   cesse aussitôt de fonctionner : enchaîner sans attendre les étapes 2 à 4
   (quelques secondes de pages en 503).
2. **Mettre à jour le `.env`** : nouvelle valeur de `GRIST_API_KEY` (§3).
3. **Redémarrer** : recréer le conteneur (`--force-recreate`, §3).
4. **Vérifier** : `check_grist_schema` à 0, journaux sans `CRITICAL` ni
   `ERROR`, une page de l'application qui s'affiche.
5. **Révoquer** l'ancienne clé : retirer l'ancien compte de service du
   partage du document, puis le supprimer (ou révoquer sa clé) par l'API des
   comptes de service de l'instance.

⚠️ Une instance qui utiliserait encore la même clé que la v1 doit d'abord
basculer sur son propre compte de service : **ne jamais révoquer la clé de la
v1**, qui tomberait (règle absolue n°1 d'`AGENTS.md`) ; elle ne se régénère
qu'à l'arrêt de la v1, sur décision de Victor.

## 5. Rotation de `SECRET_KEY`

`SECRET_KEY` signe les cookies de session et les jetons CSRF. Elle est
obligatoire en production, d'au moins 32 caractères (l'application refuse de
démarrer sinon). Il n'existe qu'**une** clé à la fois : pas de période de
transition.

1. Générer une nouvelle clé :
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`
2. La reporter dans le `.env` (éditeur, pas `echo`).
3. Recréer le conteneur (`--force-recreate`, §3).

**Effet : toutes les sessions tombent.** Chaque utilisateur est renvoyé vers
`/login` et doit se reconnecter ; un formulaire ouvert avant la rotation est
refusé (jeton CSRF invalide) et doit être rechargé. Aucune donnée n'est
perdue. À faire en cas de vol de session présumé, de fuite du `.env` ou de
départ d'une personne qui y avait accès — de préférence hors des heures de
saisie.
