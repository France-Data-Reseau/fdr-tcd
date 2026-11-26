"""Garde-fou CSP sur les SOURCES : templates Jinja et fichiers JavaScript servis.

La politique (``script-src 'self'``, sans ``'unsafe-inline'`` ni
``'unsafe-eval'``) bloquerait en production, sans bruit côté serveur :
- un ``<script>`` inline (sans ``src``) ;
- un gestionnaire d'événement en attribut (``onclick=``, ``onerror=``…),
  écrit dans un template ou dans du HTML construit par un script ;
- une URL ``javascript:`` (ou ``vbscript:``) ;
- ``eval``, ``new Function`` ou un minuteur à chaîne de code (scripts maison).

Ce test échoue dès qu'un de ces motifs apparaît, AVANT tout rendu (les pages
rendues sont contrôlées par ailleurs : tests/api/test_correctifs_front.py).
Il vérifie aussi qu'il détecte bien chaque motif (sinon il serait muet).
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parents[2]
TEMPLATES = sorted((RACINE / "templates").rglob("*.html"))
# Tous les scripts servis, bibliothèques tierces comprises (static/vendor)
SCRIPTS = sorted((RACINE / "static").rglob("*.js"))
SCRIPTS_MAISON = sorted((RACINE / "static" / "js").rglob("*.js"))

_JINJA_EXPRESSION = re.compile(r"\{\{.*?\}\}", re.S)
_JINJA_BLOC = re.compile(r"\{%.*?%\}|\{#.*?#\}", re.S)
# Schéma d'URL exécutable, éventuellement coupé par des blancs ou des
# caractères de contrôle (le navigateur les ignore : « java\tscript: »)
_SCHEMA_EXECUTABLE = re.compile(
    r"j[\s\x00-\x1f]*a[\s\x00-\x1f]*v[\s\x00-\x1f]*a[\s\x00-\x1f]*s[\s\x00-\x1f]*c"
    r"[\s\x00-\x1f]*r[\s\x00-\x1f]*i[\s\x00-\x1f]*p[\s\x00-\x1f]*t[\s\x00-\x1f]*:"
    r"|vbscript\s*:",
    re.I,
)
_SCRIPT_OUVRANT = re.compile(r"<script\b[^>]*>", re.I)
_ATTRIBUT_SRC = re.compile(r"\bsrc\s*=", re.I)
# Attribut on*= dans une balise HTML (template ou chaîne d'un script)
_GESTIONNAIRE_EN_ATTRIBUT = re.compile(r"<[a-zA-Z][^<>\n]*?[\s\"'/]on[a-z]+\s*=", re.I)
_SET_ATTRIBUTE_ON = re.compile(r"setAttribute\(\s*['\"`]on[a-z]+", re.I)
_CODE_DYNAMIQUE = re.compile(
    r"\beval\s*\(|\bnew\s+Function\s*\(|\bset(?:Timeout|Interval)\s*\(\s*['\"`]"
)


def _sans_jinja(source: str) -> str:
    """Expressions remplacées par une valeur neutre, blocs et commentaires
    retirés : la structure HTML du template reste analysable."""
    return _JINJA_BLOC.sub(" ", _JINJA_EXPRESSION.sub("X", source))


class _AnalyseTemplate(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.violations: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        noms = {nom for nom, _ in attrs}
        if tag == "script" and not any(nom == "src" and valeur for nom, valeur in attrs):
            self.violations.append(f"<script> inline (ligne {self.getpos()[0]})")
        for nom in noms:
            if re.fullmatch(r"on[a-z]+", nom):
                self.violations.append(f"attribut {nom}= sur <{tag}> (ligne {self.getpos()[0]})")
        for nom, valeur in attrs:
            if valeur and _SCHEMA_EXECUTABLE.match(valeur.strip()):
                self.violations.append(f"URL exécutable dans {nom}= (ligne {self.getpos()[0]})")

    handle_startendtag = handle_starttag


def violations_template(source: str) -> list[str]:
    html = _sans_jinja(source)
    analyse = _AnalyseTemplate()
    analyse.feed(html)
    analyse.close()
    violations = list(analyse.violations)
    # Seconde lecture, indépendante de l'analyseur HTML
    for balise in _SCRIPT_OUVRANT.findall(html):
        if not _ATTRIBUT_SRC.search(balise):
            violations.append(f"<script> inline : {balise}")
    for motif in _GESTIONNAIRE_EN_ATTRIBUT.findall(html):
        violations.append(f"gestionnaire en attribut : {motif}")
    if _SCHEMA_EXECUTABLE.search(html):
        violations.append("URL javascript:/vbscript:")
    return sorted(set(violations))


def _sans_commentaires_js(source: str) -> str:
    """Retire les blocs /* … */ et les lignes entièrement commentées (//) : une
    documentation peut citer « javascript: ». Un commentaire de fin de ligne
    reste analysé (un « // » peut figurer dans une chaîne : « https:// »)."""
    source = re.sub(r"/\*.*?\*/", " ", source, flags=re.S)
    return "\n".join(
        ligne for ligne in source.splitlines() if not ligne.lstrip().startswith("//")
    )


def violations_script(source: str, maison: bool = True) -> list[str]:
    source = _sans_commentaires_js(source)
    violations = []
    if _SCRIPT_OUVRANT.search(source) or re.search(r"<script\b", source, re.I):
        violations.append("balise <script> construite par un script")
    for motif in _GESTIONNAIRE_EN_ATTRIBUT.findall(source):
        violations.append(f"gestionnaire en attribut dans du HTML construit : {motif}")
    if _SET_ATTRIBUTE_ON.search(source):
        violations.append("setAttribute('on…') : gestionnaire en attribut")
    if _SCHEMA_EXECUTABLE.search(source):
        violations.append("URL javascript:/vbscript:")
    if maison and _CODE_DYNAMIQUE.search(source):
        violations.append("eval / new Function / minuteur à chaîne (bloqués par la CSP)")
    return violations


def _relatif(chemin: Path) -> str:
    return chemin.relative_to(RACINE).as_posix()


def test_fichiers_trouves():
    assert len(TEMPLATES) >= 10
    assert {"restitution.js", "app.js", "securite_html.js"} <= {p.name for p in SCRIPTS}


@pytest.mark.parametrize("template", TEMPLATES, ids=_relatif)
def test_template_compatible_csp(template: Path):
    assert violations_template(template.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("script", SCRIPTS, ids=_relatif)
def test_script_compatible_csp(script: Path):
    maison = script in SCRIPTS_MAISON
    assert violations_script(script.read_text(encoding="utf-8"), maison=maison) == []


# --- Le garde-fou détecte bien chaque motif ---------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "<script>alert(1)</script>",
        "<SCRIPT type=\"module\">import x from './x.js'</SCRIPT>",
        "<script src=\"\"></script>",
        '<button onclick="envoyer()">OK</button>',
        "<img src=\"/x.png\" ONERROR='alert(1)'>",
        "<body onload=init()>",
        '<a href="javascript:void(0)">lien</a>',
        '<a href=" JavaScript:alert(1)">lien</a>',
        '<a href="java\tscript:alert(1)">lien</a>',
        '<form action="vbscript:msgbox(1)"></form>',
        '<input {% if x %}onchange="f()"{% endif %}>',
        '<a href="{{ url }}" onmouseover="{{ code }}">',
    ],
)
def test_detecte_les_motifs_interdits_dans_un_template(source: str):
    assert violations_template(source)


@pytest.mark.parametrize(
    "source",
    [
        '<script src="/static/js/app.js?v={{ version_statique() }}" defer></script>',
        '<a href="/projet/{{ p.id }}" class="btn" data-confirm="Retirer ?">x</a>',
        "{# onclick=\"jamais rendu\" #}<p>texte</p>",
        '<input name="online" value="{{ v }}">',
    ],
)
def test_ne_signale_pas_le_html_permis(source: str):
    assert violations_template(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "el.innerHTML = '<img src=x onerror=\"alert(1)\">';",
        "h += '<a href=\"#\" onclick=\\'go()\\'>';",
        "el.setAttribute('onclick', 'go()');",
        "lien.href = 'javascript:void(0)';",
        "zone.innerHTML = '<script src=\"/x.js\"></script>';",
        "eval(code);",
        "var f = new Function('return 1');",
        "setTimeout('rafraichir()', 100);",
    ],
)
def test_detecte_les_motifs_interdits_dans_un_script(source: str):
    assert violations_script(source)


@pytest.mark.parametrize(
    "source",
    [
        "bouton.addEventListener('click', function() { charger(); });",
        "image.onload = function() { afficher(); };",
        "var onglets = document.querySelectorAll('.tab-btn');",
        "h += '<img src=\"' + escAttr(urlSure(u)) + '\" alt=\"\">';",
        "setTimeout(function() { map.invalidateSize(); }, 100);",
        "if (i < n && j > 0) { ongletActif = i; }",
        "/* urlSure() refuse javascript: et vbscript: */ var x = 1;",
        "    // ni javascript:, ni data:\nvar y = 2;",
    ],
)
def test_ne_signale_pas_le_code_permis(source: str):
    assert violations_script(source) == []
