"""Migration ADDITIVE : table BDD_UsagesProjets + colonnes compilées de BDD_Projets.

Une ligne de BDD_UsagesProjets = un cas d'usage mis en œuvre dans un projet,
avec ses propres départements, solutions, connectivités et avancement. Le
projet compile ces valeurs dans de NOUVELLES colonnes formule.

Usage (dans un conteneur qui porte les variables GRIST_*, ex. le service app) :

    python scripts/migration_usages_projets.py                    # à blanc
    python scripts/migration_usages_projets.py --appliquer --sauvegarde /tmp/x.grist
      [--maj-formules]      met à jour les formules des colonnes compilées
                            créées par ce script si elles diffèrent
      [--controle-complet]  compare compilé/historique sur TOUS les projets

Garanties :
- AUCUNE suppression ni modification de donnée existante : ajout de table, de
  colonnes et de lignes ; seule exception, sur option explicite
  (``--maj-formules``), la formule des colonnes compilées propres à ce script ;
- toute écriture exige une sauvegarde complète préalable du document (.grist) ;
- relançable : table, colonnes et usages déjà présents sont ignorés. Les
  valeurs historiques du projet ne sont reprises QUE pour un projet qui n'a
  encore aucun usage (première migration). Un usage manquant d'un projet déjà
  migré est créé vide : l'application le signale « à compléter » ;
- les départements ne sont jamais recopiés dans les usages : la compilation
  réunit déjà ceux du projet ;
- contrôle final : compilé == historique pour les projets qui n'avaient aucun
  usage avant l'exécution (ou tous avec ``--controle-complet``).

Volontairement autonome (requests seul) : exécutable sans l'application.
"""

import json
import os
import sys
from typing import Any

import requests

TABLE = "BDD_UsagesProjets"

# Ordre de maturité (validé par Victor, 2026-11-23) : le projet retient l'usage
# le plus avancé.
ORDRE_AVANCEMENT = [
    "Emergence",
    "Expérimentation",
    "Déploiement - Passage à l'échelle",
    "Exploitation partielle",
    "Exploitation nominale",
]

FORMULE_INTITULE = '"%s · %s" % ($projet.nom, $cas_usage.nom)'

_LOOKUP = "BDD_UsagesProjets.lookupRecords(projet=$id)"
# Usages pris en compte : ceux dont le cas d'usage est TOUJOURS lié au projet
# (un usage orphelin — cas délié directement dans Grist — ne compte plus)
_USAGES_LIES = (
    f"[u for u in {_LOOKUP} "
    "if u.cas_usage and $id in [p.id for p in u.cas_usage.projets]]"
)


def _formule_union(colonne: str) -> str:
    """Union des références des usages ; repli sur la valeur historique du
    projet quand il n'a AUCUN usage (projets sans cas d'usage)."""
    return (
        f"usages = {_USAGES_LIES}\n"
        f"if not usages:\n"
        f"  return [r.id for r in ${colonne}]\n"
        f"ids = []\n"
        f"for u in usages:\n"
        f"  for r in u.{colonne}:\n"
        f"    if r.id not in ids:\n"
        f"      ids.append(r.id)\n"
        f"return ids"
    )


FORMULE_DEPARTEMENTS = (
    "ids = [d.id for d in $departements]\n"
    f"for u in {_USAGES_LIES}:\n"
    "  for d in u.departements:\n"
    "    if d.id not in ids:\n"
    "      ids.append(d.id)\n"
    "return ids"
)

FORMULE_AVANCEMENT = (
    f"ORDRE = {json.dumps(ORDRE_AVANCEMENT, ensure_ascii=False)}\n"
    f"usages = {_USAGES_LIES}\n"
    "if not usages:\n"
    "  return $avancement\n"
    "valeurs = [u.avancement for u in usages if u.avancement in ORDRE]\n"
    'return max(valeurs, key=ORDRE.index) if valeurs else ""'
)

FORMULE_REGION = (
    'return ", ".join(sorted({d.region for d in $departements_compiles if d.region}))'
)

# (id, type, libellé, formule ou None) — colonnes de la nouvelle table
COLONNES_USAGES = [
    ("projet", "Ref:BDD_Projets", "Projet", None),
    ("cas_usage", "Ref:BDD_CasUsages", "Cas d'usage", None),
    ("departements", "RefList:BDD_Departements", "Départements", None),
    ("solutions", "RefList:BDD_Solutions", "Solutions", None),
    ("connectivites", "RefList:BDD_Connectivites", "Connectivités", None),
    ("avancement", "Choice", "Avancement", None),
    ("intitule", "Text", "Intitulé", FORMULE_INTITULE),
    # Ajoutées le 2026-11-23 (relancer le script les ajoute à une table existante)
    ("nom", "Text", "Nom dans le projet", None),
    ("description", "Text", "Description", None),
]

# Nouvelles colonnes FORMULE de BDD_Projets (jamais écrites par l'application)
COLONNES_PROJETS = [
    ("usages", f"RefList:{TABLE}", "Usages", _LOOKUP),
    ("connectivites_compilees", "RefList:BDD_Connectivites",
     "Connectivités (compilées)", _formule_union("connectivites")),
    ("solutions_compilees", "RefList:BDD_Solutions",
     "Solutions (compilées)", _formule_union("solutions")),
    ("departements_compiles", "RefList:BDD_Departements",
     "Départements (compilés)", FORMULE_DEPARTEMENTS),
    ("avancement_compile", "Choice", "Avancement (compilé)", FORMULE_AVANCEMENT),
    ("region_compilee", "Text", "Région (compilée)", FORMULE_REGION),
]

# Colonne affichée dans Grist pour chaque référence (table cible → colonne)
AFFICHAGE = {
    "BDD_Projets": "nom", "BDD_CasUsages": "nom", "BDD_Departements": "nom",
    "BDD_Solutions": "nom", "BDD_Connectivites": "nom", TABLE: "intitule",
}


class Grist:
    def __init__(self) -> None:
        home = os.environ["GRIST_SERVER_URL"].rstrip("/")
        self.base = f"{home}/api/docs/{os.environ['GRIST_DOC_ID']}"
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {os.environ['GRIST_API_KEY']}"

    def _ok(self, r: requests.Response) -> requests.Response:
        if r.status_code >= 300:
            raise RuntimeError(f"Grist HTTP {r.status_code} : {r.text[:300]}")
        return r

    def get(self, chemin: str) -> dict:
        return self._ok(self.s.get(f"{self.base}{chemin}", timeout=60)).json()

    def post(self, chemin: str, corps: Any) -> dict:
        return self._ok(self.s.post(f"{self.base}{chemin}", json=corps, timeout=120)).json()

    def tables(self) -> list[str]:
        return [t["id"] for t in self.get("/tables")["tables"]]

    def colonnes(self, table: str) -> dict[str, dict]:
        cols = self.get(f"/tables/{table}/columns?hidden=true")["columns"]
        return {c["id"]: c["fields"] for c in cols}

    def records(self, table: str) -> list[dict]:
        return [{"id": r["id"], **r["fields"]}
                for r in self.get(f"/tables/{table}/records")["records"]]

    def sauvegarder(self, chemin: str) -> int:
        r = self._ok(self.s.get(f"{self.base}/download", timeout=300))
        with open(chemin, "wb") as f:
            f.write(r.content)
        return len(r.content)


def _ids(valeur: object) -> list[int]:
    if isinstance(valeur, list) and valeur and valeur[0] == "L":
        return [int(i) for i in valeur[1:]]
    return []


def _reflist(ids: list[int]) -> list | None:
    return ["L", *ids] if ids else None


def usages_a_creer(
    projets: dict[int, dict], cas: list[dict], usages_existants: list[dict]
) -> list[dict]:
    """Une ligne par lien projet ↔ cas d'usage sans usage. Les valeurs
    historiques du projet ne sont reprises que s'il n'a ENCORE AUCUN usage
    (première migration) : un projet déjà migré peut avoir été modifié depuis,
    ses colonnes historiques sont alors périmées."""
    deja = {(u.get("projet"), u.get("cas_usage")) for u in usages_existants}
    projets_deja_migres = {u.get("projet") for u in usages_existants}
    a_creer = []
    for c in cas:
        for pid in _ids(c.get("projets")):
            p = projets.get(pid)
            if p is None or (pid, c["id"]) in deja:
                continue
            deja.add((pid, c["id"]))
            champs: dict = {"projet": pid, "cas_usage": c["id"]}
            if pid not in projets_deja_migres:
                avancement = p.get("avancement") or ""
                champs.update({
                    "solutions": _reflist(_ids(p.get("solutions"))),
                    "connectivites": _reflist(_ids(p.get("connectivites"))),
                    "avancement": avancement if avancement in ORDRE_AVANCEMENT else "",
                })
            a_creer.append(champs)
    return a_creer


def _champs_colonne(type_: str, libelle: str, formule: str | None,
                    widget: str | None = None) -> dict:
    champs: dict = {"type": type_, "label": libelle}
    if formule is not None:
        champs.update({"isFormula": True, "formula": formule})
    if widget is not None:
        champs["widgetOptions"] = widget  # chaîne JSON simple (pas de double encodage)
    return champs


def _widget_avancement(g: Grist) -> str:
    """Mêmes couleurs que BDD_Projets.avancement, choix dans l'ordre de maturité."""
    existant = g.colonnes("BDD_Projets").get("avancement", {})
    options = json.loads(existant.get("widgetOptions") or "{}")
    options["choices"] = ORDRE_AVANCEMENT
    options.setdefault("choiceOptions", {})
    options.setdefault("widget", "TextBox")
    return json.dumps(options, ensure_ascii=False)


def _definir_affichage(g: Grist, table: str, a_traiter: list[str]) -> None:
    """Affiche le nom (et non l'identifiant) des références créées."""
    cols = g.colonnes(table)
    actions = []
    for col_id in a_traiter:
        type_ = cols[col_id]["type"]
        cible = type_.split(":", 1)[1]
        visible = AFFICHAGE.get(cible)
        if not visible:
            continue
        visible_ref = g.colonnes(cible)[visible]["colRef"]
        actions.append(["ModifyColumn", table, col_id, {"visibleCol": visible_ref}])
        actions.append(["SetDisplayFormula", table, None, cols[col_id]["colRef"],
                        f"${col_id}.{visible}"])
    if actions:
        g.post("/apply", actions)


def plan_et_execution(g: Grist, appliquer: bool, maj_formules: bool) -> set[int]:
    """Exécute (ou décrit) la migration. Retourne les projets qui n'avaient
    aucun usage avant l'exécution (périmètre du contrôle)."""
    tables = g.tables()
    for requise in ("BDD_Projets", "BDD_CasUsages"):
        if requise not in tables:
            raise SystemExit(f"Table {requise} absente — arrêt.")

    # --- 1. table BDD_UsagesProjets ---------------------------------------
    widget = _widget_avancement(g)
    if TABLE not in tables:
        print(f"[schéma] créer la table {TABLE} ({len(COLONNES_USAGES)} colonnes)")
        if appliquer:
            g.post("/tables", {"tables": [{
                "id": TABLE,
                "columns": [
                    {"id": cid, "fields": _champs_colonne(
                        t, lib, f, widget if cid == "avancement" else None)}
                    for cid, t, lib, f in COLONNES_USAGES
                ],
            }]})
            if TABLE not in g.tables():
                raise SystemExit("La table n'a pas été créée avec l'identifiant attendu.")
            _definir_affichage(g, TABLE, ["projet", "cas_usage", "departements",
                                          "solutions", "connectivites"])
    else:
        existantes = g.colonnes(TABLE)
        manquantes = [c for c in COLONNES_USAGES if c[0] not in existantes]
        print(f"[schéma] table {TABLE} déjà présente — colonnes manquantes : "
              f"{[c[0] for c in manquantes] or 'aucune'}")
        if appliquer and manquantes:
            g.post(f"/tables/{TABLE}/columns", {"columns": [
                {"id": cid, "fields": _champs_colonne(
                    t, lib, f, widget if cid == "avancement" else None)}
                for cid, t, lib, f in manquantes
            ]})
            _definir_affichage(g, TABLE, [c[0] for c in manquantes
                                          if c[1].startswith("Ref")])

    # --- 2. colonnes compilées de BDD_Projets --------------------------------
    existantes = g.colonnes("BDD_Projets")
    manquantes = [c for c in COLONNES_PROJETS if c[0] not in existantes]
    a_mettre_a_jour = []
    for cid, _, _, formule in COLONNES_PROJETS:
        if cid in existantes and existantes[cid].get("formula") != formule:
            a_mettre_a_jour.append((cid, formule))
            suite = ("mise à jour" if maj_formules
                     else "laissée telle quelle (voir --maj-formules)")
            print(f"[schéma] BDD_Projets.{cid} : formule différente de la "
                  f"version attendue — {suite}")
    print(f"[schéma] colonnes compilées à ajouter à BDD_Projets : "
          f"{[c[0] for c in manquantes] or 'aucune'}")
    if appliquer and manquantes:
        g.post("/tables/BDD_Projets/columns", {"columns": [
            {"id": cid, "fields": _champs_colonne(
                t, lib, f, widget if cid == "avancement_compile" else None)}
            for cid, t, lib, f in manquantes
        ]})
        _definir_affichage(g, "BDD_Projets", [c[0] for c in manquantes
                                              if c[1].startswith("Ref")])
    if appliquer and maj_formules and a_mettre_a_jour:
        g.post("/apply", [["ModifyColumn", "BDD_Projets", cid, {"formula": f}]
                          for cid, f in a_mettre_a_jour])
        print(f"[schéma] {len(a_mettre_a_jour)} formule(s) mise(s) à jour")

    # --- 3. lignes d'usage (une par lien projet ↔ cas d'usage) --------------
    projets = {p["id"]: p for p in g.records("BDD_Projets")}
    cas = g.records("BDD_CasUsages")
    existants = g.records(TABLE) if TABLE in g.tables() else []
    sans_usage_avant = set(projets) - {u.get("projet") for u in existants}
    a_creer = usages_a_creer(projets, cas, existants)
    repris = sum(1 for u in a_creer if "avancement" in u)
    print(f"[données] usages existants : {len(existants)} | à créer : {len(a_creer)} "
          f"(dont {repris} avec reprise des valeurs historiques, "
          f"{len(a_creer) - repris} vides à compléter)")
    if appliquer:
        for i in range(0, len(a_creer), 100):
            g.post(f"/tables/{TABLE}/records",
                   {"records": [{"fields": f} for f in a_creer[i:i + 100]]})
        print(f"[données] {len(a_creer)} usage(s) créé(s)")
    return sans_usage_avant


def controle(g: Grist, perimetre: set[int] | None) -> int:
    """Compilé == historique (projets du périmètre, ou tous si None).
    Retourne le nombre de projets en écart."""
    if TABLE not in g.tables() or "avancement_compile" not in g.colonnes("BDD_Projets"):
        print("[contrôle] colonnes compilées absentes — contrôle impossible")
        return 0
    ecarts = 0
    projets = [p for p in g.records("BDD_Projets")
               if perimetre is None or p["id"] in perimetre]
    for p in projets:
        diffs = []
        for compile_, historique in (("connectivites_compilees", "connectivites"),
                                     ("solutions_compilees", "solutions"),
                                     ("departements_compiles", "departements")):
            if set(_ids(p.get(compile_))) != set(_ids(p.get(historique))):
                diffs.append(compile_)
        if (p.get("avancement_compile") or "") != (p.get("avancement") or ""):
            diffs.append("avancement_compile")
        if (p.get("region_compilee") or "") != (p.get("region") or ""):
            diffs.append("region_compilee")
        erreurs = [k for k, v in p.items() if isinstance(v, list) and v[:1] == ["E"]]
        if diffs or erreurs:
            ecarts += 1
            print(f"  écart projet {p['id']} : {diffs + erreurs}")
    print(f"[contrôle] {len(projets)} projet(s) contrôlé(s) "
          f"({'tous' if perimetre is None else 'sans usage avant exécution'}), "
          f"{ecarts} en écart")
    return ecarts


def main(argv: list[str]) -> int:
    appliquer = "--appliquer" in argv
    maj_formules = "--maj-formules" in argv
    complet = "--controle-complet" in argv
    sauvegarde = None
    if "--sauvegarde" in argv:
        i = argv.index("--sauvegarde")
        sauvegarde = argv[i + 1] if i + 1 < len(argv) else None
    g = Grist()
    if appliquer:
        if not sauvegarde:
            print("--appliquer exige --sauvegarde <fichier.grist> (sauvegarde préalable)")
            return 2
        taille = g.sauvegarder(sauvegarde)
        print(f"[sauvegarde] document complet enregistré ({taille} octets) : {sauvegarde}")
    else:
        print("=== À BLANC : aucune écriture (ajouter --appliquer pour exécuter) ===")
    sans_usage_avant = plan_et_execution(g, appliquer, maj_formules)
    if appliquer:
        return 1 if controle(g, None if complet else sans_usage_avant) else 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
