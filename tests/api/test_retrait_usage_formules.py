"""Retrait d'un cas d'usage : les valeurs compilées du projet ne disparaissent
dans aucun ordre d'ajout et de retrait (relecture tour 2).

Le double de Grist ne calcule pas les formules : les colonnes compilées de
BDD_Projets sont ici calculées en EXÉCUTANT le texte même des formules du
script de migration (``COLONNES_PROJETS``), avec un ``lookupRecords`` simulé —
pas une réécriture à la main. Données synthétiques uniquement.
"""

import logging
from types import SimpleNamespace
from typing import Any

from app import dependencies
from app.repositories.base import ref_ids
from app.repositories.types import TABLE_CAS_USAGES, TABLE_PROJETS, TABLE_USAGES_PROJETS
from scripts.migration_usages_projets import COLONNES_PROJETS
from tests.conftest import connecter, extraire_csrf

FORMULES = {colonne: formule for colonne, _type, _libelle, formule in COLONNES_PROJETS}
V1 = {"avancement": "Expérimentation", "connectivites": [71], "solutions": [90]}


def _record(fake, table: str, record_id: int) -> Any:
    return next(r for r in fake.records[table] if r["id"] == record_id)


def _usage(fake, projet_id: int, cas_id: int) -> Any:
    return next(
        (u for u in fake.records[TABLE_USAGES_PROJETS]
         if u["projet"] == projet_id and u["cas_usage"] == cas_id),
        None,
    )


def _refs(valeur: Any) -> list[SimpleNamespace]:
    return [SimpleNamespace(id=i) for i in ref_ids(valeur)]


def _evaluer(fake, projet_id: int, colonne: str) -> Any:
    """Valeur de la colonne formule ``colonne`` du projet, calculée par le
    texte de la formule Grist sur les lignes du double."""
    recs = fake.records

    def cas(cas_id: int) -> SimpleNamespace | None:
        if not cas_id:
            return None
        ligne = next(r for r in recs[TABLE_CAS_USAGES] if r["id"] == cas_id)
        return SimpleNamespace(id=cas_id, projets=_refs(ligne.get("projets")))

    def usage(ligne: dict) -> SimpleNamespace:
        return SimpleNamespace(
            id=ligne["id"], cas_usage=cas(ligne.get("cas_usage") or 0),
            avancement=ligne.get("avancement") or "",
            connectivites=_refs(ligne.get("connectivites")),
            solutions=_refs(ligne.get("solutions")),
            departements=_refs(ligne.get("departements")),
        )

    class Usages:
        @staticmethod
        def lookupRecords(projet: int) -> list[SimpleNamespace]:  # noqa: N802 (API Grist)
            return [usage(u) for u in recs[TABLE_USAGES_PROJETS] if u["projet"] == projet]

    projet = _record(fake, TABLE_PROJETS, projet_id)
    rec = SimpleNamespace(
        id=projet_id, avancement=projet.get("avancement") or "",
        connectivites=_refs(projet.get("connectivites")),
        solutions=_refs(projet.get("solutions")),
        departements=_refs(projet.get("departements")),
    )
    corps = FORMULES[colonne].replace("$", "rec.")
    if "return" not in corps:
        corps = "return " + corps
    source = "def formule(rec, BDD_UsagesProjets):\n" + "\n".join(
        "    " + ligne for ligne in corps.splitlines()
    )
    espace: dict[str, Any] = {}
    exec(source, espace)
    return espace["formule"](rec, Usages)


def _compiles(fake, projet_id: int = 10) -> dict:
    return {
        "avancement": _evaluer(fake, projet_id, "avancement_compile"),
        "connectivites": _evaluer(fake, projet_id, "connectivites_compilees"),
        "solutions": _evaluer(fake, projet_id, "solutions_compilees"),
    }


def _recompiler(fake, projet_id: int = 10) -> None:
    """Pose dans le double les valeurs que Grist calculerait (fiche, carte),
    comme après un recalcul : le cache de BDD_Projets est donc invalidé."""
    compiles = _compiles(fake, projet_id)
    _record(fake, TABLE_PROJETS, projet_id).update({
        "avancement_compile": compiles["avancement"],
        "connectivites_compilees": ["L", *compiles["connectivites"]],
        "solutions_compilees": ["L", *compiles["solutions"]],
    })
    dependencies.get_table_cache().invalidate(TABLE_PROJETS)


def _projet_v1(fake) -> None:
    """Projet 10 jamais passé aux usages : repli sur ses valeurs v1."""
    fake.records[TABLE_USAGES_PROJETS] = [
        u for u in fake.records[TABLE_USAGES_PROJETS] if u["projet"] != 10
    ]
    _record(fake, TABLE_CAS_USAGES, 20)["projets"] = []
    _record(fake, TABLE_PROJETS, 10).update(
        {"avancement": "Expérimentation", "connectivites": ["L", 71],
         "solutions": ["L", 90], "usages": []}
    )


def _lier(client, *cas_ids: str):
    page = client.get("/projet/10/cas-usage/nouveau?collectivite_id=5")
    return client.post(
        "/projet/10/cas-usage/nouveau",
        data={"mode": "select", "cas_usage_ids": list(cas_ids), "collectivite_id": "5",
              "action": "retour", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )


def _retirer(client, cas_id: int):
    page = client.get("/projet/10?collectivite_id=5")
    return client.post(
        f"/projet/10/usage/{cas_id}/retirer",
        data={"collectivite_id": "5", "csrf_token": extraire_csrf(page.text)},
        follow_redirects=False,
    )


def _avancement_affiche(client, cas_id: int) -> bool:
    page = client.get(f"/projet/10/usage/{cas_id}?collectivite_id=5")
    return 'id="avancement-valeur">Expérimentation<' in page.text


def test_formules_reelles_repli_v1_avant_tout_usage(client):
    _projet_v1(client.fake_grist)
    assert _compiles(client.fake_grist) == V1


def test_ajout_ajout_retrait_garde_les_valeurs_v1(client, caplog):
    """Régression corrigée : mauvais cas 21 ajouté (il reçoit les valeurs v1),
    bon cas 22 ajouté (usage vide, « à compléter »), puis 21 retiré. Avant :
    compilé {'', [], []} — valeurs v1 disparues de la carte, de la fiche et du
    formulaire. Ses valeurs sont désormais reportées sur l'usage de 22."""
    fake = client.fake_grist
    _projet_v1(fake)
    connecter(client, "editeur@exemple.fr")
    assert _lier(client, "21").status_code == 303
    assert _lier(client, "22").status_code == 303
    assert not _avancement_affiche(client, 22)  # créé vide
    with caplog.at_level(logging.INFO):
        assert _retirer(client, 21).status_code == 303
    assert "USAGE_VALEURS_REPORTEES projet=10 depuis_cas=21 vers_cas=22" in caplog.text
    assert 10 not in ref_ids(_record(fake, TABLE_CAS_USAGES, 21)["projets"])
    assert _compiles(fake) == V1
    usage = _usage(fake, 10, 22)
    assert usage["avancement"] == "Expérimentation"
    assert usage["connectivites"] == ["L", 71]
    assert usage["solutions"] == ["L", 90]
    assert "departements" not in usage or not ref_ids(usage["departements"])
    assert _usage(fake, 10, 21)["avancement"] == "Expérimentation"  # ligne conservée
    assert _avancement_affiche(client, 22)
    # Carte : valeurs que Grist calculerait
    _recompiler(fake)
    donnees = client.get("/api/cartographie/donnees").json()
    projets = [p for c in donnees["collectivites"] for p in c.get("projets", [])
               if p.get("id") == 10]
    assert projets and all(p["avancement"] == "Expérimentation" for p in projets)


def test_ajout_retrait_ajout_meme_resultat(client):
    """L'autre ordre (couvert par la reprise à la création) aboutit au même
    état : mêmes valeurs compilées, même usage du bon cas."""
    fake = client.fake_grist
    _projet_v1(fake)
    connecter(client, "editeur@exemple.fr")
    assert _lier(client, "21").status_code == 303
    assert _retirer(client, 21).status_code == 303
    assert _lier(client, "22").status_code == 303
    assert _compiles(fake) == V1
    assert _usage(fake, 10, 22)["avancement"] == "Expérimentation"
    assert _avancement_affiche(client, 22)


def test_lot_de_deux_puis_retrait_inchange(client):
    fake = client.fake_grist
    _projet_v1(fake)
    connecter(client, "editeur@exemple.fr")
    assert _lier(client, "21", "22").status_code == 303
    assert _retirer(client, 21).status_code == 303
    assert _compiles(fake) == V1


def test_usage_lie_deja_rempli_aucun_report(client, caplog):
    """Un autre usage lié porte déjà une valeur : rien n'est recopié (sa
    saisie fait foi), le compilé suit les usages liés."""
    fake = client.fake_grist
    _projet_v1(fake)
    connecter(client, "editeur@exemple.fr")
    assert _lier(client, "21").status_code == 303
    assert _lier(client, "22").status_code == 303
    _usage(fake, 10, 22).update({"avancement": "Emergence", "connectivites": ["L", 70]})
    appels_avant = len(fake.calls)
    with caplog.at_level(logging.INFO):
        assert _retirer(client, 21).status_code == 303
    assert "USAGE_VALEURS_REPORTEES" not in caplog.text
    assert not [c for c in fake.calls[appels_avant:]
                if c[0] == "update_records" and c[1] == TABLE_USAGES_PROJETS]
    assert _usage(fake, 10, 22)["avancement"] == "Emergence"
    assert _compiles(fake) == {"avancement": "Emergence", "connectivites": [70],
                               "solutions": []}


def test_usage_retire_vide_aucun_report(client):
    """L'usage retiré ne porte aucune valeur : rien à reporter."""
    fake = client.fake_grist
    connecter(client, "editeur@exemple.fr")
    # Projet 10 : cas 20 lié (usage 100 rempli) ; cas 21 lié avec un usage vide
    assert _lier(client, "21").status_code == 303
    appels_avant = len(fake.calls)
    assert _retirer(client, 21).status_code == 303
    assert not [c for c in fake.calls[appels_avant:]
                if c[0] == "update_records" and c[1] == TABLE_USAGES_PROJETS]
    assert _usage(fake, 10, 20)["avancement"] == "Emergence"


def test_panne_au_report_journalisee_et_cas_quand_meme_retire(client, caplog):
    """Pas de transaction Grist : un report en échec est journalisé avec
    l'état atteint et n'empêche pas le retrait (la ligne orpheline garde les
    valeurs, recopiables à la main)."""
    fake = client.fake_grist
    _projet_v1(fake)
    connecter(client, "editeur@exemple.fr")
    assert _lier(client, "21").status_code == 303
    assert _lier(client, "22").status_code == 303
    cible = _usage(fake, 10, 22)["id"]
    ecrire = fake.update_records

    def ecriture_des_usages_en_panne(table_id, records, **kwargs):
        if table_id == TABLE_USAGES_PROJETS:
            fake.calls.append(("update_records", table_id, records))
            return 503, {"error": "indisponible"}
        return ecrire(table_id, records, **kwargs)

    fake.update_records = ecriture_des_usages_en_panne
    with caplog.at_level(logging.INFO):
        assert _retirer(client, 21).status_code == 303
    assert (f"USAGE_VALEURS_NON_REPORTEES projet=10 cas_usage=21 cible={cible} "
            "(GristError)") in caplog.text
    assert "USAGE_VALEURS_REPORTEES" not in caplog.text
    assert 10 not in ref_ids(_record(fake, TABLE_CAS_USAGES, 21)["projets"])
    assert _usage(fake, 10, 21)["avancement"] == "Expérimentation"
