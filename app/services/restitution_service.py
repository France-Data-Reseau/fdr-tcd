"""Agrégation des données de restitution (carte, donuts, pills, tableau).

Structure JSON STRICTEMENT identique à la v1 (le JS de la page en dépend) :
``{collectivites: [{id, nom, …, lat, lng, projets: […]}], stats: {…}, filtres: {…}}``.

- Avancement et connectivités d'un projet : valeurs COMPILÉES depuis ses
  usages (BDD_UsagesProjets) ; chaque cas d'usage porte l'avancement de son
  usage. Repli sur les colonnes historiques si le document n'a pas (encore)
  les colonnes compilées.
- Les 9 tables sont chargées EN PARALLÈLE (asyncio.to_thread + gather) ; le
  cache TTL des repositories absorbe l'essentiel des appels et est invalidé
  par les écritures → le payload est toujours frais sans cache dédié.
- Coordonnées : lues depuis Grist (lat/long stockés, écrits à l'enregistrement
  de la fiche collectivité) en priorité. Sans coordonnées stockées : géocodage
  (client partagé, 5 appels simultanés au plus, délai de 3 s, cache positif
  et négatif de 10 min) pour TOUTES les collectivités — avec ou sans projet :
  l'onglet « Ma Collectivité » et le sélecteur administrateur centrent leur
  mini-carte sur chacune. Repli préfecture / chef-lieu de région si le
  géocodage ne donne rien.
- AUCUNE donnée de contact (emails/téléphones) dans le payload — parité v1
  et exigence anti-exfiltration.
"""

import asyncio
from typing import Any

from app.core.emojis import emoji_cas_usage
from app.repositories.base import extract_values, first_value, ref_ids
from app.repositories.cas_usage_repository import CasUsageRepositoryProtocol
from app.repositories.collectivite_repository import CollectiviteRepositoryProtocol
from app.repositories.document_repository import DocumentRepositoryProtocol
from app.repositories.partenaire_repository import PartenaireRepositoryProtocol
from app.repositories.programme_repository import ProgrammeRepositoryProtocol
from app.repositories.projet_repository import ProjetRepositoryProtocol
from app.repositories.reference_repository import ReferenceRepositoryProtocol
from app.repositories.types import AVANCEMENTS
from app.repositories.usage_projet_repository import UsageProjetRepositoryProtocol
from app.services.geo_service import GeoResolver
from app.services.geocode_client import GeocodeClient, stored_coords


def _compile(projet: Any, compile_: str, historique: str) -> Any:
    """Valeur compilée depuis les usages ; repli sur la colonne historique
    si le document n'a pas (encore) les colonnes compilées."""
    return projet.get(compile_) if compile_ in projet else projet.get(historique)


class RestitutionService:
    def __init__(
        self,
        collectivites: CollectiviteRepositoryProtocol,
        projets: ProjetRepositoryProtocol,
        cas_usages: CasUsageRepositoryProtocol,
        partenaires: PartenaireRepositoryProtocol,
        programmes: ProgrammeRepositoryProtocol,
        documents: DocumentRepositoryProtocol,
        references: ReferenceRepositoryProtocol,
        geocode: GeocodeClient,
        usages: UsageProjetRepositoryProtocol,
    ):
        self._collectivites = collectivites
        self._projets = projets
        self._cas_usages = cas_usages
        self._partenaires = partenaires
        self._programmes = programmes
        self._documents = documents
        self._references = references
        self._geocode = geocode
        self._usages = usages

    async def build_payload(self) -> dict:
        # Chargement parallèle des tables (sync pygrister → threads)
        (
            collectivites, projets, cas_usages, partenaires,
            programmes, documents, connectivites, departements, usages,
        ) = await asyncio.gather(
            asyncio.to_thread(self._collectivites.list_all),
            asyncio.to_thread(self._projets.list_all),
            asyncio.to_thread(self._cas_usages.list_all),
            asyncio.to_thread(self._partenaires.list_all),
            asyncio.to_thread(self._programmes.list_all),
            asyncio.to_thread(self._documents.list_all),
            asyncio.to_thread(self._references.list_connectivites),
            asyncio.to_thread(self._references.list_departements),
            asyncio.to_thread(self._usages.list_all),
        )
        # Avancement et nom propre de chaque usage, par couple (projet, cas
        # d'usage) — en cas de doublon, la ligne la plus récente fait foi
        # (comme sur la fiche)
        usage_par_couple = {
            (u.get("projet"), u.get("cas_usage")): {
                "avancement": str(u.get("avancement") or ""),
                "nom_usage": str(u.get("nom") or "").strip(),
            }
            for u in sorted(usages, key=lambda r: r["id"])
        }
        usage_vide = {"avancement": "", "nom_usage": ""}

        conn_by_id = {r["id"]: str(r.get("nom") or "") for r in connectivites}
        dep_by_id = {r["id"]: str(r.get("nom") or "") for r in departements}
        projets_by_id = {p["id"]: p for p in projets}

        # Index cas d'usage par projet (un cas peut être lié à PLUSIEURS projets)
        cas_by_projet: dict[int, list[dict]] = {}
        # Tous les thèmes de chaque cas d'usage (filtre en cascade thème → cas)
        themes_par_cas: dict[str, set[str]] = {}
        # Emoji de chaque cas d'usage (liste des filtres de la carte)
        emojis_par_cas: dict[str, str] = {}
        for cu in cas_usages:
            themes = extract_values(cu.get("theme"))
            nom_cas = str(cu.get("nom") or "")
            if nom_cas:
                themes_par_cas.setdefault(nom_cas, set()).update(
                    str(t) for t in themes if t
                )
            cas_item = {
                "nom": nom_cas,
                "theme": themes[0] if themes else "",
                "emoji": emoji_cas_usage(cu),
            }
            if nom_cas:
                emojis_par_cas.setdefault(nom_cas, cas_item["emoji"])
            for pid in ref_ids(cu.get("projets")):
                cas_by_projet.setdefault(pid, []).append(
                    {**cas_item, **usage_par_couple.get((pid, cu["id"]), usage_vide)}
                )

        # Index partenaires par projet
        part_by_projet: dict[int, list[dict]] = {}
        for pa in partenaires:
            for pid in ref_ids(pa.get("projets")):
                part_by_projet.setdefault(pid, []).append(
                    {"nom": str(pa.get("nom") or ""),
                     "role": ", ".join(extract_values(pa.get("roles")))}
                )

        # Index programmes par projet
        prog_by_projet: dict[int, list[dict]] = {}
        for pr in programmes:
            for pid in ref_ids(pr.get("projets")):
                prog_by_projet.setdefault(pid, []).append(
                    {"nom": str(pr.get("nom") or "")}
                )

        # Index documents par projet (Ref simple)
        doc_by_projet: dict[int, list[dict]] = {}
        for d in documents:
            pid = d.get("projet")
            if isinstance(pid, int) and pid:
                doc_by_projet.setdefault(pid, []).append(
                    {"titre": str(d.get("titre") or ""),
                     "type": ", ".join(extract_values(d.get("type")))}
                )

        # Collectivité → IDs projets (RefList directe + recherche inverse)
        coll_projet_ids: dict[int, set[int]] = {}
        for c in collectivites:
            coll_projet_ids[c["id"]] = set(ref_ids(c.get("projets")))
        for p in projets:
            for cid in ref_ids(p.get("collectivites_porteuses")):
                coll_projet_ids.setdefault(cid, set()).add(p["id"])

        # Résolution géographique (coordonnées stockées prioritaires)
        geo_results = await self._resolve_coords(collectivites, departements, dep_by_id)

        result_collectivites: list[dict] = []
        for c in collectivites:
            pid_set = coll_projet_ids.get(c["id"], set())
            c_projets: list[dict] = []
            for pid in pid_set:
                projet = projets_by_id.get(pid)
                if projet is None:
                    continue
                c_projets.append(
                    {
                        "id": pid,
                        "nom": str(projet.get("nom") or ""),
                        "domaine": extract_values(projet.get("themes")),
                        "avancement": _compile(
                            projet, "avancement_compile", "avancement"
                        ) or "",
                        "connectivite": [
                            conn_by_id[i]
                            for i in ref_ids(_compile(
                                projet, "connectivites_compilees", "connectivites"
                            ))
                            if conn_by_id.get(i)
                        ],
                        "echelle": projet.get("echelle", "") or "",
                        "description": projet.get("description", "") or "",
                        "cas_usages": cas_by_projet.get(pid, []),
                        "partenaires": part_by_projet.get(pid, []),
                        "programmes": prog_by_projet.get(pid, []),
                        "documents": doc_by_projet.get(pid, []),
                    }
                )

            coords = stored_coords(dict(c)) or geo_results.get(c["id"])
            result_collectivites.append(
                {
                    "id": c["id"],
                    "nom": str(c.get("nom") or ""),
                    "siren": c.get("siren", ""),
                    "statut": first_value(dict(c), "statut"),
                    "couverture": first_value(dict(c), "couverture"),
                    "dep": dep_by_id.get(c.get("departement") or 0, ""),
                    "num_dep": c.get("num_dep", "") or "",
                    "reg": c.get("region", "") or "",
                    "site_web": c.get("site_web", "") or "",
                    "adresse": c.get("adresse", "") or "",
                    "url_logo": c.get("url_logo", "") or "",
                    "lat": coords[0] if coords else None,
                    "lng": coords[1] if coords else None,
                    "nb_projets": len(c_projets),
                    "projets": c_projets,
                }
            )

        # Stats globales (projets dédupliqués)
        seen_ids: set[int] = set()
        unique_projets: list[dict] = []
        for c in result_collectivites:
            for p in c["projets"]:
                if p["id"] not in seen_ids:
                    seen_ids.add(p["id"])
                    unique_projets.append(p)

        par_connectivite: dict[str, int] = {}
        par_avancement: dict[str, int] = {}
        par_domaine: dict[str, int] = {}
        all_cas_usages: set[str] = set()
        for p in unique_projets:
            for conn in p["connectivite"]:
                par_connectivite[conn] = par_connectivite.get(conn, 0) + 1
            if p["avancement"]:
                par_avancement[p["avancement"]] = (
                    par_avancement.get(p["avancement"], 0) + 1
                )
            for dom in p["domaine"]:
                par_domaine[dom] = par_domaine.get(dom, 0) + 1
            for cu in p["cas_usages"]:
                if cu.get("nom"):
                    all_cas_usages.add(cu["nom"])

        filtres = {
            "couvertures": sorted(
                {c["couverture"] for c in result_collectivites if c["couverture"]}
            ),
            "statuts": sorted(
                {c["statut"] for c in result_collectivites if c["statut"]}
            ),
            "domaines": sorted(par_domaine.keys()),
            "connectivites": sorted(par_connectivite.keys()),
            # Ordre de MATURITÉ (curseur de la carte), valeurs inconnues ensuite
            "avancements": sorted(
                par_avancement,
                key=lambda a: (AVANCEMENTS.index(a) if a in AVANCEMENTS
                               else len(AVANCEMENTS), a),
            ),
            # Échelle complète (rang d'un avancement : jauges de la carte)
            "echelle_avancement": list(AVANCEMENTS),
            "cas_usages": sorted(all_cas_usages),
            # Thèmes de chaque cas d'usage listé : quand un thème est choisi,
            # la cartographie ne propose que les cas d'usage de ce thème
            "cas_usages_themes": {
                nom: sorted(themes_par_cas.get(nom, set()))
                for nom in sorted(all_cas_usages)
            },
            "cas_usages_emojis": {
                nom: emojis_par_cas.get(nom, "📋") for nom in sorted(all_cas_usages)
            },
        }

        return {
            "collectivites": result_collectivites,
            "stats": {
                "nb_collectivites": len(result_collectivites),
                "nb_projets": len(unique_projets),
                "par_connectivite": par_connectivite,
                "par_avancement": par_avancement,
                "par_domaine": par_domaine,
                "nb_cas_usages": len(all_cas_usages),
            },
            "filtres": filtres,
        }

    async def _resolve_coords(
        self,
        collectivites: list[Any],
        departements: list[Any],
        dep_by_id: dict[int, str],
    ) -> dict[int, tuple[float, float] | None]:
        """Résout UNIQUEMENT les collectivités sans coordonnées stockées (le
        parallélisme est borné par le sémaphore partagé du GeocodeClient, les
        échecs sont mis en cache 10 min)."""
        a_resoudre = [c for c in collectivites if stored_coords(dict(c)) is None]
        if not a_resoudre:
            return {}
        # Données de référence géo injectées depuis Grist (lectures cachées) :
        # départements (+ coord. préfecture de repli) et chefs-lieux de région.
        regions = await asyncio.to_thread(self._references.list_regions)
        resolver = GeoResolver(departements, regions=regions)
        results: dict[int, tuple[float, float] | None] = {}

        async def _geo(record: Any) -> None:
            fields = {
                "nom": record.get("nom"),
                "adresse": record.get("adresse"),
                "num_dep": record.get("num_dep"),
                # departement est une référence : on passe le NOM du département
                "dep": dep_by_id.get(record.get("departement") or 0, ""),
                "reg": record.get("region"),
            }
            results[record["id"]] = await resolver.resolve(fields, self._geocode.geocode)

        await asyncio.gather(*[_geo(c) for c in a_resoudre])
        return results
