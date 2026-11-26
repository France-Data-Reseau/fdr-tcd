"""Environnement Jinja2 (autoescape actif par défaut) et contexte commun.

Les templates reçoivent toujours : request, messages (flash), csrf_token,
user (vue utilisateur ou None).

Global ``version_statique()`` : à ajouter en ``?v=`` à TOUT fichier CSS/JS
local (voir core/statiques.py — cache navigateur « immutable »).
"""

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.core.emojis import emoji_cas_usage
from app.core.flash import get_flashed_messages
from app.core.security import get_csrf_token
from app.core.statiques import VersionStatique
from app.repositories.base import first_value, ref_ids
from app.repositories.types import UtilisateurRecord

BASE_DIR = Path(__file__).resolve().parent.parent.parent

templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
# Helpers v1 conservés (adaptés aux records aplatis pygrister)
templates.env.globals["grist_field"] = first_value
templates.env.globals["ref_ids_of"] = lambda record, field: ref_ids(
    record.get(field) if record else None
)
# Emoji d'un cas d'usage (record BDD_CasUsages) — mêmes règles que la carte
templates.env.globals["emoji_cas"] = emoji_cas_usage

_version_statique = VersionStatique(BASE_DIR / "static")


def version_statique() -> str:
    """Version des fichiers statiques (GIT_SHA + empreinte du contenu)."""
    from app.dependencies import get_settings  # import tardif : pas de cycle

    settings = get_settings()
    return _version_statique(settings.GIT_SHA, fige=settings.is_production)


templates.env.globals["version_statique"] = version_statique


def user_view(record: UtilisateurRecord | None) -> dict | None:
    """Vue utilisateur pour les templates (mêmes clés que la session v1)."""
    if record is None:
        return None
    return {
        "id": record.get("id", 0),
        "email": record.get("email", ""),
        "prenom": record.get("prenom", ""),
        "nom": record.get("nom", ""),
        "organisation": record.get("organisation", ""),
        "droits": record.get("droits", ""),
        "collectivite_id": record.get("collectivite", 0) or 0,
    }


def render(
    request: Request,
    template: str,
    contexte: dict[str, Any] | None = None,
    user: UtilisateurRecord | None = None,
    status_code: int = 200,
):
    """Rend un template avec le contexte commun (messages, csrf, user)."""
    commun: dict[str, Any] = {
        "messages": get_flashed_messages(request),
        "csrf_token": get_csrf_token(request),
        "user": user_view(user),
    }
    if contexte:
        commun.update(contexte)
    return templates.TemplateResponse(
        request, template, commun, status_code=status_code
    )


def render_erreur(request: Request, titre: str, message: str, status_code: int):
    """Page d'erreur sobre, rendable à tout stade de la requête.

    Avant le middleware de session (corps trop volumineux) ou après une
    exception imprévue, la session peut manquer : contexte minimal (ni flash
    ni jeton CSRF). Même repli si le rendu complet échoue.
    """
    contexte: dict[str, Any] = {"titre": titre, "message": message}
    if "session" in request.scope:
        try:
            return render(request, "erreur.html", contexte, status_code=status_code)
        except Exception:  # repli ci-dessous : une page d'erreur ne doit pas échouer
            pass
    contexte.update({"messages": [], "csrf_token": "", "user": None})
    return templates.TemplateResponse(
        request, "erreur.html", contexte, status_code=status_code
    )
