"""Étanchéité de la couche repositories (AGENTS.md, invariant n°1) — test AST.

Les idiomes Grist ne remontent pas au-dessus de app/repositories/ :
- aucun littéral ``'L'`` (marqueur de RefList ``['L', id…]``) ailleurs dans app/ ;
- aucun appel direct au client pygrister (``list_records``, ``add_records``…)
  ni tuple ``(status, data)`` déballé hors de la couche ;
- pygrister n'est importé hors de la couche que par la racine de composition
  (``app/dependencies.py``, type du client partagé).

Écart ASSUMÉ et documenté dans les docstrings : l'encodage et le décodage des
RefList restent centralisés dans ``app/repositories/base.py``, mais quelques
modules appellent ses HELPERS (liste blanche ci-dessous). Le périmètre actuel
est FIGÉ : un nouveau module qui s'en sert, ou un module qui ne s'en sert
plus, fait échouer le test — c'est une décision d'architecture, pas un détail.
Les scripts d'exploitation (scripts/) parlent directement à Grist et ne sont
pas concernés.
"""

import ast
import re
from collections import defaultdict
from pathlib import Path

RACINE = Path(__file__).resolve().parents[2]
APP = RACINE / "app"
COUCHE_GRIST = "app/repositories/"
MODULE_BASE = "app.repositories.base"

# Helpers d'encodage/décodage Grist utilisables hors de la couche (base.py)
HELPERS_AUTORISES = frozenset({"ref_ids", "to_reflist", "extract_values", "first_value"})
# Seuls noms importables de base.py hors de la couche (GristError : erreur sobre)
IMPORTS_BASE_AUTORISES = HELPERS_AUTORISES | {"GristError"}

# Périmètre FIGÉ au 25/11/2026 (commit d'intégration des correctifs d'audit)
PERIMETRE_HELPERS: dict[str, frozenset[str]] = {
    "app/api/projets.py": frozenset({"ref_ids"}),
    "app/core/emojis.py": frozenset({"extract_values"}),
    "app/core/templating.py": frozenset({"first_value", "ref_ids"}),
    "app/dependencies.py": frozenset({"ref_ids"}),
    "app/services/collectivite_service.py": frozenset({"extract_values", "ref_ids"}),
    "app/services/projet_service.py": frozenset({"extract_values", "ref_ids", "to_reflist"}),
    "app/services/restitution_service.py": frozenset(
        {"extract_values", "first_value", "ref_ids"}
    ),
}

# Helpers exposés aux templates (templating.py) et templates qui s'en servent
GLOBALS_JINJA_GRIST = ("grist_field", "ref_ids_of")
PERIMETRE_TEMPLATES: dict[str, frozenset[str]] = {
    "templates/accueil.html": frozenset({"grist_field"}),
    "templates/collectivite.html": frozenset({"grist_field"}),
    "templates/partenaire.html": frozenset({"grist_field"}),
    "templates/projet_form.html": frozenset({"grist_field", "ref_ids_of"}),
}

# pygrister hors de la couche : racine de composition uniquement
IMPORTS_PYGRISTER_AUTORISES = {"app/dependencies.py": frozenset({"pygrister.api"})}

# Méthodes de données du client pygrister (retours (status, data))
METHODES_PYGRISTER = frozenset({
    "list_records", "add_records", "update_records", "add_update_records", "delete_rows",
    "list_cols", "add_cols", "update_cols", "add_update_cols", "delete_column",
    "list_tables", "add_tables", "update_tables", "run_sql", "run_sql_with_args",
    "download_table", "download_csv", "download_excel", "download_sqlite", "download_schema",
    "see_doc", "apicall",
})
# Noms qui trahissent un tuple (status, data) déballé
NOMS_STATUT = frozenset({"status", "statut", "status_code", "code_http"})


def _modules_hors_couche() -> dict[str, ast.Module]:
    modules = {}
    for chemin in sorted(APP.rglob("*.py")):
        relatif = chemin.relative_to(RACINE).as_posix()
        if relatif.startswith(COUCHE_GRIST):
            continue
        modules[relatif] = ast.parse(chemin.read_text(encoding="utf-8"), filename=relatif)
    return modules


MODULES = _modules_hors_couche()


def _imports_depuis(module: ast.Module, origine: str) -> set[str]:
    """Noms importés depuis ``origine`` (y compris dans une fonction)."""
    noms: set[str] = set()
    for noeud in ast.walk(module):
        if isinstance(noeud, ast.ImportFrom) and noeud.module == origine:
            noms.update(alias.name for alias in noeud.names)
    return noms


def test_couche_et_modules_trouves():
    assert (APP / "repositories" / "base.py").is_file()
    assert {"app/main.py", "app/dependencies.py", "app/services/projet_service.py"} <= set(
        MODULES
    )


def test_helpers_autorises_existent_dans_base():
    source = (APP / "repositories" / "base.py").read_text(encoding="utf-8")
    for helper in IMPORTS_BASE_AUTORISES:
        assert re.search(rf"^(def|class) {helper}\b", source, re.M), helper


def test_aucun_litteral_L_de_reflist_hors_repositories():
    fautes = [
        f"{fichier}:{noeud.lineno}"
        for fichier, module in MODULES.items()
        for noeud in ast.walk(module)
        if isinstance(noeud, ast.Constant) and noeud.value == "L"
    ]
    assert fautes == [], "RefList ['L', …] : passer par to_reflist / ref_ids de base.py"


def test_aucun_appel_direct_au_client_pygrister():
    fautes = [
        f"{fichier}:{noeud.lineno} .{noeud.func.attr}()"
        for fichier, module in MODULES.items()
        for noeud in ast.walk(module)
        if isinstance(noeud, ast.Call)
        and isinstance(noeud.func, ast.Attribute)
        and noeud.func.attr in METHODES_PYGRISTER
    ]
    assert fautes == []


def test_aucun_tuple_status_data_hors_repositories():
    fautes = []
    for fichier, module in MODULES.items():
        for noeud in ast.walk(module):
            cibles = []
            if isinstance(noeud, ast.Assign):
                cibles = noeud.targets
            elif isinstance(noeud, ast.For | ast.AsyncFor | ast.comprehension):
                cibles = [noeud.target]
            for cible in cibles:
                if (
                    isinstance(cible, ast.Tuple)
                    and cible.elts
                    and isinstance(cible.elts[0], ast.Name)
                    and cible.elts[0].id in NOMS_STATUT
                ):
                    fautes.append(f"{fichier}:{cible.lineno}")
    assert fautes == [], "tuple (status, data) de pygrister hors de app/repositories/"


def test_pygrister_importe_seulement_par_la_racine_de_composition():
    trouves: dict[str, set[str]] = defaultdict(set)
    for fichier, module in MODULES.items():
        for noeud in ast.walk(module):
            if isinstance(noeud, ast.Import):
                noms = [alias.name for alias in noeud.names]
            elif isinstance(noeud, ast.ImportFrom) and noeud.module:
                noms = [noeud.module]
            else:
                continue
            for nom in noms:
                if nom == "pygrister" or nom.startswith("pygrister."):
                    trouves[fichier].add(nom)
    assert {f: frozenset(n) for f, n in trouves.items()} == IMPORTS_PYGRISTER_AUTORISES


def test_base_importee_hors_couche_seulement_pour_les_noms_autorises():
    for fichier, module in MODULES.items():
        for noeud in ast.walk(module):
            if isinstance(noeud, ast.Import):
                assert MODULE_BASE not in {a.name for a in noeud.names}, fichier
            if isinstance(noeud, ast.ImportFrom) and noeud.module == "app.repositories":
                assert "base" not in {a.name for a in noeud.names}, fichier
        interdits = _imports_depuis(module, MODULE_BASE) - IMPORTS_BASE_AUTORISES
        assert not interdits, f"{fichier} importe {sorted(interdits)} de base.py"


def test_perimetre_des_helpers_fige():
    """Ajouter un module à la liste : décision d'architecture (AGENTS.md,
    docs_architecture/01_ARCHITECTURE.md), pas un réflexe pour faire passer
    le test. En retirer un : bienvenu, mettre la liste à jour."""
    actuel = {}
    for fichier, module in MODULES.items():
        helpers = _imports_depuis(module, MODULE_BASE) & HELPERS_AUTORISES
        if helpers:
            actuel[fichier] = frozenset(helpers)
    assert actuel == PERIMETRE_HELPERS


def test_templates_sans_marqueur_de_reflist():
    fautes = []
    for chemin in sorted((RACINE / "templates").rglob("*.html")):
        source = chemin.read_text(encoding="utf-8")
        for expression in re.findall(r"\{\{.*?\}\}|\{%.*?%\}", source, re.S):
            if re.search(r"""(['"])L\1""", expression):
                fautes.append(f"{chemin.name} : {expression.strip()}")
    assert fautes == []


def test_perimetre_des_helpers_dans_les_templates_fige():
    actuel = {}
    for chemin in sorted((RACINE / "templates").rglob("*.html")):
        source = chemin.read_text(encoding="utf-8")
        utilises = {nom for nom in GLOBALS_JINJA_GRIST if re.search(rf"\b{nom}\s*\(", source)}
        if utilises:
            actuel[chemin.relative_to(RACINE).as_posix()] = frozenset(utilises)
    assert actuel == PERIMETRE_TEMPLATES


def test_le_controle_ast_detecte_les_ecarts():
    """Le test n'est pas muet : chaque motif interdit est bien repéré."""
    exemple = ast.parse(
        "status, data = api.list_records('BDD_Projets')\n"
        "champs = {'projets': ['L', 1, 2]}\n"
        "for statut, corps in reponses:\n    pass\n"
    )
    constantes = [n for n in ast.walk(exemple) if isinstance(n, ast.Constant) and n.value == "L"]
    appels = [
        n for n in ast.walk(exemple)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
        and n.func.attr in METHODES_PYGRISTER
    ]
    tuples = [
        n for n in ast.walk(exemple)
        if isinstance(n, ast.Assign | ast.For)
        and isinstance(t := (n.targets[0] if isinstance(n, ast.Assign) else n.target), ast.Tuple)
        and isinstance(t.elts[0], ast.Name) and t.elts[0].id in NOMS_STATUT
    ]
    assert len(constantes) == 1 and len(appels) == 1 and len(tuples) == 2
