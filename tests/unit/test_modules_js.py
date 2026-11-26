"""Modules JavaScript de fonctions pures (échappement, URL sûres, filtres).

- Les tests ``node:test`` de tests/js/ sont lancés ici quand Node est
  disponible (ignorés sinon) ; la CI les lance aussi directement.
- La page de restitution charge ces modules AVANT restitution.js, avec la
  version de cache ``?v=`` ; restitution.js ne redéfinit plus ces fonctions.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parents[2]
STATIC_JS = RACINE / "static" / "js"
TESTS_JS = sorted((RACINE / "tests" / "js").glob("*.test.mjs"))
NODE = shutil.which("node")

MODULES = {
    "securite_html.js": ("SecuriteHtml", ("esc", "escAttr", "urlSure")),
    "filtres_restitution.js": (
        "FiltresRestitution", ("casVisible", "projetRetenu", "filtrerCollectivites"),
    ),
}


@pytest.mark.skipif(NODE is None, reason="Node indisponible")
def test_tests_javascript_node():
    assert TESTS_JS, "aucun test JavaScript dans tests/js/"
    resultat = subprocess.run(
        [NODE or "node", "--test", *(str(f) for f in TESTS_JS)],
        capture_output=True, encoding="utf-8", errors="replace", timeout=120, cwd=RACINE,
    )
    assert resultat.returncode == 0, resultat.stdout[-4000:] + resultat.stderr[-2000:]


def test_chaque_module_a_ses_tests_node():
    noms = {f.name for f in TESTS_JS}
    for module in MODULES:
        assert module.replace(".js", ".test.mjs") in noms, module


def _scripts_restitution() -> list[str]:
    page = (RACINE / "templates" / "restitution.html").read_text(encoding="utf-8")
    return re.findall(r"<script\b[^>]*>", page)


def test_modules_charges_avant_restitution_avec_version_et_defer():
    balises = _scripts_restitution()
    sources = [re.search(r'src="([^"]+)"', b).group(1) for b in balises]  # type: ignore[union-attr]
    position = {s.split("?")[0]: i for i, s in enumerate(sources)}
    principal = position["/static/js/restitution.js"]
    for module in MODULES:
        chemin = f"/static/js/{module}"
        assert chemin in position, f"{module} non chargé par restitution.html"
        assert position[chemin] < principal, f"{module} doit précéder restitution.js"
        balise = balises[position[chemin]]
        # Même mode d'exécution que restitution.js (defer : ordre du document)
        assert " defer" in balise, balise
        assert "?v={{ version_statique() }}" in balise, balise


def test_restitution_utilise_les_modules_sans_les_redefinir():
    source = (STATIC_JS / "restitution.js").read_text(encoding="utf-8")
    for module, (global_, fonctions) in MODULES.items():
        assert f"{global_}." in source, f"restitution.js n'utilise pas {module}"
        for fonction in fonctions:
            assert not re.search(rf"function\s+{fonction}\s*\(", source), fonction
    # L'ancienne version passait par le DOM (createElement + textContent)
    assert "d.textContent = s" not in source


def _code_sans_commentaires(source: str) -> str:
    """Retire les blocs /* … */ et les lignes de commentaire // (seules formes
    employées par ces modules)."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return "\n".join(ligne for ligne in source.splitlines() if not ligne.strip().startswith("//"))


def test_modules_purs_sans_acces_au_dom():
    for module, (global_, fonctions) in MODULES.items():
        source = (STATIC_JS / module).read_text(encoding="utf-8")
        assert re.search(rf"^var {global_} = \(function\(\) \{{", source, re.M), module
        code = _code_sans_commentaires(source)
        for interdit in ("document", "window", "innerHTML", "fetch(", "localStorage"):
            assert interdit not in code, (module, interdit)
        for fonction in fonctions:
            assert re.search(rf"\b{fonction}: {fonction}\b", source), (module, fonction)
