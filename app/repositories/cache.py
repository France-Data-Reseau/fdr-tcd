"""Cache TTL en mémoire des tables Grist.

Invariant mono-worker (voir AGENTS.md) : ce cache vit dans le processus unique
de l'application. L'invalidation est déclenchée par les méthodes d'écriture de
``base.py`` — jamais par les services.

Thread-safety : les routes synchrones tournent dans le threadpool FastAPI —
toutes les opérations sont protégées par un verrou d'instance (revue du
2026-06-13 : éviction pendant itération, double expiration TTL).

Robustesse (audit du 2026-11-25) :
- **lecture unique par table** (``obtenir``) : en l'absence de copie fraîche,
  un seul thread interroge Grist ; les autres attendent son résultat (ou son
  erreur) au lieu d'empiler des lectures identiques ;
- **génération par table** : chaque invalidation incrémente un compteur. Une
  lecture commencée AVANT une invalidation n'est jamais mise en cache après
  coup (sinon une réponse lente ramènerait une version antérieure à
  l'écriture) et n'est jamais partagée avec un appel postérieur ;
- **copie de secours** : à l'expiration du TTL, la dernière copie est
  conservée (``get_perime``) pour le mode dégradé décidé dans ``base.py``.
  Une invalidation (écriture CONFIRMÉE par Grist) la supprime : on ne sert
  jamais une copie antérieure à une écriture confirmée ;
- **copie périmée** (``perimer``, écriture en ÉCHEC) : la copie n'est plus
  fraîche (relecture forcée au prochain accès, génération changée) mais reste
  servie comme copie de secours si Grist est en panne. Une écriture refusée
  pendant une panne ne prive donc pas tous les utilisateurs du mode dégradé.
"""

import copy
import threading
import time
from collections.abc import Callable
from typing import cast


class _LectureEnCours:
    """Lecture Grist en vol, partagée par les appels arrivés pendant qu'elle dure."""

    __slots__ = ("terminee", "resultat", "erreur")

    def __init__(self) -> None:
        self.terminee = threading.Event()
        self.resultat: list[dict] | None = None
        self.erreur: BaseException | None = None


class TableCache:
    """Cache par table : ``get``/``set``/``invalidate``, TTL en secondes.

    ``max_entries`` borne le nombre d'entrées (12 tables + clés de choix :
    largement en dessous en usage normal) — garde-fou contre une dérive
    mémoire si des clés dynamiques étaient introduites par erreur.

    ``stale_max_seconds`` : âge maximal (depuis la lecture Grist) d'une copie
    de secours servie en mode dégradé — 0 désactive le mode dégradé.

    ``attente_lecture_seconds`` : attente maximale du résultat d'une lecture
    menée par un autre thread (au-delà : ``TimeoutError``). La lecture menée
    est elle-même bornée par l'échéance totale de l'appel HTTP
    (``GRIST_TIMEOUT_TOTAL``, voir grist_session.py) ; ce plafond reste un
    garde-fou pour les threads en attente.
    """

    def __init__(
        self,
        ttl_seconds: int = 300,
        clock: Callable[[], float] = time.monotonic,
        max_entries: int = 64,
        stale_max_seconds: int = 0,
        attente_lecture_seconds: float = 60.0,
    ):
        self._ttl = ttl_seconds
        self._clock = clock
        self._max_entries = max_entries
        self._stale_max = stale_max_seconds
        self._attente_lecture = attente_lecture_seconds
        self._entries: dict[str, tuple[float, list[dict]]] = {}
        # Tables dont la copie n'est plus fraîche, mais reste copie de secours
        self._perimees: set[str] = set()
        # Génération = (époque globale, compteur de la table)
        self._epoque = 0
        self._generations: dict[str, int] = {}
        self._en_vol: dict[tuple[str, tuple[int, int]], _LectureEnCours] = {}
        self._lock = threading.Lock()

    # --- Lecture / écriture élémentaires ---

    def get(self, table_id: str) -> list[dict] | None:
        """Copie FRAÎCHE (âge < TTL) ou None. Une copie expirée reste
        disponible pour ``get_perime`` (mode dégradé)."""
        with self._lock:
            entry = self._entries.get(table_id)
            if entry is None or not self._fraiche(table_id, entry[0]):
                return None
            return entry[1]

    def get_perime(self, table_id: str) -> tuple[list[dict], float] | None:
        """Dernière copie connue, même expirée, avec son âge en secondes —
        None si absente, invalidée ou plus vieille que ``stale_max_seconds``."""
        with self._lock:
            entry = self._entries.get(table_id)
            if entry is None:
                return None
            stored_at, records = entry
            age = self._clock() - stored_at
            if age >= self._stale_max:
                return None
            return records, age

    def generation(self, table_id: str) -> tuple[int, int]:
        """Jeton de version de la table : change à chaque invalidation."""
        with self._lock:
            return self._generation(table_id)

    def set(
        self,
        table_id: str,
        records: list[dict],
        generation: tuple[int, int] | None = None,
    ) -> bool:
        """Met en cache. Avec ``generation`` : refuse (False) si la table a été
        invalidée depuis que ce jeton a été pris (lecture devenue périmée)."""
        with self._lock:
            if generation is not None and generation != self._generation(table_id):
                return False
            self._stocker(table_id, records)
            return True

    def invalidate(self, table_id: str) -> None:
        """Supprime la copie (fraîche ET de secours) et change la génération."""
        with self._lock:
            self._entries.pop(table_id, None)
            self._perimees.discard(table_id)
            self._generations[table_id] = self._generations.get(table_id, 0) + 1

    def perimer(self, table_id: str) -> None:
        """Copie plus fraîche (relecture forcée) mais GARDÉE comme copie de
        secours (``get_perime``, son âge reste celui de la lecture Grist) ;
        génération changée : une lecture en vol, commencée avant, n'est pas
        mise en cache. Pour une écriture en échec (voir ``base.py``)."""
        with self._lock:
            if table_id in self._entries:
                self._perimees.add(table_id)
            self._generations[table_id] = self._generations.get(table_id, 0) + 1

    def invalidate_all(self) -> None:
        with self._lock:
            self._entries.clear()
            self._perimees.clear()
            self._epoque += 1

    # --- Lecture unique par table ---

    def obtenir(self, table_id: str, charger: Callable[[], list[dict]]) -> list[dict]:
        """Copie fraîche, sinon UNE lecture via ``charger`` partagée par tous
        les appels concurrents de la même génération.

        Le thread meneur exécute ``charger`` hors verrou ; les autres attendent
        son résultat, ou reçoivent son erreur (une panne n'est pas rejouée en
        série par chaque appel en attente). Le résultat n'est mis en cache que
        si la table n'a pas été invalidée pendant la lecture.
        """
        with self._lock:
            entry = self._entries.get(table_id)
            if entry is not None and self._fraiche(table_id, entry[0]):
                return entry[1]
            generation = self._generation(table_id)
            cle = (table_id, generation)
            lecture = self._en_vol.get(cle)
            meneur = lecture is None
            if lecture is None:
                lecture = _LectureEnCours()
                self._en_vol[cle] = lecture

        if not meneur:
            return self._attendre(lecture)

        try:
            records = charger()
        except BaseException as exc:
            lecture.erreur = exc
            raise
        else:
            lecture.resultat = records
            with self._lock:
                if generation == self._generation(table_id):
                    self._stocker(table_id, records)
            return records
        finally:
            with self._lock:
                self._en_vol.pop(cle, None)
            lecture.terminee.set()

    def _attendre(self, lecture: _LectureEnCours) -> list[dict]:
        if not lecture.terminee.wait(self._attente_lecture):
            raise TimeoutError("Lecture concurrente trop longue")
        if lecture.erreur is not None:
            if not isinstance(lecture.erreur, Exception):
                # Meneur interrompu (arrêt du processus…) : rien à propager tel quel
                raise TimeoutError("Lecture concurrente interrompue")
            # Copie : la même instance levée dans plusieurs threads verrait
            # ses tracebacks s'entremêler
            try:
                erreur = copy.copy(lecture.erreur)
            except Exception:
                erreur = lecture.erreur
            raise erreur
        # Sans erreur, le meneur a toujours posé son résultat avant de signaler
        return cast(list[dict], lecture.resultat)

    # --- Interne (appelé sous verrou) ---

    def _generation(self, table_id: str) -> tuple[int, int]:
        return (self._epoque, self._generations.get(table_id, 0))

    def _fraiche(self, table_id: str, stored_at: float) -> bool:
        return table_id not in self._perimees and self._clock() - stored_at < self._ttl

    def _stocker(self, table_id: str, records: list[dict]) -> None:
        if table_id not in self._entries and len(self._entries) >= self._max_entries:
            # Éviction de l'entrée la plus ancienne (insertion ordonnée)
            evincee = next(iter(self._entries))
            self._entries.pop(evincee)
            self._perimees.discard(evincee)
        self._entries[table_id] = (self._clock(), records)
        self._perimees.discard(table_id)
