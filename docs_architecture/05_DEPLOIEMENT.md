# Déploiement — plateforme FNCCR (image GHCR, nginx-proxy)

> **Document de conception historique (juin 2026), réécrit le 25/11/2026 pour la
> plateforme FNCCR — il décrit l'état réel.** La procédure de juin (wheels construites
> sur le poste, build hors ligne, `requirements.txt`) est abandonnée : le Dockerfile
> installe les dépendances depuis `uv.lock` (`uv sync --frozen`) et la CI publie l'image.
> Points restant à trancher avant la mise en production :
> [`CHECKLIST_PASSATION_FNCCR.md`](CHECKLIST_PASSATION_FNCCR.md).

Règles absolues : ne jamais toucher à l'application v1 ni à son service Docker `fdr`,
ne jamais publier le port 8000 (seul nginx-proxy y accède), jamais de
`docker compose down -v` (il effacerait le volume `fdr_data`), jamais `--workers`
(mono-worker, `AGENTS.md`).

## 1. Chaîne de livraison

| Étape | Détail |
|---|---|
| Contrôles | `.github/workflows/ci.yml`, à chaque push et pull request : ruff, pyright, pytest avec seuil de couverture, `node --test`, audit `pip-audit` des dépendances de production |
| Publication | job `publication`, **seulement après le succès des contrôles**, sur un push de `main` ou d'une étiquette `v*` : workflow réutilisable `docker-release.yml`, image multi-architecture `ghcr.io/france-data-reseau/fdr-tcd` |
| Étiquettes | `staging` (push de `main`) ; `latest` et semver `X.Y.Z`, `X.Y`, `X` (étiquette `vX.Y.Z`) ; `sha-<sha>` dans les deux cas |
| Version | `GIT_SHA` posé au build par le workflow, exposé par `GET /health` |
| Choix de version | `FDR_APP_TAG` dans le `.env` (semver fixe en production, jamais `staging`) |
| Retour arrière | `FDR_APP_TAG` sur la version précédente, puis `pull` et `up -d` |

## 2. Fichiers compose

- `docker-compose.yml` : service `app` (image GHCR, `env_file: .env`), durcissement
  commun (`read_only`, `tmpfs /tmp` de 64 Mo, `cap_drop: ALL`, `no-new-privileges`,
  `init`), volume nommé **`fdr_data` monté sur `/app/data`** (registre des sessions
  révoquées, conservé d'un redémarrage à l'autre).
- `docker-compose.prod.yml` (surcharge de production) : `ENVIRONMENT=production`,
  `VIRTUAL_HOST`, `VIRTUAL_PORT=8000`, `LETSENCRYPT_HOST` (repris de `VIRTUAL_HOST`),
  réseau externe **`lb_web`** de nginx-proxy, `FORWARDED_ALLOW_IPS` **obligatoire**,
  `pids_limit: 128`, `mem_limit: 512m`, `cpus: 1.0`, rotation des journaux (3 × 10 Mo).
- `docker-compose.dev.yml` (développement uniquement) : build local, port 8001,
  rechargement à chaud, Keycloak de développement (voir le `README.md`).

### `FORWARDED_ALLOW_IPS` : l'IP de nginx-proxy

uvicorn est lancé avec `--proxy-headers` et ne croit l'en-tête `X-Forwarded-For` que
s'il vient d'un proxy listé dans `FORWARDED_ALLOW_IPS`. C'est ce qui donne aux limites
de débit (SSO, inscription, demande de modification, API de la carte) l'adresse
réelle du client. Renseigner l'IP de nginx-proxy sur le réseau `lb_web`, ou le
sous-réseau de ce réseau :

```bash
docker network inspect lb_web --format '{{range .IPAM.Config}}{{.Subnet}}{{end}}'
```

- Valeur absente : `docker compose` refuse de démarrer (`${FORWARDED_ALLOW_IPS:?…}`) ;
  de même sans `VIRTUAL_HOST` (`${VIRTUAL_HOST:?…}` : vide, nginx-proxy ne routerait
  rien).
- Jamais « * » en production : uvicorn retiendrait l'adresse la plus à gauche de
  `X-Forwarded-For`, choisie par le client (nginx-proxy ajoute la vraie à droite), et
  les limites de débit seraient contournables.

## 3. Mise en production

1. **Avant tout** : DNS du nom d'hôte posé (certificat Let's Encrypt du premier coup) ;
   client OIDC déclaré dans le Keycloak de France Data Réseau avec la redirect URI
   `https://<hôte>/auth/callback` ; document Grist cible conforme au schéma attendu
   par cette version (modifications décrites dans un document dédié, préparé à part) ;
   sauvegarde `.grist` du document (`MAINTENANCE.md` §D) ; check-list de passation
   parcourue.
2. **`.env`** à côté des fichiers compose (`chmod 600`), modèle `.env.example` :
   - `GRIST_API_KEY` (compte de service dédié, `SETUP_GRIST.md`), `GRIST_DOC_ID`,
     `GRIST_SERVER_URL` — vides, l'application refuse de démarrer en production ;
   - **nouvelle** `SECRET_KEY` (32 caractères minimum) et `AUDIT_CLE_EMPREINTE`
     (32 caractères minimum, distincte) ;
   - `APP_PUBLIC_URL=https://<hôte>` — en http, vide ou sur localhost (valeur du
     modèle), l'application refuse de démarrer en production ;
   - `OIDC_ISSUER` (émetteur exact du realm, ex. `https://<keycloak>/realms/<realm>`),
     `OIDC_CLIENT_ID`, et `OIDC_CLIENT_SECRET` pour un client confidentiel —
     **obligatoires** : sans `OIDC_ISSUER` ni `OIDC_CLIENT_ID`, l'application refuse de
     démarrer en production ;
   - `VIRTUAL_HOST=<hôte>`, `FORWARDED_ALLOW_IPS` (§2), `FDR_APP_TAG` (version semver).

   `ENVIRONMENT=production` est fixé par `docker-compose.prod.yml`. Ne pas renseigner
   `GIT_SHA` (il masquerait la version inscrite dans l'image).
3. **Tirer l'image et démarrer** :
   ```bash
   DC="docker compose -f docker-compose.yml -f docker-compose.prod.yml"
   $DC pull app
   $DC up -d app
   ```
4. **Vérifications** :
   ```bash
   $DC ps app                       # état « healthy »
   $DC logs app --tail 50           # « Démarrage : ENVIRONMENT=production, SSO=configuré, version=<sha> »
   $DC exec app python -m scripts.check_grist_schema   # « Schéma Grist conforme »
   curl -s https://<hôte>/health    # 200 + SHA attendu
   ```
   Aucune ligne `CRITICAL` au démarrage (schéma Grist conforme), puis test de bout en bout
   du SSO : `/login` n'affiche que le bouton « Se connecter avec France Data Réseau »,
   redirection vers l'IdP, retour sur `/auth/callback`, ouverture de session pour un
   compte présent dans `BDD_Utilisateurs` et retour sur `/login` avec message pour un
   compte absent. Après une déconnexion, aucun WARNING « Registre des sessions révoquées
   non écrit ». Le journal d'audit doit porter l'adresse réelle du client (`ip=`), pas
   celle de nginx-proxy.
5. **Relire le `.env`** après une modification : `$DC up -d --force-recreate app` (un
   simple `docker restart` ne relit pas le `.env`).

## 4. Image Docker

- `python:3.11-slim`, uv épinglé (`UV_VERSION`), dépendances installées depuis `uv.lock`
  (`uv sync --frozen --no-dev`) : le build a besoin d'un accès à PyPI.
- Utilisateur **non-root** (uid 1000) ; le code appartient à root (non modifiable par
  le processus) ; seul `/app/data` appartient à l'utilisateur et doit être un
  **volume** : il porte le registre des sessions révoquées (`SESSIONS_REVOQUEES_FILE`).
  Compatible avec un système de fichiers en lecture seule (`read_only`, `tmpfs /tmp`) :
  sans volume, le registre reste en mémoire et la révocation à la déconnexion est
  perdue à chaque redémarrage (WARNING « Registre des sessions révoquées non écrit »).
- `EXPOSE 8000`, jamais publié : seul nginx-proxy y accède (réseau `lb_web`).
- Version applicative : `ARG GIT_SHA` → variable d'environnement exposée par `/health`.
- **`HEALTHCHECK` sans I/O externe** : `/health` ne touche ni Grist ni l'API de
  géocodage (sinon une panne amont déclencherait des redémarrages en boucle d'une app
  saine) ; la sonde utilise `python -c "urllib.request…"` car `slim` n'embarque pas curl.
  Conséquence : `/health` ne prouve pas que Grist répond (voir §5).
- `CMD` uvicorn : `--proxy-headers`, proxies de confiance lus dans `FORWARDED_ALLOW_IPS`
  (« * » par défaut dans l'image, exigé explicitement en production), **sans
  `--workers`** (mono-worker = invariant, voir `AGENTS.md`).
- Audit des dépendances : job `audit-dependances` de la CI (`pip-audit` sur l'export de
  `uv.lock`), vert au 25/11/2026 (0 vulnérabilité connue) et non bloquant pour la
  publication (`04_TESTS.md`). Reconstruction périodique de l'image pour récupérer les
  correctifs de `python:3.11-slim`, et scan de vulnérabilités de l'image : à mettre en
  place (check-list de passation).

## 5. Exploitation courante

| Besoin | Commande (`$DC` : voir §3) |
|---|---|
| État et santé | `$DC ps app` |
| Erreurs récentes | `$DC logs --since 1h app 2>&1 \| grep -e CRITICAL -e ERROR -e WARNING` |
| Journal d'audit | `$DC logs --since 24h app 2>&1 \| grep -F 'audit]'` |
| Durée des appels de la carte | `$DC logs --since 1h app 2>&1 \| grep -F DUREE_API` |
| Schéma Grist | `$DC exec app python -m scripts.check_grist_schema` |
| Sauvegarde du document | [`MAINTENANCE.md`](../MAINTENANCE.md) §D |
| Ajouter un utilisateur | [`MAINTENANCE.md`](../MAINTENANCE.md) §E |
| Rotation des clés | [`SETUP_GRIST.md`](../SETUP_GRIST.md) §4 et §5 |

**Supervision (à mettre en place)** : `/health` ne touche pas Grist et répond 200 même
si la clé Grist est révoquée ou une colonne renommée. À prévoir : une sonde externe en
`GET /health` avec alerte ; l'échéance du certificat TLS ; sur l'hôte, l'occupation du
disque, les conteneurs `unhealthy` et les lignes `CRITICAL` des journaux ; les lignes
`LOGIN_ECHEC` répétées du journal d'audit (motif `idp` ou `compte_absent`).
