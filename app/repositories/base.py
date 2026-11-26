"""Repository générique au-dessus de pygrister.

Règles (voir AGENTS.md) :
- les idiomes Grist — tuples ``(status, data)``, listes ``['L', id…]`` — ne
  remontent JAMAIS au-dessus de cette couche ;
- l'invalidation du cache est déclenchée ICI, dans les méthodes d'écriture,
  jamais par les services ;
- les erreurs sont reformulées sans doc ID, URL ni clé API (GristError).

Pièges Grist couverts (BRIEF §5) :
- n°2 : PATCH par lots à champs homogènes, repli unitaire en cas de 400 ;
- n°3 : RefList ``['L', id1, id2…]``, Ref simple = int (0 = vide) ;
- n°5 : les champs formule ne sont jamais envoyés (responsabilité des appelants,
  les TypedDicts de ``types.py`` les signalent) ;
- n°6 : extraction tolérante (les formules renvoient parfois des listes simples).

Robustesse (audit du 2026-11-25) :
- RefList : relecture SANS cache et verrou par table autour de la séquence
  lecture → modification → écriture (aucune liaison écrasée) ;
- lecture unique par table en l'absence de copie fraîche (``TableCache.obtenir``) ;
- forme de la réponse contrôlée AVANT la mise en cache ;
- mode dégradé : sur panne réseau ou 5xx (jamais 401, 403, 404), la dernière
  copie de moins de ``CACHE_STALE_MAX_SECONDS`` est servie (WARNING
  ``CACHE_PERIME_SERVI``). Une écriture confirmée par Grist invalide le
  cache (copie de secours comprise) ; une écriture en ÉCHEC le rend seulement
  périmé (relecture forcée, copie de secours gardée pour le mode dégradé).
"""

import logging
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Generic, Protocol, TypeVar, cast

import requests

from app.repositories.cache import TableCache

logger = logging.getLogger(__name__)

# Attente maximale du verrou d'écriture d'une table (séquence RefList menée
# par un autre thread) — jamais d'attente infinie
ATTENTE_VERROU_ECRITURE_S = 30.0


class GristClientProtocol(Protocol):
    """Surface minimale du client Grist utilisée par les repositories.

    pygrister.GristApi la satisfait ; les tests fournissent des doubles.
    ``filter`` (API Grist) : ``{colonne: [valeurs]}``, filtrage côté serveur.
    """

    def list_records(
        self, table_id: str, *, filter: dict | None = None
    ) -> tuple[int, Any]: ...

    def add_records(self, table_id: str, records: list[dict]) -> tuple[int, Any]: ...

    def update_records(self, table_id: str, records: list[dict]) -> tuple[int, Any]: ...

    def list_cols(self, table_id: str, hidden: bool = False) -> tuple[int, Any]: ...


R = TypeVar("R", bound=Mapping[str, Any])


class GristError(Exception):
    """Erreur d'accès à Grist — message sobre, sans détail sensible.

    ``status`` : statut HTTP renvoyé par Grist (None : pas de réponse
    exploitable). ``reseau`` : Grist injoignable, délai dépassé ou pool de
    connexions saturé.
    """

    def __init__(self, message: str, status: int | None = None, *, reseau: bool = False):
        super().__init__(message)
        self.status = status
        self.reseau = reseau

    @property
    def transitoire(self) -> bool:
        """Panne réseau ou erreur 5xx : la copie de secours peut être servie.
        Jamais pour 401/403/404 (clé révoquée, droits, table absente) ni pour
        une réponse hors contrat."""
        return self.reseau or (self.status is not None and self.status >= 500)


class EnregistrementIntrouvable(GristError):
    """L'enregistrement visé par une modification de RefList n'existe pas."""

    def __init__(self, record_id: int, table_id: str):
        super().__init__(f"Enregistrement {record_id} introuvable ({table_id})", 404)


# Verrous d'écriture par table : propres au processus (invariant mono-worker)
_verrous_tables: dict[str, threading.Lock] = {}
_verrou_registre = threading.Lock()


@contextmanager
def _verrou_table(table_id: str) -> Iterator[None]:
    """Sérialise, dans le processus, les séquences lecture → écriture d'une table."""
    with _verrou_registre:
        verrou = _verrous_tables.setdefault(table_id, threading.Lock())
    if not verrou.acquire(timeout=ATTENTE_VERROU_ECRITURE_S):
        logger.error("Verrou d'écriture de %s non obtenu à temps", table_id)
        raise GristError("Service de données occupé (mise à jour)")
    try:
        yield
    finally:
        verrou.release()


# ---------------------------------------------------------------------------
# Helpers Ref / RefList / ChoiceList
# ---------------------------------------------------------------------------


def ref_ids(value: Any) -> list[int]:
    """IDs d'un champ Ref/RefList : ``['L', id…]`` (RefList), int (Ref) ou None."""
    if isinstance(value, list) and value and value[0] == "L":
        return [x for x in value[1:] if isinstance(x, int) and x]
    if isinstance(value, int) and not isinstance(value, bool) and value:
        return [value]
    return []


def to_reflist(ids: list[int]) -> list:
    """Format d'écriture d'une RefList : ``['L', id1, id2…]``."""
    return ["L"] + [int(i) for i in ids]


def extract_values(value: Any) -> list[str]:
    """Valeurs d'un champ ChoiceList/Text, tolérant aux listes simples (formules)."""
    if not value:
        return []
    if isinstance(value, list):
        items = value[1:] if value[0] == "L" else value
        return [str(item).strip() for item in items if item and str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def first_value(record: dict, field: str) -> str:
    """Première valeur d'un champ (pour les comparaisons dans les templates)."""
    values = extract_values(record.get(field))
    return values[0] if values else ""


# ---------------------------------------------------------------------------
# Repository de base
# ---------------------------------------------------------------------------


class BaseGristRepository(Generic[R]):
    """CRUD générique sur une table Grist, avec cache TTL et erreurs sobres.

    ``R`` est le TypedDict du record de la table (voir ``types.py``).
    """

    table_id: str = ""
    # Tables dont des colonnes FORMULE dépendent de celle-ci : leur cache est
    # invalidé avec le sien après chaque écriture (sinon valeurs calculées
    # périmées jusqu'au TTL, ex. colonnes compilées de BDD_Projets).
    tables_dependantes: tuple[str, ...] = ()

    def __init__(self, grist: GristClientProtocol, cache: TableCache):
        if not self.table_id:
            raise ValueError("table_id doit être défini par la sous-classe")
        self._grist = grist
        self._cache = cache

    # --- Lectures ---

    def list_all(self) -> list[R]:
        """Tous les records de la table (cache TTL, une seule lecture Grist à
        la fois par table, copie de secours en cas de panne transitoire)."""
        try:
            try:
                records = self._cache.obtenir(self.table_id, self._lire_grist)
            except TimeoutError as exc:
                logger.error("Lecture concurrente de %s trop longue", self.table_id)
                raise GristError(
                    "Service de données indisponible (lecture)", reseau=True
                ) from exc
        except GristError as exc:
            secours = self._copie_de_secours(exc)
            if secours is None:
                raise
            return cast(list[R], secours)
        return cast(list[R], records)

    def _lire_grist(self) -> list[dict]:
        """Lecture complète de la table, forme contrôlée (jamais via le cache)."""
        status, records = self._call("lecture", self._grist.list_records, self.table_id)
        self._check(status, records, "lecture")
        return self._valider_lecture(records)

    def _lire_filtre_frais(self, **criteres: int | str) -> list[R]:
        """Lecture FRAÎCHE et FILTRÉE côté Grist (paramètre ``filter`` de
        l'API), sans passer par le cache ni le remplir : seules les lignes
        utiles transitent. Critères d'égalité sur des colonnes simples (Ref,
        texte) — pas sur une RefList. Le filtre est réappliqué localement
        (défense en profondeur si le serveur l'ignorait)."""
        filtre = {colonne: [valeur] for colonne, valeur in criteres.items()}
        status, records = self._call(
            "lecture", self._grist.list_records, self.table_id, filter=filtre
        )
        self._check(status, records, "lecture")
        lignes = self._valider_lecture(records)
        return cast(
            list[R],
            [r for r in lignes if all(r.get(c) == v for c, v in criteres.items())],
        )

    def _valider_lecture(self, records: Any) -> list[dict]:
        """Contrôle de forme AVANT toute mise en cache.

        pygrister convertit la réponse Grist ``{"records": [{"id", "fields"}]}``
        en liste de dicts aplatis. Tout autre résultat signale une réponse hors
        contrat : dict sans liste « records », texte (page HTML d'un proxy,
        JSON invalide), liste d'éléments qui ne sont pas des records.
        """
        if isinstance(records, list) and all(
            isinstance(r, dict) and isinstance(r.get("id"), int) for r in records
        ):
            return records
        logger.error("Réponse Grist hors contrat (lecture sur %s) : %s",
                     self.table_id, type(records).__name__)
        raise GristError("Réponse inattendue du service de données (lecture)")

    def _copie_de_secours(self, exc: GristError) -> list[dict] | None:
        """Mode dégradé : dernière copie connue, seulement sur panne
        transitoire et si elle a moins de ``stale_max_seconds``."""
        if not exc.transitoire:
            return None
        copie = self._cache.get_perime(self.table_id)
        if copie is None:
            return None
        records, age = copie
        logger.warning("CACHE_PERIME_SERVI table=%s age=%ds cause=%s",
                       self.table_id, int(age), exc)
        return records

    def get(self, record_id: int) -> R | None:
        """Un record par son id, ou None s'il n'existe pas."""
        for record in self.list_all():
            if record.get("id") == record_id:
                return record
        return None

    def get_frais(self, record_id: int) -> R | None:
        """Un record relu DIRECTEMENT dans Grist (jamais le cache, qui peut
        avoir jusqu'au TTL de retard sur une saisie faite dans Grist), ou None
        s'il n'existe pas. Le cache n'est ni consulté, ni vidé, ni rempli :
        une relecture en échec (panne) laisse la copie de secours intacte.
        Pour décider d'une écriture, pas pour afficher."""
        return cast(R | None, self._lire_un_frais(record_id))

    def _lire_un_frais(self, record_id: int) -> dict | None:
        for record in self._lire_grist():
            if record.get("id") == record_id:
                return record
        return None

    @contextmanager
    def _verrou_ecriture(self) -> Iterator[None]:
        """Verrou de la table autour d'une séquence relecture → écriture."""
        with _verrou_table(self.table_id):
            yield

    # --- Écritures (cache de la table et de ses dépendantes) ---
    # Écriture CONFIRMÉE (statut 2xx) : invalidation complète, copie de
    # secours comprise — on ne sert jamais une version antérieure à une
    # écriture confirmée.
    # Écriture en ÉCHEC : la copie est seulement « périmée » (``perimer``) —
    # relue dès le prochain accès (une écriture en délai dépassé a pu être
    # appliquée côté Grist), mais gardée comme copie de secours. Sinon une
    # écriture refusée pendant une panne (connexion refusée, 502/503 d'un
    # proxy) supprimait le mode dégradé de la table pour tous les utilisateurs.

    def _invalider(self) -> None:
        self._cache.invalidate(self.table_id)
        for table in self.tables_dependantes:
            self._cache.invalidate(table)

    def _perimer(self) -> None:
        self._cache.perimer(self.table_id)
        for table in self.tables_dependantes:
            self._cache.perimer(table)

    def _apres_ecriture(self, ecrit: bool) -> None:
        if ecrit:
            self._invalider()
        else:
            self._perimer()

    def create(self, fields: dict) -> int:
        """Crée un record, retourne son id."""
        ecrit = False
        try:
            status, result = self._call(
                "création", self._grist.add_records, self.table_id, [dict(fields)]
            )
            self._check(status, result, "création")
            # 2xx : écrit, même si le corps est hors contrat (contrôlé ci-dessous)
            ecrit = True
        finally:
            self._apres_ecriture(ecrit)
        if not (isinstance(result, list) and result and isinstance(result[0], int)):
            logger.error("Réponse Grist hors contrat (création sur %s) : %s",
                         self.table_id, type(result).__name__)
            raise GristError("Réponse inattendue du service de données (création)")
        return result[0]

    def update(self, record_id: int, fields: dict) -> None:
        """Met à jour un record."""
        record = {"id": record_id, **fields}
        ecrit = False
        try:
            status, result = self._call(
                "mise à jour", self._grist.update_records, self.table_id, [record]
            )
            self._check(status, result, "mise à jour")
            ecrit = True
        finally:
            self._apres_ecriture(ecrit)

    def update_many(self, records: list[dict]) -> None:
        """Met à jour plusieurs records.

        L'API Grist exige que tous les records d'un lot PATCH aient les MÊMES
        champs (piège n°2) : on regroupe par jeu de champs homogène, et en cas
        de 400 résiduel on retombe en écriture unitaire.

        Un succès partiel (un lot écrit, puis un échec) compte comme écrit :
        invalidation complète du cache.
        """
        groups: dict[frozenset[str], list[dict]] = {}
        for record in records:
            key = frozenset(record.keys()) - {"id"}
            groups.setdefault(key, []).append(record)

        ecrit = False
        try:
            for batch in groups.values():
                # update_records mutile ses entrées (pop('id')) : toujours des copies
                status, result = self._call(
                    "mise à jour", self._grist.update_records, self.table_id,
                    [dict(r) for r in batch],
                )
                if status == 400:
                    logger.warning(
                        "PATCH par lot refusé sur %s — repli en écriture unitaire "
                        "(%d records)", self.table_id, len(batch),
                    )
                    for record in batch:
                        status_u, result_u = self._call(
                            "mise à jour", self._grist.update_records, self.table_id,
                            [dict(record)],
                        )
                        self._check(status_u, result_u, "mise à jour")
                        ecrit = True
                else:
                    self._check(status, result, "mise à jour")
                    ecrit = True
        finally:
            self._apres_ecriture(ecrit)

    # RefList : la liste entière est réécrite. Elle est donc relue SANS cache
    # (le cache peut avoir jusqu'au TTL de retard, et une écriture faite hors
    # de l'application n'y figure pas), et la séquence lecture → écriture est
    # protégée par un verrou par table (deux liaisons simultanées dans
    # l'application ne s'écrasent pas). Pas de transaction Grist : une
    # écriture concurrente HORS application entre la relecture et l'écriture
    # reste possible (fenêtre de quelques dizaines de ms).

    def add_to_reflist(self, record_id: int, field: str, new_id: int) -> bool:
        """Ajoute un id à un champ RefList sans écraser les valeurs existantes.
        False (aucune écriture) si l'id y figurait déjà.
        ``EnregistrementIntrouvable`` si le record n'existe pas."""
        with _verrou_table(self.table_id):
            ids = self._ids_frais(record_id, field)
            if new_id in ids:
                return False
            ids.append(new_id)
            self.update(record_id, {field: to_reflist(ids)})
            return True

    def remove_from_reflist(self, record_id: int, field: str, old_id: int) -> bool:
        """Retire un id d'un champ RefList en conservant les autres valeurs.
        False (aucune écriture) si l'id n'y figurait pas.
        ``EnregistrementIntrouvable`` si le record n'existe pas."""
        with _verrou_table(self.table_id):
            ids = self._ids_frais(record_id, field)
            if old_id not in ids:
                return False
            self.update(record_id, {field: to_reflist([i for i in ids if i != old_id])})
            return True

    def _ids_frais(self, record_id: int, field: str) -> list[int]:
        """IDs actuels d'une RefList, relus directement dans Grist.

        Le cache n'est ni consulté ni vidé : si la relecture échoue (panne),
        rien n'a été écrit et la copie de secours reste disponible pour les
        lectures de tous les utilisateurs. ``update`` invalide le cache après
        l'écriture réelle."""
        record = self._lire_un_frais(record_id)
        if record is None:
            raise EnregistrementIntrouvable(record_id, self.table_id)
        return ref_ids(record.get(field))

    # --- Interne ---

    def _call(self, action: str, fn, *args, **kwargs) -> tuple[int, Any]:
        """Exécute un appel pygrister en reformulant les erreurs réseau et les
        réponses hors contrat (jamais de 500 ni de stacktrace utilisateur)."""
        try:
            return fn(*args, **kwargs)
        except requests.RequestException as exc:
            # Jamais l'URL ni le doc ID dans le message remonté
            logger.error("Grist injoignable (%s sur %s) : %s",
                         action, self.table_id, type(exc).__name__)
            raise GristError(
                f"Service de données indisponible ({action})", reseau=True
            ) from exc
        except (TypeError, ValueError, KeyError) as exc:
            # pygrister échoue en décodant une réponse hors contrat : page HTML
            # renvoyée en 200, JSON invalide ou tronqué, liste au lieu d'objet…
            logger.error("Réponse Grist hors contrat (%s sur %s) : %s",
                         action, self.table_id, type(exc).__name__)
            raise GristError(
                f"Réponse inattendue du service de données ({action})"
            ) from exc

    def _check(self, status: int, data: Any, action: str) -> None:
        if status >= 300:
            logger.error("Erreur Grist %s (%s sur %s)", status, action, self.table_id)
            raise GristError(f"Échec {action} ({status})", status)
