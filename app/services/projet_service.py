"""Fiche projet et sous-objets : choix, agrégation, création/édition, liaisons.

Règles :
- les champs FORMULE (themes, region, partenaires, cas_usages) ne sont
  JAMAIS écrits (piège Grist n°5) ;
- pas de transactions Grist : à la création d'un projet, l'objet est créé
  PUIS lié à la collectivité — un échec de liaison est journalisé et n'annule
  pas la création (état atteint tracé, voir AGENTS.md) ;
- les RefList s'écrivent ['L', id…] via les helpers de la couche repository ;
- usages (BDD_UsagesProjets) : un par couple projet ↔ cas d'usage, créé dès la
  liaison (cas d'usage lié PUIS usage créé — un échec laisse le cas lié sans
  usage, signalé « à compléter » et créé à l'enregistrement de son formulaire) ;
  au retrait d'un cas, ses valeurs sont reportées sur un usage lié vide si
  plus aucun usage lié n'en porte (report PUIS déliaison, échec journalisé) ;
- références : seuls les ids présents dans leur table de référence sont écrits
  (contrats, départements, solutions, connectivités) — les autres sont ignorés
  et journalisés (REFERENCES_INEXISTANTES_IGNOREES).
"""

import logging
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from app.core.emojis import emoji_cas_usage
from app.repositories.base import GristError, extract_values, ref_ids, to_reflist
from app.repositories.cas_usage_repository import CasUsageRepositoryProtocol
from app.repositories.collectivite_repository import CollectiviteRepositoryProtocol
from app.repositories.document_repository import DocumentRepositoryProtocol
from app.repositories.partenaire_repository import PartenaireRepositoryProtocol
from app.repositories.programme_repository import ProgrammeRepositoryProtocol
from app.repositories.projet_repository import ProjetRepositoryProtocol
from app.repositories.reference_repository import ReferenceRepositoryProtocol
from app.repositories.solution_repository import SolutionRepositoryProtocol
from app.repositories.types import AVANCEMENTS, TABLE_PROJETS, TABLE_SOLUTIONS, ProjetRecord
from app.repositories.usage_projet_repository import UsageProjetRepositoryProtocol
from app.services.types import (
    CasUsageCreationForm,
    DocumentForm,
    PartenaireForm,
    ProgrammeForm,
    ProjetForm,
    SolutionCreationForm,
    UsageProjetForm,
    niveau_avancement,
)

logger = logging.getLogger(__name__)

# Ids ignorés cités dans le journal : borné (formulaire forgé à rallonge)
_IDS_JOURNALISES_MAX = 20


def _cle_nom(nom: object) -> str:
    """Clé de comparaison d'un nom : casse, accents et espaces ignorés."""
    decompose = unicodedata.normalize("NFKD", str(nom or ""))
    sans_accents = "".join(c for c in decompose if not unicodedata.combining(c))
    return " ".join(sans_accents.split()).casefold()


def _ids_existants(
    ids: Iterable[int], references: Iterable[Mapping[str, Any]], champ: str, contexte: str
) -> list[int]:
    """Ids présents dans la table de référence (ordre conservé) ; les autres
    sont écartés avec un WARNING — jamais écrits dans Grist."""
    connus = {r.get("id") for r in references}
    gardes: list[int] = []
    ignores: list[int] = []
    for i in ids:
        (gardes if i in connus else ignores).append(i)
    if ignores:
        logger.warning(
            "REFERENCES_INEXISTANTES_IGNOREES %s champ=%s ids=%s%s",
            contexte, champ, ignores[:_IDS_JOURNALISES_MAX],
            f" (+{len(ignores) - _IDS_JOURNALISES_MAX})"
            if len(ignores) > _IDS_JOURNALISES_MAX else "",
        )
    return gardes


class ProjetService:
    def __init__(
        self,
        projets: ProjetRepositoryProtocol,
        collectivites: CollectiviteRepositoryProtocol,
        references: ReferenceRepositoryProtocol,
        cas_usages: CasUsageRepositoryProtocol,
        partenaires: PartenaireRepositoryProtocol,
        programmes: ProgrammeRepositoryProtocol,
        documents: DocumentRepositoryProtocol,
        usages: UsageProjetRepositoryProtocol,
        solutions: SolutionRepositoryProtocol,
    ):
        self._projets = projets
        self._collectivites = collectivites
        self._references = references
        self._cas_usages = cas_usages
        self._partenaires = partenaires
        self._programmes = programmes
        self._documents = documents
        self._usages = usages
        self._solutions = solutions

    # --- Choix des formulaires ---

    def form_choices(self) -> dict:
        """Choix configurés (widgetOptions) + valeurs utilisées, et tables de
        référence pour les multi-sélections (comportement v1). L'avancement
        suit l'ordre de maturité (saisi par usage)."""
        configures = self._references.get_configured_choices(TABLE_PROJETS)
        records = self._projets.list_all()
        choix: dict[str, list[str]] = {"avancement": list(AVANCEMENTS)}
        for champ in ("echelle", "mutualisation", "soutien"):
            utilises: set[str] = set()
            for record in records:
                utilises.update(extract_values(record.get(champ)))
            base = configures.get(champ, [])
            choix[champ] = list(base) + sorted(utilises - set(base))
        return {
            **choix,
            "connectivites": self._references.list_connectivites(),
            "solutions": self._references.list_solutions(),
            "contrats": self._references.list_contrats(),
            "departements": self._references.list_departements(),
        }

    # --- Sous-formulaires (compteurs + listes de la fiche) ---

    def sous_formulaires(self, projet: ProjetRecord) -> dict:
        projet_id = projet["id"]
        return {
            "cas_usages": self._cas_usages.for_projet(projet_id),
            "usages": self.usages_du_projet(projet_id),
            "partenaires": self._partenaires.for_projet(projet_id),
            "programmes": self._programmes.for_projet(projet_id),
            "documents": self._documents.for_projet(projet_id),
        }

    def _noms_references(self) -> dict[str, dict[int, str]]:
        return {
            "connectivites": {
                r["id"]: str(r.get("nom") or "")
                for r in self._references.list_connectivites()
            },
            "solutions": {
                r["id"]: str(r.get("nom") or "")
                for r in self._references.list_solutions()
            },
            "departements": {
                r["id"]: f"{r.get('num_dep', '')} - {r.get('nom', '')}"
                for r in self._references.list_departements()
            },
        }

    def usages_du_projet(self, projet_id: int) -> list[dict]:
        """Un élément par cas d'usage lié au projet, avec les caractéristiques
        de son usage (noms résolus). ``nom`` : nom propre au projet, sinon
        celui du cas d'usage (``nom_cas``). ``niveau`` : 0 (non renseigné) à 5.
        ``a_completer`` : usage absent ou vide."""
        # Doublon éventuel : la ligne la plus récente fait foi (comme find())
        par_cas = {
            u.get("cas_usage"): u
            for u in sorted(self._usages.for_projet(projet_id), key=lambda r: r["id"])
        }
        noms = self._noms_references()
        resultat: list[dict] = []
        for cas in self._cas_usages.for_projet(projet_id):
            usage = par_cas.get(cas["id"])
            avancement = str(usage.get("avancement") or "") if usage else ""
            listes = {
                champ: [
                    noms[champ][i]
                    for i in (ref_ids(usage.get(champ)) if usage else [])
                    if i in noms[champ]
                ]
                for champ in ("connectivites", "solutions", "departements")
            }
            nom_cas = str(cas.get("nom") or "")
            nom_propre = str(usage.get("nom") or "").strip() if usage else ""
            resultat.append(
                {
                    "cas_id": cas["id"],
                    "nom": nom_propre or nom_cas,
                    "nom_cas": nom_cas,
                    "emoji": emoji_cas_usage(cas),
                    "theme": ", ".join(extract_values(cas.get("theme"))),
                    "avancement": avancement,
                    "niveau": niveau_avancement(avancement),
                    **listes,
                    "a_completer": not (
                        avancement or listes["connectivites"] or listes["solutions"]
                    ),
                }
            )
        return resultat

    # --- Création / édition du projet ---

    def create(self, formulaire: ProjetForm, collectivite_id: int) -> int:
        fields = self._fields(formulaire, "projet=nouveau")
        if collectivite_id:
            fields["collectivites_porteuses"] = to_reflist([collectivite_id])
        new_id = self._projets.create(fields)
        # Liaison inverse collectivité → projet (pas de transaction : un échec
        # ici laisse le projet créé, la recherche inverse le retrouvera)
        if collectivite_id:
            try:
                self._collectivites.add_to_reflist(
                    collectivite_id, "projets", new_id
                )
            except Exception as exc:
                # Tag stable pour la supervision : record créé sans sa liaison
                # inverse (pas de transaction Grist) — intervention admin possible,
                # la recherche inverse reste fonctionnelle entre-temps.
                logger.critical(
                    "RECORD_ORPHELIN projet=%s collectivite=%s liaison projets "
                    "échouée (%s)",
                    new_id, collectivite_id, type(exc).__name__,
                )
        return new_id

    def update(self, record_id: int, formulaire: ProjetForm) -> None:
        self._projets.update(record_id, self._fields(formulaire, f"projet={record_id}"))

    def _fields(self, formulaire: ProjetForm, contexte: str) -> dict:
        # Formules exclues (themes, region, partenaires, cas_usages, *_compile*).
        # Avancement / connectivités / solutions : saisis par usage, plus ici
        # (les colonnes historiques du projet ne sont plus écrites).
        contrats = _ids_existants(
            formulaire.contrats, self._references.list_contrats(), "contrats", contexte
        )
        departements = _ids_existants(
            formulaire.departements, self._references.list_departements(),
            "departements", contexte,
        )
        return {
            "nom": formulaire.nom,
            "description": formulaire.description,
            "echelle": formulaire.echelle,
            "mutualisation": formulaire.mutualisation,
            "soutien": formulaire.soutien,
            "dev_interne": formulaire.dev_interne,
            "contrats": to_reflist(contrats),
            "departements": to_reflist(departements),
        }

    # --- Cas d'usage ---

    def cas_usage_page_data(self, projet_id: int) -> dict:
        """Tous les thèmes (même vides après filtrage) + cas liables
        (non déjà liés à CE projet) — comportement v1."""
        deja_lies = {c["id"] for c in self._cas_usages.for_projet(projet_id)}
        par_theme = self._cas_usages.by_theme()
        themes = self._cas_usages.themes()
        return {
            "themes": themes,
            "cas_usage_by_theme": {
                theme: [
                    c for c in par_theme.get(theme, []) if c["id"] not in deja_lies
                ]
                for theme in themes
            },
        }

    def link_cas_usages(self, projet_id: int, cas_ids: list[int]) -> list[int]:
        """Lie des cas d'usage existants au projet (et crée leur usage).
        Retourne les ids effectivement liés (dans l'ordre demandé)."""
        # Calculé AVANT toute création : si le projet n'avait aucun usage, tous
        # les usages de ce lot reprennent ses valeurs historiques
        initiales = self._valeurs_initiales(projet_id)
        lies: list[int] = []
        for cas_id in dict.fromkeys(cas_ids):
            if self._cas_usages.link_to_projet(cas_id, projet_id):
                lies.append(cas_id)
                self._assurer_usage(projet_id, cas_id, initiales)
        return lies

    def cas_lies(self, projet_id: int) -> set[int]:
        """Ids des cas d'usage liés au projet."""
        return {c["id"] for c in self._cas_usages.for_projet(projet_id)}

    def retirer_cas_usage(self, projet_id: int, cas_id: int) -> str | None:
        """Retire un cas d'usage du projet (ajouté par mégarde). Retourne le
        nom affiché du cas retiré, None s'il n'était pas lié.

        Rien n'est supprimé : le cas d'usage reste dans le référentiel et sa
        ligne d'usage est conservée — ignorée par les colonnes compilées (usage
        « orphelin ») et retrouvée telle quelle si le cas est lié à nouveau.

        Avant de délier, ses valeurs sont reportées sur un usage lié vide si
        aucun usage lié n'en porte (``_reporter_valeurs_avant_retrait``) : rien
        ne disparaît de la fiche ni de la carte, quel que soit l'ordre des
        ajouts et du retrait."""
        cas = self._cas_du_projet(projet_id, cas_id)
        if cas is None:
            return None
        usage = self._usages.find(projet_id, cas_id)
        nom = str((usage or {}).get("nom") or "").strip() or str(cas.get("nom") or "")
        self._reporter_valeurs_avant_retrait(projet_id, cas_id)
        if not self._cas_usages.unlink_from_projet(cas_id, projet_id):
            return None
        logger.info(
            "CAS_USAGE_RETIRE projet=%s cas_usage=%s (ligne d'usage conservée)",
            projet_id, cas_id,
        )
        return nom

    def create_cas_usage(
        self, projet_id: int, formulaire: CasUsageCreationForm
    ) -> int:
        """Crée le cas d'usage et le lie au projet. Un cas de même nom (casse,
        accents et espaces ignorés) existe déjà : il est lié au projet au lieu
        d'être dupliqué. Son thème est conservé ; s'il n'en a AUCUN, il reçoit
        le thème saisi (sinon il resterait introuvable dans la sélection par
        thème et le projet ne recevrait pas ce thème).

        Pas de transaction Grist : thème écrit PUIS liaison ; un échec de la
        liaison est journalisé avec l'état atteint."""
        initiales = self._valeurs_initiales(projet_id)
        existant = self._cas_usage_du_nom(formulaire.nom)
        if existant is not None:
            cas_id = existant["id"]
            theme_saisi = formulaire.theme.strip()
            themes_existants = extract_values(existant.get("theme"))
            theme_complete = False
            if theme_saisi and not themes_existants:
                theme_complete = self._cas_usages.definir_theme_si_vide(cas_id, theme_saisi)
                if theme_complete:
                    logger.info("CAS_USAGE_THEME_COMPLETE projet=%s cas_usage=%s",
                                projet_id, cas_id)
            elif theme_saisi and theme_saisi not in themes_existants:
                logger.info(
                    "CAS_USAGE_THEME_SAISI_IGNORE projet=%s cas_usage=%s "
                    "(le cas existant garde son thème)", projet_id, cas_id,
                )
            try:
                deja_lie = not self._cas_usages.link_to_projet(cas_id, projet_id)
            except GristError:
                if theme_complete:
                    logger.error(
                        "CAS_USAGE_LIAISON_ECHOUEE projet=%s cas_usage=%s (thème "
                        "déjà complété, cas non lié)", projet_id, cas_id,
                    )
                raise
            logger.info(
                "CAS_USAGE_EXISTANT_REUTILISE projet=%s cas_usage=%s%s",
                projet_id, cas_id, " (déjà lié)" if deja_lie else "",
            )
        else:
            cas_id = self._cas_usages.create_for_projet(
                formulaire.nom, formulaire.theme, projet_id
            )
        self._assurer_usage(projet_id, cas_id, initiales)
        return cas_id

    def _cas_usage_du_nom(self, nom: str) -> dict | None:
        """Cas d'usage existant de ce nom (le plus ancien en cas de doublon)."""
        cle = _cle_nom(nom)
        if not cle:
            return None
        homonymes = [
            c for c in self._cas_usages.list_all() if _cle_nom(c.get("nom")) == cle
        ]
        return dict(min(homonymes, key=lambda c: c["id"])) if homonymes else None

    # --- Usages (un cas d'usage dans un projet) ---

    @staticmethod
    def _valeurs_historiques(projet: ProjetRecord | dict) -> dict:
        """Avancement / solutions / connectivités saisis au niveau du projet
        avant les usages (repli affiché tant que le projet n'a aucun usage)."""
        avancement = str(projet.get("avancement") or "")
        return {
            "avancement": avancement if avancement in AVANCEMENTS else "",
            "solutions": ref_ids(projet.get("solutions")),
            "connectivites": ref_ids(projet.get("connectivites")),
        }

    @staticmethod
    def _valeurs_usage(ligne: Mapping[str, Any]) -> dict:
        """Valeurs qu'un usage transmet (reprise à la création, report au
        retrait) : avancement, solutions, connectivités — jamais les
        départements, que la compilation réunit déjà."""
        avancement = str(ligne.get("avancement") or "")
        return {
            "avancement": avancement if avancement in AVANCEMENTS else "",
            "solutions": ref_ids(ligne.get("solutions")),
            "connectivites": ref_ids(ligne.get("connectivites")),
        }

    @staticmethod
    def _porte_une_valeur(valeurs: Mapping[str, Any]) -> bool:
        """Vrai si l'usage porte au moins une valeur compilée par le projet
        (avancement, solution ou connectivité) — sinon il est « à compléter »."""
        return bool(
            valeurs.get("avancement") or valeurs.get("solutions")
            or valeurs.get("connectivites")
        )

    def _valeurs_reprises(
        self, projet: ProjetRecord | dict, lignes: Iterable[Mapping[str, Any]],
        lies: set[int],
    ) -> dict | None:
        """Valeurs qu'un usage SANS saisie propre reprend (``_valeurs_usage`` :
        avancement, solutions, connectivités ; jamais les départements) —
        règle commune à la création d'un usage et au formulaire d'un usage
        absent :

        - une ligne d'usage d'un cas ENCORE lié existe : None (usage vide,
          « à compléter ») ;
        - sinon, des lignes « orphelines » existent (cas retirés du projet,
          lignes conservées) : celles de la plus récente. Elle porte la
          dernière valeur saisie — ou la copie des valeurs v1 si le cas a été
          ajouté puis retiré par mégarde ;
        - sinon (projet qui n'a jamais eu d'usage, affiché en repli sur ses
          valeurs historiques v1) : ces valeurs historiques, comme la
          migration.

        Ordre inverse (bon cas ajouté, vide, AVANT le retrait du mauvais) :
        couvert au retrait par ``_reporter_valeurs_avant_retrait``. Dans les
        deux ordres, rien ne disparaît de la fiche ni de la carte, et des
        valeurs v1 périmées ne ressuscitent pas.
        """
        lignes = list(lignes)
        if any(ligne.get("cas_usage") in lies for ligne in lignes):
            return None
        if lignes:
            recente = max(lignes, key=lambda ligne: int(ligne.get("id") or 0))
            return self._valeurs_usage(recente)
        return self._valeurs_historiques(projet)

    def _reporter_valeurs_avant_retrait(self, projet_id: int, cas_id: int) -> None:
        """Avant de délier ``cas_id`` : si son usage porte des valeurs et
        qu'AUCUN usage des autres cas liés n'en porte, elles sont recopiées
        (avancement, solutions, connectivités ; jamais les départements) dans
        l'usage lié vide le plus récent. Sans cela, les colonnes compilées du
        projet, qui ne lisent que les usages des cas liés, deviendraient vides
        (ex. : mauvais cas ajouté — il reçoit les valeurs v1 —, bon cas ajouté
        vide, puis mauvais cas retiré).

        Fait AVANT la déliaison : si la déliaison échoue ensuite, les valeurs
        compilées (maximum, union) sont inchangées. Pas de transaction Grist :
        un échec du report est journalisé (``USAGE_VALEURS_NON_REPORTEES``) et
        n'empêche pas le retrait — la ligne orpheline garde ses valeurs,
        recopiables à la main."""
        cible_id: int | str = "-"
        try:
            lignes = self._usages.for_projet_frais(projet_id)
            retirees = [ligne for ligne in lignes if ligne.get("cas_usage") == cas_id]
            if not retirees:
                return
            valeurs = self._valeurs_usage(max(retirees, key=lambda ligne: ligne["id"]))
            if not self._porte_une_valeur(valeurs):
                return
            autres_lies = self.cas_lies(projet_id) - {cas_id}
            liees = [ligne for ligne in lignes if ligne.get("cas_usage") in autres_lies]
            if not liees or any(
                self._porte_une_valeur(self._valeurs_usage(ligne)) for ligne in liees
            ):
                return
            cible = max(liees, key=lambda ligne: ligne["id"])
            cible_id = cible["id"]
            contexte = f"projet={projet_id} report depuis cas_usage={cas_id}"
            solutions = _ids_existants(
                valeurs["solutions"], self._references.list_solutions(),
                "solutions", contexte,
            )
            connectivites = _ids_existants(
                valeurs["connectivites"], self._references.list_connectivites(),
                "connectivites", contexte,
            )
            self._usages.update(cible_id, {
                "avancement": valeurs["avancement"],
                "solutions": to_reflist(solutions),
                "connectivites": to_reflist(connectivites),
            })
            logger.info(
                "USAGE_VALEURS_REPORTEES projet=%s depuis_cas=%s vers_cas=%s",
                projet_id, cas_id, cible.get("cas_usage"),
            )
        except GristError as exc:
            logger.error(
                "USAGE_VALEURS_NON_REPORTEES projet=%s cas_usage=%s cible=%s (%s)",
                projet_id, cas_id, cible_id, type(exc).__name__,
            )

    def _valeurs_initiales(self, projet_id: int) -> dict:
        """Valeurs d'un NOUVEL usage (voir ``_valeurs_reprises``), relues sans
        cache ; les références disparues de leur table sont écartées."""
        try:
            lignes = self._usages.for_projet_frais(projet_id)
            lies = self.cas_lies(projet_id) if lignes else set()
            projet = self._projets.get(projet_id)
            if projet is None:
                return {}
            reprises = self._valeurs_reprises(projet, lignes, lies)
            if not reprises:
                return {}
            contexte = f"projet={projet_id} valeurs initiales"
            solutions = _ids_existants(
                reprises["solutions"], self._references.list_solutions(),
                "solutions", contexte,
            )
            connectivites = _ids_existants(
                reprises["connectivites"], self._references.list_connectivites(),
                "connectivites", contexte,
            )
        except GristError as exc:
            # Lecture impossible : l'usage sera créé vide — tracé pour pouvoir
            # recopier les valeurs à la main si besoin
            logger.error(
                "VALEURS_INITIALES_INDISPONIBLES projet=%s usage créé sans valeurs "
                "reprises (%s)", projet_id, type(exc).__name__,
            )
            return {}
        valeurs = {
            "avancement": reprises["avancement"],
            "solutions": to_reflist(solutions) if solutions else None,
            "connectivites": to_reflist(connectivites) if connectivites else None,
        }
        return {champ: v for champ, v in valeurs.items() if v}

    def _assurer_usage(self, projet_id: int, cas_id: int, initiales: dict) -> None:
        """Crée l'usage du couple s'il n'existe pas (lecture sans cache).
        Pas de transaction Grist : un échec est journalisé et n'annule pas la
        liaison (l'usage sera créé à l'enregistrement de son formulaire)."""
        try:
            if self._usages.for_couple_frais(projet_id, cas_id):
                return
            self._usages.create({"projet": projet_id, "cas_usage": cas_id, **initiales})
        except Exception as exc:
            logger.critical(
                "USAGE_MANQUANT projet=%s cas_usage=%s création échouée (%s)",
                projet_id, cas_id, type(exc).__name__,
            )

    def _cas_du_projet(self, projet_id: int, cas_id: int) -> dict | None:
        for cas in self._cas_usages.for_projet(projet_id):
            if cas["id"] == cas_id:
                return dict(cas)
        return None

    def usage_page_data(self, projet: ProjetRecord, cas_id: int) -> dict | None:
        """Formulaire d'usage : None si le cas d'usage n'est pas lié au projet."""
        cas = self._cas_du_projet(projet["id"], cas_id)
        if cas is None:
            return None
        usage = self._usages.find(projet["id"], cas_id)
        textes = {"nom": "", "description": ""}
        selection: dict
        if usage is not None:
            textes = {
                "nom": str(usage.get("nom") or ""),
                "description": str(usage.get("description") or ""),
            }
            selection = {
                "avancement": str(usage.get("avancement") or ""),
                "departements": ref_ids(usage.get("departements")),
                "solutions": ref_ids(usage.get("solutions")),
                "connectivites": ref_ids(usage.get("connectivites")),
            }
        else:
            # Usage absent (création échouée) : même règle que la création
            # automatique d'un usage (_valeurs_reprises)
            reprises = self._valeurs_reprises(
                projet, self._usages.for_projet(projet["id"]),
                self.cas_lies(projet["id"]),
            ) or {"avancement": "", "solutions": [], "connectivites": []}
            selection = {**reprises, "departements": []}
        selection.update(textes, niveau=niveau_avancement(selection["avancement"]))
        return {
            "cas": {
                "id": cas_id,
                "nom": str(cas.get("nom") or ""),
                "theme": ", ".join(extract_values(cas.get("theme"))),
                "emoji": emoji_cas_usage(cas),
            },
            "selection": selection,
            "choices": {
                "avancement": list(AVANCEMENTS),
                "connectivites": self._references.list_connectivites(),
                "solutions": self._references.list_solutions(),
                "departements": self._references.list_departements(),
                "types_solution": self.types_solution(),
                "partenaires": sorted(
                    ({"id": p["id"], "nom": str(p.get("nom") or "")}
                     for p in self._partenaires.list_all()),
                    key=lambda p: p["nom"].casefold(),
                ),
            },
        }

    def references_existantes(
        self, projet_id: int, cas_id: int, formulaire: UsageProjetForm
    ) -> UsageProjetForm:
        """Saisie d'usage dont les départements, solutions et connectivités
        sont restreints aux ids présents dans leurs tables de référence (les
        autres sont journalisés et ignorés) — à appliquer avant ``save_usage``."""
        contexte = f"projet={projet_id} cas_usage={cas_id}"
        return formulaire.model_copy(
            update={
                "departements": _ids_existants(
                    formulaire.departements, self._references.list_departements(),
                    "departements", contexte,
                ),
                "solutions": _ids_existants(
                    formulaire.solutions, self._references.list_solutions(),
                    "solutions", contexte,
                ),
                "connectivites": _ids_existants(
                    formulaire.connectivites, self._references.list_connectivites(),
                    "connectivites", contexte,
                ),
            }
        )

    def save_usage(
        self,
        projet_id: int,
        cas_id: int,
        formulaire: UsageProjetForm,
        nouvelle_solution: SolutionCreationForm | None = None,
    ) -> bool:
        """Enregistre (crée si absent) l'usage du couple. False si le cas
        d'usage n'est pas lié au projet. Doublon éventuel : toutes les lignes
        du couple reçoivent la saisie (les valeurs compilées convergent).

        ``nouvelle_solution`` : créée dans BDD_Solutions (ou retrouvée par son
        nom) PUIS ajoutée aux solutions de l'usage — pas de transaction Grist :
        un échec d'écriture de l'usage laisse la solution créée, journalisé."""
        cas = self._cas_du_projet(projet_id, cas_id)
        if cas is None:
            return False
        solutions = list(formulaire.solutions)
        solution_id = None
        if nouvelle_solution is not None:
            solution_id = self._solution_pour(nouvelle_solution)
            if solution_id not in solutions:
                solutions.append(solution_id)
        nom = formulaire.nom
        if nom == str(cas.get("nom") or "").strip():
            nom = ""  # identique au cas d'usage : on garde le nom par défaut
        fields = {
            "nom": nom,
            "description": formulaire.description,
            "avancement": formulaire.avancement,
            "departements": to_reflist(formulaire.departements),
            "solutions": to_reflist(solutions),
            "connectivites": to_reflist(formulaire.connectivites),
        }
        try:
            lignes = self._usages.for_couple_frais(projet_id, cas_id)
            if not lignes:
                self._usages.create({"projet": projet_id, "cas_usage": cas_id, **fields})
            for ligne in lignes:
                self._usages.update(ligne["id"], fields)
        except Exception as exc:
            if solution_id is not None:
                logger.critical(
                    "SOLUTION_NON_RATTACHEE solution=%s projet=%s cas_usage=%s "
                    "écriture de l'usage échouée (%s)",
                    solution_id, projet_id, cas_id, type(exc).__name__,
                )
            raise
        return True

    # --- Solutions (créées depuis un cas d'usage de projet) ---

    def types_solution(self) -> list[str]:
        """Types configurés (widgetOptions) puis types déjà utilisés."""
        configures = self._references.get_configured_choices(TABLE_SOLUTIONS).get(
            "type", []
        )
        utilises = {
            str(s.get("type") or "").strip() for s in self._solutions.list_all()
        } - {""}
        return list(configures) + sorted(utilises - set(configures))

    def _solution_pour(self, formulaire: SolutionCreationForm) -> int:
        """Id de la solution de ce nom (casse et espaces ignorés) — créée si
        elle n'existe pas encore. Type ou partenaire inconnu : ignoré."""
        cle = formulaire.nom.casefold()
        for solution in self._solutions.list_all():
            if " ".join(str(solution.get("nom") or "").split()).casefold() == cle:
                return solution["id"]
        fields: dict = {"nom": formulaire.nom}
        if formulaire.type and formulaire.type in self.types_solution():
            fields["type"] = formulaire.type
        if formulaire.partenaire and self._partenaires.get(formulaire.partenaire):
            fields["partenaire"] = formulaire.partenaire
        return self._solutions.create(fields)

    # --- Partenaires ---

    def link_partenaire(self, projet_id: int, partenaire_id: int) -> bool:
        return self._partenaires.link_to_projet(partenaire_id, projet_id)

    def create_partenaire(
        self, projet_id: int, formulaire: PartenaireForm
    ) -> int:
        return self._partenaires.create(
            {
                "nom": formulaire.nom,
                "roles": formulaire.roles,
                "url": formulaire.url,
                "projets": to_reflist([projet_id]),
            }
        )

    def partenaire_choices(self) -> dict:
        roles: set[str] = set()
        for record in self._partenaires.list_all():
            roles.update(extract_values(record.get("roles")))
        return {
            "partenaires_existants": self._partenaires.list_all(),
            "roles": sorted(roles),
        }

    # --- Programmes ---

    def link_programme(self, projet_id: int, programme_id: int) -> bool:
        return self._programmes.link_to_projet(programme_id, projet_id)

    def create_programme(self, projet_id: int, formulaire: ProgrammeForm) -> int:
        return self._programmes.create(
            {
                "nom": formulaire.nom,
                "info_web": formulaire.info_web,
                "echelle": formulaire.echelle,
                "projets": to_reflist([projet_id]),
            }
        )

    def programme_choices(self) -> dict:
        echelles: set[str] = set()
        for record in self._programmes.list_all():
            echelles.update(extract_values(record.get("echelle")))
        return {
            "programmes_existants": self._programmes.list_all(),
            "echelle": sorted(echelles),
        }

    # --- Documents ---

    def create_document(self, projet_id: int, formulaire: DocumentForm) -> int:
        return self._documents.create(
            {
                "titre": formulaire.titre,
                "lien": formulaire.lien,
                "type": formulaire.type,
                "projet": projet_id,
            }
        )
