"""Vérification (lecture seule) du schéma Grist réel contre le schéma attendu.

Référence : KIT_REBUILD_V2/SCHEMA_GRIST.md (état au 2026-06-11). On vérifie la
présence des tables et des colonnes dont l'application dépend — pas l'absence
de colonnes supplémentaires (ajouts inoffensifs).

Usage :
- CLI : ``uv run python -m scripts.check_grist_schema`` (exit 1 si divergence,
  exit 2 si la vérification est impossible : erreur HTTP de Grist) ;
- au démarrage de l'app (lifespan) puis toutes les 6 h : log CRITICAL si
  divergence, sans bloquer.

Une erreur HTTP de Grist (500, 429, 401…) n'est PAS une divergence : elle lève
``VerificationImpossible`` (l'appelant la journalise à part — une panne
passagère ne doit pas déclencher l'alerte « schéma divergent »).
"""

import logging
import sys

from pygrister.api import GristApi

logger = logging.getLogger(__name__)


class VerificationImpossible(Exception):
    """Grist a répondu par une erreur HTTP : schéma non vérifié. Message
    sobre (ni doc ID, ni URL, ni corps de réponse)."""

    def __init__(self, statut: int, objet: str):
        super().__init__(f"{objet} illisible (HTTP {statut})")
        self.statut = statut

# Colonnes minimales requises par l'application, par table.
SCHEMA_ATTENDU: dict[str, set[str]] = {
    "BDD_CasUsages": {"nom", "theme", "projets", "domaine", "connectivites"},
    "BDD_Collectivites": {
        "nom", "siren", "logo", "url_logo", "statut", "couverture", "num_dep",
        "departement", "region", "site_web", "adresse", "latitude", "longitude", "projets",
        "fnccr", "num", "eau", "aode", "tre", "ep", "dec",
    },
    "BDD_Connectivites": {"nom", "projets"},
    "BDD_Contrats": {"nom"},
    "BDD_Departements": {"nom", "num_dep", "region", "projets"},
    "BDD_Documents": {"titre", "lien", "projet", "type", "annee"},
    "BDD_Partenaires": {"nom", "roles", "url", "projets"},
    "BDD_Programmes": {"nom", "info_web", "echelle", "projets"},
    "BDD_Projets": {
        "nom", "collectivites_porteuses", "description",
        "connectivites", "themes", "avancement", "partenaires", "dev_interne",
        "solutions", "cas_usages", "echelle", "mutualisation", "soutien", "programmes",
        "contrats", "departements", "region", "documents",
        # Compilées depuis BDD_UsagesProjets (scripts/migration_usages_projets.py)
        "usages", "connectivites_compilees", "solutions_compilees",
        "departements_compiles", "avancement_compile", "region_compilee",
    },
    "BDD_Solutions": {"nom", "type", "partenaire", "projets"},
    "BDD_UsagesProjets": {
        "projet", "cas_usage", "departements", "solutions", "connectivites",
        "avancement", "intitule", "nom", "description",
    },
    "BDD_Utilisateurs": {
        "nom", "prenom", "email", "organisation", "droits", "collectivite",
        "date_inscription",
    },
}


def verifier_schema(grist: GristApi) -> list[str]:
    """Retourne la liste des divergences (vide = schéma conforme).

    Lève ``VerificationImpossible`` dès la première erreur HTTP (liste des
    tables ou colonnes d'une table illisibles) : ce n'est pas une divergence."""
    divergences: list[str] = []

    status, tables = grist.list_tables()
    if status >= 300:
        raise VerificationImpossible(status, "Liste des tables")
    tables_reelles = {t["id"] for t in tables}

    for table_id, colonnes_attendues in SCHEMA_ATTENDU.items():
        if table_id not in tables_reelles:
            divergences.append(f"Table absente : {table_id}")
            continue
        status, colonnes = grist.list_cols(table_id, hidden=True)
        if status >= 300:
            raise VerificationImpossible(status, f"Colonnes de {table_id}")
        reelles = {c["id"] for c in colonnes}
        for manquante in sorted(colonnes_attendues - reelles):
            divergences.append(f"Colonne absente : {table_id}.{manquante}")

    return divergences


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from app.dependencies import get_grist_api

    try:
        divergences = verifier_schema(get_grist_api())
    except VerificationImpossible as exc:
        logger.error("Vérification du schéma impossible : %s", exc)
        return 2
    if divergences:
        for d in divergences:
            logger.error(d)
        logger.error("Schéma Grist DIVERGENT (%d écarts)", len(divergences))
        return 1
    logger.info("Schéma Grist conforme à SCHEMA_GRIST.md")
    return 0


if __name__ == "__main__":
    sys.exit(main())
