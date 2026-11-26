"""Sous-formulaires de projet : cas d'usage (et son usage), partenaire,
programme, document.

Toutes les routes (GET comme POST) vérifient que le PROJET appartient au
périmètre de l'utilisateur (anti-IDOR B2, 404 uniforme). Chaque POST gère
le bouton « …et continuer » (action=autre) — parité v1.
"""

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError

from app.core.flash import flash
from app.core.security import verify_csrf
from app.core.templating import render
from app.dependencies import (
    get_projet_repository,
    get_projet_service,
    require_editor,
    require_projet_ownership,
)
from app.repositories.types import ProjetRecord, UtilisateurRecord
from app.services.types import (
    CasUsageCreationForm,
    CasUsageSelectionForm,
    DocumentForm,
    PartenaireForm,
    ProgrammeForm,
    SolutionCreationForm,
    UsageProjetForm,
    avancement_depuis_niveau,
)

router = APIRouter()


def _projet_du_perimetre(
    utilisateur: UtilisateurRecord, projet_id: int
) -> ProjetRecord:
    record = get_projet_repository().get(projet_id)
    require_projet_ownership(utilisateur, record)
    assert record is not None  # garanti par require_projet_ownership
    return record


def _retour_projet(projet_id: int, collectivite_id: int) -> RedirectResponse:
    return RedirectResponse(
        url=f"/projet/{projet_id}?collectivite_id={collectivite_id}", status_code=303
    )


def _continuer(
    route: str, projet_id: int, collectivite_id: int, extra: str = ""
) -> RedirectResponse:
    url = f"/projet/{projet_id}/{route}/nouveau?collectivite_id={collectivite_id}{extra}"
    return RedirectResponse(url=url, status_code=303)


# Enchaînement des formulaires après un ajout de cas d'usage : la liste des
# cas restant à compléter circule dans l'URL (« 12,15,20 »). Elle est toujours
# filtrée sur les cas réellement liés au projet — jamais de confiance aveugle.
_SUITE_MAX = 50


def _lire_suite(texte: str, lies: set[int]) -> list[int]:
    """Ids (chiffres ASCII, 9 au plus) liés au projet, sans doublon ; tout le
    reste est ignoré silencieusement (jamais d'erreur 500 sur une URL forgée)."""
    ids: list[int] = []
    for morceau in texte.split(",", _SUITE_MAX)[:_SUITE_MAX]:
        morceau = morceau.strip()
        if not (morceau.isascii() and morceau.isdecimal() and len(morceau) <= 9):
            continue
        valeur = int(morceau)
        if valeur in lies and valeur not in ids:
            ids.append(valeur)
    return ids


def _url_suivant_ou_projet(
    projet_id: int, collectivite_id: int, a_completer: list[int]
) -> str:
    """Formulaire du premier cas à compléter (les autres suivent), sinon la fiche."""
    if not a_completer:
        return f"/projet/{projet_id}?collectivite_id={collectivite_id}"
    params: dict[str, object] = {"collectivite_id": collectivite_id, "ajout": 1}
    if a_completer[1:]:
        params["suite"] = ",".join(str(i) for i in a_completer[1:])
    return f"/projet/{projet_id}/usage/{a_completer[0]}?{urlencode(params)}"


def _suivant_ou_projet(
    projet_id: int, collectivite_id: int, a_completer: list[int]
) -> RedirectResponse:
    return RedirectResponse(
        url=_url_suivant_ou_projet(projet_id, collectivite_id, a_completer),
        status_code=303,
    )


# ============================================================
# Cas d'usage — sélection par thème ou création
# ============================================================


@router.get("/projet/{projet_id}/cas-usage/nouveau")
def cas_usage_nouveau(
    request: Request,
    projet_id: int,
    collectivite_id: int = 0,
    theme: str = "",
    a_completer: str = "",
    utilisateur: UtilisateurRecord = Depends(require_editor),
):
    _projet_du_perimetre(utilisateur, projet_id)
    service = get_projet_service()
    donnees = service.cas_usage_page_data(projet_id)
    return render(
        request,
        "cas_usage.html",
        {
            "projet_id": projet_id,
            "collectivite_id": collectivite_id,
            "selected_theme": theme,
            # Cas ajoutés via « … et continuer », à compléter au retour
            "a_completer": ",".join(
                str(i) for i in _lire_suite(a_completer, service.cas_lies(projet_id))
            ),
            **donnees,
        },
        user=utilisateur,
    )


@router.post("/projet/{projet_id}/cas-usage/nouveau")
def cas_usage_creer(
    request: Request,
    projet_id: int,
    utilisateur: UtilisateurRecord = Depends(require_editor),
    csrf_token: str = Form(""),
    collectivite_id: int = Form(0),
    action: str = Form("retour"),
    mode: str = Form(""),
    nouveau_nom: str | None = Form(None),
    nouveau_theme: str = Form(""),
    cas_usage_ids: list[int] = Form([]),
    a_completer: str = Form(""),
):
    _projet_du_perimetre(utilisateur, projet_id)
    verify_csrf(request, csrf_token)
    service = get_projet_service()

    def rester_sur_l_ajout(ids: list[int]) -> RedirectResponse:
        extra = {"theme": nouveau_theme}
        if ids:
            extra["a_completer"] = ",".join(str(i) for i in ids)
        return _continuer("cas-usage", projet_id, collectivite_id, "&" + urlencode(extra))

    # Cas déjà ajoutés pendant cette saisie (« … et continuer »)
    precedents = _lire_suite(a_completer, service.cas_lies(projet_id))

    # Compat v1 : si le mode n'est pas transmis, déduit des champs présents
    if not mode:
        mode = "create" if nouveau_nom is not None else "select"

    if mode == "create":
        try:
            formulaire = CasUsageCreationForm(
                nom=nouveau_nom or "", theme=nouveau_theme
            )
        except ValidationError:
            flash(request, "Le nom du cas d'usage est obligatoire.", "error")
            return rester_sur_l_ajout(precedents)
        nouveaux = [service.create_cas_usage(projet_id, formulaire)]
        flash(request, "Cas d'usage créé et lié au projet !")
    else:
        try:
            selection = CasUsageSelectionForm(cas_usage_ids=cas_usage_ids)
        except ValidationError:
            if precedents and action != "autre":
                # Rien de plus coché après « … et continuer » : on termine en
                # ouvrant les formulaires des cas déjà ajoutés
                return _suivant_ou_projet(projet_id, collectivite_id, precedents)
            flash(
                request,
                "Sélectionnez au moins un cas d'usage à lier (ou créez-en un "
                "ci-dessous).",
                "error",
            )
            return rester_sur_l_ajout(precedents)
        nouveaux = service.link_cas_usages(projet_id, selection.cas_usage_ids)
        flash(request, f"{len(nouveaux)} cas d'usage lié(s) au projet !")

    a_completer_ids = list(dict.fromkeys(precedents + nouveaux))
    if action == "autre":
        return rester_sur_l_ajout(a_completer_ids)
    # Ouvre aussitôt le formulaire du (des) cas d'usage ajouté(s)
    return _suivant_ou_projet(projet_id, collectivite_id, a_completer_ids)


# ============================================================
# Usage d'un cas d'usage dans le projet (BDD_UsagesProjets)
# ============================================================


@router.get("/projet/{projet_id}/usage/{cas_id}")
def usage_modifier(
    request: Request,
    projet_id: int,
    cas_id: int,
    collectivite_id: int = 0,
    suite: str = "",
    ajout: int = 0,
    utilisateur: UtilisateurRecord = Depends(require_editor),
):
    projet = _projet_du_perimetre(utilisateur, projet_id)
    service = get_projet_service()
    donnees = service.usage_page_data(projet, cas_id)
    if donnees is None:
        # Cas d'usage non lié à ce projet : 404 uniforme (ne confirme rien)
        raise HTTPException(status_code=404, detail="Page introuvable")
    suivants = [i for i in _lire_suite(suite, service.cas_lies(projet_id)) if i != cas_id]
    return render(
        request,
        "usage.html",
        {
            "projet_id": projet_id,
            "projet_nom": str(projet.get("nom") or ""),
            "collectivite_id": collectivite_id,
            "ajout": bool(ajout),
            "suite": ",".join(map(str, suivants)),
            "nb_suivants": len(suivants),
            # « Compléter plus tard » : passe au suivant sans rien enregistrer
            "lien_plus_tard": _url_suivant_ou_projet(projet_id, collectivite_id, suivants),
            **donnees,
        },
        user=utilisateur,
    )


@router.post("/projet/{projet_id}/usage/{cas_id}")
def usage_enregistrer(
    request: Request,
    projet_id: int,
    cas_id: int,
    utilisateur: UtilisateurRecord = Depends(require_editor),
    csrf_token: str = Form(""),
    collectivite_id: int = Form(0),
    action: str = Form("retour"),
    nom: str = Form(""),
    description: str = Form(""),
    avancement_niveau: int = Form(0),
    departements: list[int] = Form([]),
    solutions: list[int] = Form([]),
    connectivites: list[int] = Form([]),
    nouvelle_solution_nom: str = Form(""),
    nouvelle_solution_type: str = Form(""),
    nouvelle_solution_partenaire: int = Form(0),
    suite: str = Form(""),
    ajout: int = Form(0),
):
    _projet_du_perimetre(utilisateur, projet_id)
    verify_csrf(request, csrf_token)
    service = get_projet_service()
    # Cas d'usage restant à compléter après celui-ci (ajout de plusieurs cas)
    suivants = [i for i in _lire_suite(suite, service.cas_lies(projet_id)) if i != cas_id]
    params: dict[str, object] = {"collectivite_id": collectivite_id}
    if suivants:
        params["suite"] = ",".join(map(str, suivants))
    if ajout:
        params["ajout"] = 1
    retour_usage = RedirectResponse(
        url=f"/projet/{projet_id}/usage/{cas_id}?{urlencode(params)}", status_code=303
    )
    try:
        formulaire = UsageProjetForm(
            nom=nom,
            description=description,
            avancement=avancement_depuis_niveau(avancement_niveau),
            departements=departements,
            solutions=solutions,
            connectivites=connectivites,
        )
        # Nouvelle solution : saisie dans le bloc « Ajouter une solution »,
        # créée même si l'on clique sur « Enregistrer » (rien n'est perdu)
        nouvelle_solution = (
            SolutionCreationForm(
                nom=nouvelle_solution_nom,
                type=nouvelle_solution_type,
                partenaire=nouvelle_solution_partenaire,
            )
            if nouvelle_solution_nom.strip()
            else None
        )
    except ValueError:  # ValidationError en hérite
        flash(request, "Formulaire invalide — vérifiez les champs saisis.", "error")
        return retour_usage
    # Ids absents des tables de référence : ignorés (journalisés), jamais écrits
    formulaire = service.references_existantes(projet_id, cas_id, formulaire)
    if not service.save_usage(projet_id, cas_id, formulaire, nouvelle_solution):
        raise HTTPException(status_code=404, detail="Page introuvable")
    if action == "solution":
        # On reste sur le cas d'usage pour voir la solution ajoutée (la saisie
        # du reste du formulaire est enregistrée dans tous les cas)
        if nouvelle_solution is None:
            flash(request, "Indiquez le nom de la solution à ajouter.", "error")
        else:
            flash(request, f"Solution « {nouvelle_solution.nom} » ajoutée à ce cas d'usage.")
        return retour_usage
    if nouvelle_solution is not None:
        flash(request, f"Solution « {nouvelle_solution.nom} » ajoutée à ce cas d'usage.")
    flash(request, "Cas d'usage du projet mis à jour !")
    # Cas suivant à compléter (ajout de plusieurs cas d'usage), sinon la fiche
    return _suivant_ou_projet(projet_id, collectivite_id, suivants)


@router.post("/projet/{projet_id}/usage/{cas_id}/retirer")
def usage_retirer(
    request: Request,
    projet_id: int,
    cas_id: int,
    utilisateur: UtilisateurRecord = Depends(require_editor),
    csrf_token: str = Form(""),
    collectivite_id: int = Form(0),
    suite: str = Form(""),
):
    """Retire un cas d'usage ajouté par mégarde (rien n'est supprimé). Pendant
    un enchaînement de formulaires, on passe au cas suivant."""
    _projet_du_perimetre(utilisateur, projet_id)
    verify_csrf(request, csrf_token)
    service = get_projet_service()
    nom = service.retirer_cas_usage(projet_id, cas_id)
    if nom is None:
        raise HTTPException(status_code=404, detail="Page introuvable")
    flash(request, f"Cas d'usage « {nom} » retiré du projet.")
    suivants = [i for i in _lire_suite(suite, service.cas_lies(projet_id)) if i != cas_id]
    return _suivant_ou_projet(projet_id, collectivite_id, suivants)


# ============================================================
# Partenaires — lier un existant ou créer
# ============================================================


@router.get("/projet/{projet_id}/partenaire/nouveau")
def partenaire_nouveau(
    request: Request,
    projet_id: int,
    collectivite_id: int = 0,
    utilisateur: UtilisateurRecord = Depends(require_editor),
):
    _projet_du_perimetre(utilisateur, projet_id)
    donnees = get_projet_service().partenaire_choices()
    return render(
        request,
        "partenaire.html",
        {
            "projet_id": projet_id,
            "collectivite_id": collectivite_id,
            "partenaires_existants": donnees["partenaires_existants"],
            "choices": {"roles": donnees["roles"]},
        },
        user=utilisateur,
    )


@router.post("/projet/{projet_id}/partenaire/nouveau")
def partenaire_creer(
    request: Request,
    projet_id: int,
    utilisateur: UtilisateurRecord = Depends(require_editor),
    csrf_token: str = Form(""),
    collectivite_id: int = Form(0),
    action: str = Form("retour"),
    partenaire_existant_id: int = Form(0),
    nom: str = Form(""),
    roles: str = Form(""),
    url: str = Form(""),
):
    _projet_du_perimetre(utilisateur, projet_id)
    verify_csrf(request, csrf_token)
    service = get_projet_service()

    if partenaire_existant_id:
        if service.link_partenaire(projet_id, partenaire_existant_id):
            flash(request, "Partenaire lié au projet !")
        else:
            flash(request, "Partenaire invalide.", "error")
    else:
        try:
            formulaire = PartenaireForm(nom=nom, roles=roles, url=url)
        except ValidationError:
            flash(request, "Le nom du partenaire est obligatoire (URL http(s) "
                           "si renseignée).", "error")
            return _continuer("partenaire", projet_id, collectivite_id)
        service.create_partenaire(projet_id, formulaire)
        flash(request, "Partenaire créé avec succès !")

    if action == "autre":
        return _continuer("partenaire", projet_id, collectivite_id)
    return _retour_projet(projet_id, collectivite_id)


# ============================================================
# Programmes — lier un existant ou créer
# ============================================================


@router.get("/projet/{projet_id}/programme/nouveau")
def programme_nouveau(
    request: Request,
    projet_id: int,
    collectivite_id: int = 0,
    utilisateur: UtilisateurRecord = Depends(require_editor),
):
    _projet_du_perimetre(utilisateur, projet_id)
    donnees = get_projet_service().programme_choices()
    return render(
        request,
        "programme.html",
        {
            "projet_id": projet_id,
            "collectivite_id": collectivite_id,
            "programmes_existants": donnees["programmes_existants"],
            "choices": {"echelle": donnees["echelle"]},
        },
        user=utilisateur,
    )


@router.post("/projet/{projet_id}/programme/nouveau")
def programme_creer(
    request: Request,
    projet_id: int,
    utilisateur: UtilisateurRecord = Depends(require_editor),
    csrf_token: str = Form(""),
    collectivite_id: int = Form(0),
    action: str = Form("retour"),
    programme_existant_id: int = Form(0),
    nom: str = Form(""),
    info_web: str = Form(""),
    echelle: str = Form(""),
):
    _projet_du_perimetre(utilisateur, projet_id)
    verify_csrf(request, csrf_token)
    service = get_projet_service()

    if programme_existant_id:
        if service.link_programme(projet_id, programme_existant_id):
            flash(request, "Programme lié au projet !")
        else:
            flash(request, "Programme invalide.", "error")
    else:
        try:
            formulaire = ProgrammeForm(nom=nom, info_web=info_web, echelle=echelle)
        except ValidationError:
            flash(request, "Le nom du programme est obligatoire (lien http(s) "
                           "si renseigné).", "error")
            return _continuer("programme", projet_id, collectivite_id)
        service.create_programme(projet_id, formulaire)
        flash(request, "Programme créé avec succès !")

    if action == "autre":
        return _continuer("programme", projet_id, collectivite_id)
    return _retour_projet(projet_id, collectivite_id)


# ============================================================
# Documents
# ============================================================


@router.get("/projet/{projet_id}/document/nouveau")
def document_nouveau(
    request: Request,
    projet_id: int,
    collectivite_id: int = 0,
    utilisateur: UtilisateurRecord = Depends(require_editor),
):
    _projet_du_perimetre(utilisateur, projet_id)
    return render(
        request,
        "document.html",
        {"projet_id": projet_id, "collectivite_id": collectivite_id},
        user=utilisateur,
    )


@router.post("/projet/{projet_id}/document/nouveau")
def document_creer(
    request: Request,
    projet_id: int,
    utilisateur: UtilisateurRecord = Depends(require_editor),
    csrf_token: str = Form(""),
    collectivite_id: int = Form(0),
    action: str = Form("retour"),
    titre: str = Form(""),
    lien: str = Form(""),
    type: str = Form(""),
):
    _projet_du_perimetre(utilisateur, projet_id)
    verify_csrf(request, csrf_token)
    try:
        formulaire = DocumentForm(titre=titre, lien=lien, type=type)
    except ValidationError:
        flash(request, "Le titre du document est obligatoire (lien http(s) "
                       "si renseigné).", "error")
        return _continuer("document", projet_id, collectivite_id)
    get_projet_service().create_document(projet_id, formulaire)
    flash(request, "Document créé avec succès !")

    if action == "autre":
        return _continuer("document", projet_id, collectivite_id)
    return _retour_projet(projet_id, collectivite_id)
