"""Fichiers statiques : version de cache (?v=) et en-têtes Cache-Control.

- ``version_statique()`` (global Jinja) : ajoutée en ``?v=`` à tous les CSS/JS
  locaux. Elle combine le GIT_SHA (quand il est défini) et une empreinte du
  CONTENU de ``static/`` : la version change dès qu'un fichier change, même si
  le GIT_SHA du .env n'a pas été mis à jour (ou après un retour arrière par
  retag d'image). Sans GIT_SHA (« dev »), l'empreinte seule.
- ``FichiersStatiques`` : ``Cache-Control: public, max-age=31536000,
  immutable`` quand la requête porte ``?v=`` (l'URL change à chaque version),
  ``max-age`` court sinon (images, ressources de Leaflet appelées par le CSS).
- Type MIME des polices auto-hébergées (Inter, ``static/fonts``) : déclaré
  explicitement, la table du système ne connaît pas toujours ``.woff2`` (la
  réponse partirait sinon en ``text/plain`` avec ``nosniff``).
"""

import hashlib
import mimetypes
import os
from pathlib import Path
from urllib.parse import parse_qs

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

RACINE_STATIQUE = Path(__file__).resolve().parent.parent.parent / "static"

CACHE_VERSIONNE = "public, max-age=31536000, immutable"
CACHE_COURT = "public, max-age=300"

_SHA_ABSENT = {"", "dev"}

mimetypes.add_type("font/woff2", ".woff2")


def _fichiers(racine: Path) -> list[Path]:
    if not racine.is_dir():
        return []
    return sorted(p for p in racine.rglob("*") if p.is_file())


def _signature(racine: Path) -> tuple:
    """Signature bon marché (chemins, tailles, dates) pour détecter un changement."""
    signature = []
    for chemin in _fichiers(racine):
        etat = chemin.stat()
        signature.append(
            (chemin.relative_to(racine).as_posix(), etat.st_size, etat.st_mtime_ns)
        )
    return tuple(signature)


def empreinte_contenu(racine: Path = RACINE_STATIQUE) -> str:
    """Empreinte SHA-256 (12 caractères) des chemins et contenus de ``racine``."""
    condensat = hashlib.sha256()
    for chemin in _fichiers(racine):
        condensat.update(chemin.relative_to(racine).as_posix().encode("utf-8"))
        condensat.update(b"\0")
        condensat.update(chemin.read_bytes())
        condensat.update(b"\0")
    return condensat.hexdigest()[:12]


class VersionStatique:
    """Calcule la version des fichiers statiques, avec mise en cache.

    ``fige=True`` (production) : empreinte calculée une seule fois — le
    contenu de l'image ne change pas. Sinon, recalculée dès que la signature
    des fichiers change (développement, rechargement à chaud).
    """

    def __init__(self, racine: Path = RACINE_STATIQUE):
        self.racine = racine
        self._signature: tuple | None = None
        self._empreinte = ""

    def empreinte(self, fige: bool) -> str:
        if fige and self._empreinte:
            return self._empreinte
        signature = _signature(self.racine)
        if signature != self._signature or not self._empreinte:
            self._empreinte = empreinte_contenu(self.racine)
            self._signature = signature
        return self._empreinte

    def __call__(self, git_sha: str = "", fige: bool = False) -> str:
        empreinte = self.empreinte(fige)
        sha = (git_sha or "").strip()
        if sha in _SHA_ABSENT:
            return empreinte
        # Caractères sûrs pour une URL, longueur bornée
        sha = "".join(c for c in sha if c.isalnum() or c in "-_.")[:12]
        return f"{sha}-{empreinte}" if sha else empreinte


def requete_versionnee(scope: Scope) -> bool:
    """Vrai si la requête porte un paramètre ``v`` non vide."""
    brut = scope.get("query_string", b"") or b""
    if not brut:
        return False
    valeurs = parse_qs(brut.decode("latin-1")).get("v", [])
    return any(v.strip() for v in valeurs)


class FichiersStatiques(StaticFiles):
    """StaticFiles avec une politique de cache explicite."""

    def file_response(
        self,
        full_path: str | os.PathLike[str],
        stat_result: os.stat_result,
        scope: Scope,
        status_code: int = 200,
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        response.headers["Cache-Control"] = (
            CACHE_VERSIONNE if requete_versionnee(scope) else CACHE_COURT
        )
        return response
