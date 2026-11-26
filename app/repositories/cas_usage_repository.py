"""Repository des cas d'usage (table BDD_CasUsages).

Un cas d'usage peut être lié à PLUSIEURS projets (RefList ``projets``) :
la liaison AJOUTE le projet à la liste existante, sans écraser.
"""

from typing import Protocol

from app.repositories.base import (
    BaseGristRepository,
    EnregistrementIntrouvable,
    extract_values,
    ref_ids,
    to_reflist,
)
from app.repositories.types import TABLE_CAS_USAGES, TABLE_PROJETS, CasUsageRecord


class CasUsageRepositoryProtocol(Protocol):
    def list_all(self) -> list[CasUsageRecord]: ...

    def get(self, record_id: int) -> CasUsageRecord | None: ...

    def for_projet(self, projet_id: int) -> list[CasUsageRecord]: ...

    def themes(self) -> list[str]: ...

    def by_theme(self) -> dict[str, list[CasUsageRecord]]: ...

    def create_for_projet(self, nom: str, theme: str, projet_id: int) -> int: ...

    def definir_theme_si_vide(self, cas_id: int, theme: str) -> bool: ...

    def link_to_projet(self, cas_id: int, projet_id: int) -> bool: ...

    def unlink_from_projet(self, cas_id: int, projet_id: int) -> bool: ...


class GristCasUsageRepository(BaseGristRepository[CasUsageRecord]):
    table_id = TABLE_CAS_USAGES
    # BDD_Projets.cas_usages et .themes sont des formules sur cette table
    tables_dependantes = (TABLE_PROJETS,)

    def for_projet(self, projet_id: int) -> list[CasUsageRecord]:
        return [
            r for r in self.list_all() if projet_id in ref_ids(r.get("projets"))
        ]

    def themes(self) -> list[str]:
        """Thèmes présents dans les cas d'usage (triés — comportement v1)."""
        themes: set[str] = set()
        for record in self.list_all():
            themes.update(extract_values(record.get("theme")))
        return sorted(themes)

    def by_theme(self) -> dict[str, list[CasUsageRecord]]:
        """Cas d'usage groupés par thème (un cas multi-thèmes apparaît
        dans chaque groupe)."""
        groupes: dict[str, list[CasUsageRecord]] = {}
        for record in self.list_all():
            if not record.get("nom"):
                continue
            for theme in extract_values(record.get("theme")):
                groupes.setdefault(theme, []).append(record)
        return groupes

    def create_for_projet(self, nom: str, theme: str, projet_id: int) -> int:
        return self.create(
            {"nom": nom, "theme": theme, "projets": to_reflist([projet_id])}
        )

    def definir_theme_si_vide(self, cas_id: int, theme: str) -> bool:
        """Écrit ``theme`` (colonne de DONNÉES, pas une formule) sur un cas qui
        n'en a AUCUN — décidé sur une relecture fraîche, sous le verrou de la
        table. False (aucune écriture) si le cas est inconnu ou a déjà un
        thème. L'écriture invalide aussi BDD_Projets (colonne ``themes``)."""
        with self._verrou_ecriture():
            record = self._lire_un_frais(cas_id)
            if record is None or extract_values(record.get("theme")):
                return False
            self.update(cas_id, {"theme": theme})
            return True

    def link_to_projet(self, cas_id: int, projet_id: int) -> bool:
        """Ajoute le projet à la RefList du cas. False si cas inconnu ou déjà lié
        — décidé sur une relecture fraîche, jamais sur le cache."""
        try:
            return self.add_to_reflist(cas_id, "projets", projet_id)
        except EnregistrementIntrouvable:
            return False

    def unlink_from_projet(self, cas_id: int, projet_id: int) -> bool:
        """Retire le projet de la RefList du cas (le cas d'usage lui-même est
        conservé). False si le cas est inconnu ou pas lié à ce projet."""
        try:
            return self.remove_from_reflist(cas_id, "projets", projet_id)
        except EnregistrementIntrouvable:
            return False
