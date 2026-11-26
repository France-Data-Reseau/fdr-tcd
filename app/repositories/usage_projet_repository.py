"""Repository des usages de cas d'usage par projet (table BDD_UsagesProjets).

Une ligne = un cas d'usage mis en œuvre dans un projet, avec ses propres
départements, solutions, connectivités et avancement. La clé naturelle est le
couple (projet, cas d'usage) : au plus une ligne par couple en principe.

Pas de contrainte d'unicité côté Grist : si un doublon apparaît malgré tout
(écriture en délai dépassé mais appliquée), la ligne la plus récente fait foi
partout (``find``) et l'enregistrement met à jour toutes les lignes du couple.
"""

import logging
from typing import Protocol

from app.repositories.base import BaseGristRepository, GristError
from app.repositories.types import TABLE_PROJETS, TABLE_USAGES_PROJETS, UsageProjetRecord

logger = logging.getLogger(__name__)


class UsageProjetRepositoryProtocol(Protocol):
    def list_all(self) -> list[UsageProjetRecord]: ...

    def for_projet(self, projet_id: int) -> list[UsageProjetRecord]: ...

    def find(self, projet_id: int, cas_id: int) -> UsageProjetRecord | None: ...

    def for_couple_frais(self, projet_id: int, cas_id: int) -> list[UsageProjetRecord]: ...

    def for_projet_frais(self, projet_id: int) -> list[UsageProjetRecord]: ...

    def create(self, fields: dict) -> int: ...

    def update(self, record_id: int, fields: dict) -> None: ...


class GristUsageProjetRepository(BaseGristRepository[UsageProjetRecord]):
    table_id = TABLE_USAGES_PROJETS
    # Les colonnes compilées de BDD_Projets sont des formules sur cette table
    tables_dependantes = (TABLE_PROJETS,)

    def list_all(self) -> list[UsageProjetRecord]:
        """Lecture tolérante : un document pas encore migré (table absente)
        donne une liste vide plutôt que de casser fiche et cartographie — le
        contrôle de schéma au démarrage signale l'absence (log CRITICAL)."""
        try:
            return super().list_all()
        except GristError as exc:
            if exc.status != 404:
                raise
            logger.warning("BDD_UsagesProjets absente — migration non appliquée ?")
            return []

    def _lecture_fraiche(self, **criteres: int) -> list[UsageProjetRecord]:
        """Relit Grist en ignorant le cache — avant toute création ou
        enregistrement, pour ne pas dupliquer un usage qu'une écriture
        précédente aurait déjà créé. Lecture FILTRÉE côté Grist : seules les
        lignes du projet (ou du couple) transitent, pas la table entière."""
        try:
            return self._lire_filtre_frais(**criteres)
        except GristError as exc:
            if exc.status != 404:
                raise
            logger.warning("BDD_UsagesProjets absente — migration non appliquée ?")
            return []

    def for_projet(self, projet_id: int) -> list[UsageProjetRecord]:
        return [r for r in self.list_all() if r.get("projet") == projet_id]

    def for_projet_frais(self, projet_id: int) -> list[UsageProjetRecord]:
        return self._lecture_fraiche(projet=projet_id)

    def for_couple_frais(self, projet_id: int, cas_id: int) -> list[UsageProjetRecord]:
        return self._lecture_fraiche(projet=projet_id, cas_usage=cas_id)

    def find(self, projet_id: int, cas_id: int) -> UsageProjetRecord | None:
        """La ligne du couple — la plus récente (id max) en cas de doublon,
        comme partout ailleurs (fiche, cartographie)."""
        lignes = [
            r for r in self.list_all()
            if r.get("projet") == projet_id and r.get("cas_usage") == cas_id
        ]
        return max(lignes, key=lambda r: r["id"]) if lignes else None
