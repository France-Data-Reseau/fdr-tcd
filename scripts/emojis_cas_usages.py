"""Colonne ADDITIVE « emoji » de BDD_CasUsages, pré-remplie depuis la table de
référence de l'application (app/core/emojis.py).

L'application lit cette colonne en priorité : l'équipe peut ensuite changer
l'emoji d'un cas d'usage directement dans Grist, sans déploiement.

Usage (dans le conteneur, avec les variables GRIST_* et PYTHONPATH=/app) :

    python scripts/emojis_cas_usages.py                                  # à blanc
    python scripts/emojis_cas_usages.py --appliquer --sauvegarde /tmp/x.grist

Garanties :
- ajout de colonne seulement ; une valeur déjà saisie n'est JAMAIS écrasée
  (seules les cellules vides reçoivent l'emoji de référence) ;
- toute écriture exige une sauvegarde complète préalable du document (.grist) ;
- relançable sans effet de bord.
"""

import os
import sys

import requests

from app.core.emojis import emoji_reference

TABLE = "BDD_CasUsages"
COLONNE = "emoji"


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

    def envoyer(self, methode: str, chemin: str, corps: dict) -> None:
        self._ok(self.s.request(methode, f"{self.base}{chemin}", json=corps, timeout=120))

    def sauvegarder(self, chemin: str) -> int:
        r = self._ok(self.s.get(f"{self.base}/download", timeout=300))
        with open(chemin, "wb") as f:
            f.write(r.content)
        return len(r.content)


def a_remplir(cas: list[dict]) -> tuple[list[dict], list[str]]:
    """(cellules vides à remplir, noms sans emoji de référence). Fonction pure."""
    mises_a_jour, sans_reference = [], []
    for c in cas:
        if str(c.get(COLONNE) or "").strip():
            continue  # déjà saisi : jamais écrasé
        emoji = emoji_reference(str(c.get("nom") or ""))
        if emoji:
            mises_a_jour.append({"id": c["id"], "fields": {COLONNE: emoji}})
        elif c.get("nom"):
            sans_reference.append(str(c["nom"]))
    return mises_a_jour, sans_reference


def main(argv: list[str]) -> int:
    appliquer = "--appliquer" in argv
    sauvegarde = None
    if "--sauvegarde" in argv:
        i = argv.index("--sauvegarde")
        sauvegarde = argv[i + 1] if i + 1 < len(argv) else None
    g = Grist()
    if appliquer:
        if not sauvegarde:
            print("--appliquer exige --sauvegarde <fichier.grist> (sauvegarde préalable)")
            return 2
        print(f"[sauvegarde] document complet enregistré ({g.sauvegarder(sauvegarde)} "
              f"octets) : {sauvegarde}")
    else:
        print("=== À BLANC : aucune écriture (ajouter --appliquer pour exécuter) ===")

    colonnes = {c["id"] for c in g.get(f"/tables/{TABLE}/columns?hidden=true")["columns"]}
    if COLONNE not in colonnes:
        print(f"[schéma] ajouter la colonne {TABLE}.{COLONNE} (Texte)")
        if appliquer:
            g.envoyer("POST", f"/tables/{TABLE}/columns", {"columns": [
                {"id": COLONNE, "fields": {"type": "Text", "label": "Emoji"}}]})
    else:
        print(f"[schéma] colonne {TABLE}.{COLONNE} déjà présente")

    cas = [{"id": r["id"], **r["fields"]}
           for r in g.get(f"/tables/{TABLE}/records")["records"]]
    mises_a_jour, sans_reference = a_remplir(cas)
    print(f"[données] {len(cas)} cas d'usage | à remplir : {len(mises_a_jour)} | "
          f"sans emoji de référence (repli sur le thème) : {len(sans_reference)}")
    for nom in sans_reference:
        print(f"   - {nom}")
    if appliquer and mises_a_jour:
        g.envoyer("PATCH", f"/tables/{TABLE}/records", {"records": mises_a_jour})
        print(f"[données] {len(mises_a_jour)} emoji(s) écrit(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
