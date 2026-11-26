"""Repository des solutions (table BDD_Solutions) — lecture et création.

Une solution peut être créée depuis le formulaire d'un cas d'usage de projet
(nom, type, partenaire). Les lectures partagent le cache de la table avec
``reference_repository`` (même clé : l'identifiant de table), donc une création
est aussitôt visible dans les listes de choix.
"""

from typing import Protocol

from app.repositories.base import BaseGristRepository
from app.repositories.types import TABLE_SOLUTIONS, SolutionRecord


class SolutionRepositoryProtocol(Protocol):
    def list_all(self) -> list[SolutionRecord]: ...

    def create(self, fields: dict) -> int: ...


class GristSolutionRepository(BaseGristRepository[SolutionRecord]):
    table_id = TABLE_SOLUTIONS
    # BDD_Solutions.projets est une formule interne à cette table : aucune
    # autre table ne dépend du contenu d'une solution
