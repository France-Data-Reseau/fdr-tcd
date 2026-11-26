"""Lot front : feuille de style (mobile, contrastes, police auto-hébergée) et
comportement des scripts (erreurs de la carte, saisie non enregistrée).

Les scripts sont exécutés avec Node quand il est disponible (DOM simulé,
aucun réseau) ; sinon ces tests sont ignorés.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

RACINE = Path(__file__).resolve().parents[2]
STATIC = RACINE / "static"
CSS = (STATIC / "style.css").read_text(encoding="utf-8")


# --- Lecture de la feuille de style -------------------------------------------


def _sans_commentaires(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _blocs(css: str) -> list[tuple[str, str, str]]:
    """(contexte @media, sélecteur, déclarations) pour chaque règle."""
    css = _sans_commentaires(css)
    regles: list[tuple[str, str, str]] = []
    pile: list[str] = []
    debut = 0
    i = 0
    while i < len(css):
        c = css[i]
        if c == "{":
            entete = css[debut:i].strip()
            if entete.startswith("@media"):
                pile.append(entete)
                debut = i + 1
            else:
                fin = css.index("}", i)
                regles.append((pile[-1] if pile else "", entete, css[i + 1:fin]))
                i = fin
                debut = fin + 1
        elif c == "}":
            if pile:
                pile.pop()
            debut = i + 1
        i += 1
    return regles


REGLES = _blocs(CSS)


def _declarations(selecteur: str, media: str = "") -> dict[str, str]:
    """Déclarations cumulées (ordre du fichier) des règles dont la liste de
    sélecteurs contient exactement ``selecteur``."""
    resultat: dict[str, str] = {}
    for contexte, selecteurs, corps in REGLES:
        if contexte != media:
            continue
        if selecteur not in [s.strip() for s in selecteurs.split(",")]:
            continue
        for decl in corps.split(";"):
            if ":" in decl:
                nom, valeur = decl.split(":", 1)
                resultat[nom.strip()] = valeur.strip()
    return resultat


def _variables() -> dict[str, str]:
    return {
        nom: valeur.strip()
        for nom, valeur in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", _declarations_brutes(":root"))
    }


def _declarations_brutes(selecteur: str) -> str:
    return "".join(corps for ctx, sel, corps in REGLES if sel.strip() == selecteur and not ctx)


VARIABLES = _variables()


def _couleur(valeur: str) -> str:
    """Résout var(--x) et les mots-clés simples en #rrggbb."""
    valeur = valeur.strip()
    m = re.fullmatch(r"var\((--[\w-]+)\)", valeur)
    if m:
        return _couleur(VARIABLES[m.group(1)])
    return {"white": "#ffffff", "#fff": "#ffffff"}.get(valeur, valeur)


# --- Contraste WCAG 2.x --------------------------------------------------------


def _luminance(hexa: str) -> float:
    hexa = hexa.lstrip("#")
    canaux = [int(hexa[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in canaux]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contraste(a: str, b: str) -> float:
    la, lb = _luminance(_couleur(a)), _luminance(_couleur(b))
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def _melange(avant: str, fond: str, alpha: float) -> str:
    a, f = _couleur(avant).lstrip("#"), _couleur(fond).lstrip("#")
    return "#" + "".join(
        f"{round(int(a[i:i + 2], 16) * alpha + int(f[i:i + 2], 16) * (1 - alpha)):02x}"
        for i in (0, 2, 4)
    )


def test_calcul_de_contraste_de_reference():
    assert round(contraste("#ffffff", "#000000"), 1) == 21.0
    # Valeur relevée par l'audit : blanc sur le teal des boutons
    assert round(contraste("#ffffff", "#43bfb5"), 2) == 2.24


def test_bouton_principal_texte_fonce_lisible():
    primaire = _declarations(".btn-primary")
    survol = _declarations(".btn-primary:hover")
    assert _couleur(primaire["color"]) == "#1e2a32"
    assert contraste(primaire["color"], primaire["background"]) >= 4.5
    assert contraste(primaire["color"], survol["background"]) >= 4.5


@pytest.mark.parametrize(
    "selecteur",
    [".badge", ".cas-usage-pill", ".domain-chip", ".flash-success", ".header-user-role",
     ".readonly-info", ".projet-chip", ".info-banner", ".cas-check-item:has(input:checked)"],
)
def test_teal_fonce_lisible_sur_teal_clair(selecteur):
    couleur = _declarations(selecteur)["color"]
    assert couleur == "var(--fnccr-teal-texte)"
    assert contraste(couleur, "var(--fnccr-teal-light)") >= 4.5
    # Message flash : fond teal clair à 95 % sur le haut du dégradé
    assert contraste(couleur, _melange("var(--fnccr-teal-light)", "#1a3a4a", 0.95)) >= 4.5


@pytest.mark.parametrize(
    "selecteur",
    [".record-list .record-meta", ".header-user-label", ".coll-info-label", ".modal-role",
     ".avancement-repere"],
)
def test_metadonnees_en_gris_lisible(selecteur):
    couleur = _declarations(selecteur)["color"]
    assert contraste(couleur, "#ffffff") >= 4.5
    assert contraste(couleur, "var(--gray-50)") >= 4.5  # fond du bloc des usages


def test_contour_de_focus_visible():
    regle = _declarations("a:focus-visible")
    assert regle["outline"].startswith("2px solid")
    couleur = regle["outline"].split("solid", 1)[1].strip()
    assert contraste(couleur, "#ffffff") >= 3
    assert contraste(couleur, "var(--gray-50)") >= 3
    # Les champs (outline:none au focus) retrouvent un contour au focus clavier
    for sel in (".form-group input:focus-visible", ".search-box input:focus-visible",
                ".filter-group select:focus-visible"):
        assert _declarations(sel)["outline"] == regle["outline"]
    # Curseur d'avancement : anneau autour du bouton
    anneau = _declarations(".avancement-curseur:focus-visible::-webkit-slider-thumb")["box-shadow"]
    assert "var(--fnccr-teal-texte)" in anneau


def test_projets_hors_filtre_opacite_de_la_version_deployee():
    """L'atténuation des projets hors filtre ne fait pas partie des quatre
    changements approuvés : opacité 0,55 de la version déployée, tant que
    Victor n'a pas tranché (registre ECARTS_UX_V1_V2.md §2)."""
    assert _declarations(".apercu-projet.hors-filtre")["opacity"] == "0.55"
    assert _declarations(".apercu-projet.hors-filtre:hover")["opacity"] == "1"


def test_lien_voir_le_detail_couleur_de_la_version_deployee():
    """Lien « Voir le détail du projet › » sur le fond gris-50 de la carte de
    projet (teal clair seulement au survol) : hors des quatre changements
    approuvés, il garde le teal foncé #339e95 de la version déployée tant que
    Victor n'a pas tranché (registre ECARTS_UX_V1_V2.md §2, « Contrastes
    restants »)."""
    assert _declarations(".apercu-voir")["color"] == "var(--fnccr-teal-dark)"


# --- Mobile ----------------------------------------------------------------------


def test_media_queries_du_plus_large_au_plus_etroit():
    css = _sans_commentaires(CSS)
    p1100 = css.index("@media (max-width: 1100px)")
    p960 = css.index("@media (max-width: 960px)")
    p640 = css.index("@media (max-width: 640px)")
    assert p1100 < p960 < p640


def test_bloc_mobile_carte_usages_et_pilules():
    mobile = "@media (max-width: 640px)"
    assert _declarations(".card.map-card", mobile)["padding"] == "0"
    assert _declarations(".usages-liste li", mobile)["flex-wrap"] == "wrap"
    assert _declarations(".usages-liste .usage-actions", mobile)["flex"] == "1 0 100%"
    pilule = _declarations(".modal-card .cas-usage-pill", mobile)
    assert pilule["white-space"] == "normal"
    assert pilule["max-width"] == "100%"
    # Rien de tout cela hors du bloc mobile
    assert "flex-wrap" not in _declarations(".usages-liste li")
    assert _declarations(".map-card")["padding"] == "0"


# --- Police Inter auto-hébergée -----------------------------------------------------


def test_police_inter_declaree_localement():
    faces = [corps for ctx, sel, corps in REGLES if sel.strip() == "@font-face"]
    assert len(faces) == 8  # 4 graisses x (latin, latin-ext)
    graisses = set()
    for corps in faces:
        assert "font-family: 'Inter'" in corps
        assert "font-display: swap" in corps
        assert "unicode-range: U+" in corps
        graisse = re.search(r"font-weight:\s*(\d+)", corps)
        assert graisse, corps
        graisses.add(graisse.group(1))
        url = re.search(r"src:\s*url\((/static/fonts/inter/[\w.-]+\.woff2)\)", corps)
        assert url, corps
        fichier = RACINE / url.group(1).lstrip("/")
        assert fichier.read_bytes()[:4] == b"wOF2"
    assert graisses == {"400", "500", "600", "700"}
    licence = (STATIC / "fonts/inter/OFL.txt").read_text(encoding="utf-8")
    assert "SIL OPEN FONT LICENSE Version 1.1" in licence
    assert "The Inter Project Authors" in licence


def test_aucune_reference_a_un_service_de_polices_tiers():
    for fichier in [*(RACINE / "templates").glob("*.html"), STATIC / "style.css"]:
        texte = fichier.read_text(encoding="utf-8")
        assert "fonts.googleapis.com" not in texte, fichier.name
        assert "fonts.gstatic.com" not in texte, fichier.name


# --- Scripts : contrôles statiques --------------------------------------------------

RESTITUTION_JS = (STATIC / "js/restitution.js").read_text(encoding="utf-8")


def test_tuiles_osm_sans_sous_domaines():
    assert "{s}.tile.openstreetmap.org" not in RESTITUTION_JS
    assert "'https://tile.openstreetmap.org/{z}/{x}/{y}.png'" in RESTITUTION_JS
    assert "attribution: '&copy; OpenStreetMap'" in RESTITUTION_JS


def test_statut_http_verifie_avant_lecture_du_corps():
    assert RESTITUTION_JS.index("resp.ok") < RESTITUTION_JS.index("resp.json()")


# --- Scripts exécutés (Node) --------------------------------------------------------

NODE = shutil.which("node")
avec_node = pytest.mark.skipif(NODE is None, reason="Node indisponible")

_HARNAIS_CARTE = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const scenarios = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
function el(id) {
  return { id, style: {}, dataset: {}, innerHTML: '', textContent: '', value: '', options: [{}],
    max: 0, attrs: {}, listeners: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; }, appendChild() {}, remove() {},
    focus() { global.document.activeElement = this; },
    querySelector() { return el('x'); }, querySelectorAll() { return []; },
    contains() { return false; } };
}
function echapper(v) {
  return String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}
async function run(scenario) {
  const reponses = Array.isArray(scenario) ? scenario : scenario.reponses;
  const focusAilleurs = !Array.isArray(scenario) && scenario.focusAilleurs;
  const els = {};
  const get = (id) => {
    // Le bouton « Réessayer » n'existe que s'il figure dans le message affiché
    const overlay = (els['loading-overlay'] || { innerHTML: '' }).innerHTML;
    if (id === 'carte-reessayer' && !overlay.includes('id="carte-reessayer"')) return null;
    return els[id] || (els[id] = el(id));
  };
  get('main-content').style.display = 'none';
  get('loading-overlay').innerHTML = '<p>Chargement</p>';
  // Premier bouton du message affiché : « Réessayer » ou lien de reconnexion
  get('loading-overlay').querySelector = (s) => (s === '.btn'
    ? (get('carte-reessayer') || get('lien-reconnexion')) : null);
  let appels = 0;
  const corps = el('body');
  global.document = { getElementById: get, querySelectorAll: () => [], addEventListener() {},
    querySelector: (s) => (s === '.tab-btn.active' ? get('onglet-general') : null),
    body: corps, activeElement: corps, contains: () => true,
    createElement: () => ({ innerHTML: '',
      set textContent(v) { this.innerHTML = echapper(v); } }) };
  const carte = { on() {}, setView() { return carte; }, invalidateSize() {},
    getZoom() { return 5; } };
  const ch = { addTo() { return ch; }, clearLayers() {}, eachLayer() {}, addLayer() {},
    bindTooltip() {}, on() {} };
  let tuile = null;
  global.L = { map: () => carte, tileLayer: (u) => { tuile = u; return ch; },
    control: { scale: () => ch }, layerGroup: () => ch, circleMarker: () => ch, marker: () => ch };
  global.setTimeout = () => 0;
  global.fetch = async () => {
    const r = reponses[Math.min(appels, reponses.length - 1)];
    appels++;
    if (r === 'reseau') throw new TypeError('Failed to fetch');
    return { ok: r.status >= 200 && r.status < 300, status: r.status,
      json: async () => {
        if (r.corps === undefined) throw new SyntaxError('Unexpected token <');
        return r.corps;
      } };
  };
  const erreurs = [];
  try { eval(src); } catch (e) { erreurs.push('eval: ' + e.message); }
  const attendre = async () => {
    for (let i = 0; i < 10; i++) await new Promise((r) => setImmediate(r));
  };
  await attendre();
  const etat = () => ({ overlay: get('loading-overlay').innerHTML,
    affichage: get('loading-overlay').style.display,
    contenu: get('main-content').style.display, appels,
    focus: global.document.activeElement.id });
  const etats = [etat()];
  try {
    (get('f-statut').listeners.change || []).forEach((f) => f());
    (get('reset-filters').listeners.click || []).forEach((f) => f());
  } catch (e) { erreurs.push('filtre: ' + e.message); }
  const bouton = get('carte-reessayer');
  if (bouton) {
    const clics = bouton.listeners.click || [];
    // Le clic détruit le bouton (message remplacé) : le navigateur renvoie le
    // focus sur <body> ; sauf si l'utilisateur a tabulé ailleurs entre-temps
    global.document.activeElement = focusAilleurs ? get('ailleurs') : corps;
    clics[clics.length - 1]();
    await attendre();
    etats.push(etat());
  }
  return { etats, erreurs, tuile };
}
(async () => {
  const sortie = [];
  for (const s of scenarios) sortie.push(await run(s));
  process.stdout.write(JSON.stringify(sortie));
})();
"""

_HARNAIS_SAISIE = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
function champ(name, value, type, tagName) {
  return { name, value, type: type || 'text', tagName: tagName || 'INPUT', disabled: false,
    checked: false, hasAttribute: () => false };
}
const form = { elements: [champ('csrf_token', 'x', 'hidden'), champ('nom', 'Projet'),
  champ('description', '', 'textarea', 'TEXTAREA')],
  querySelectorAll: () => [], appendChild() {} };
const formRetrait = { elements: [], querySelectorAll: () => [], appendChild() {} };
const doc = {}, win = {}, messages = [];
global.document = { querySelectorAll: (s) => (s === 'form[data-saisie-protegee]' ? [form] : []),
  addEventListener: (t, f) => (doc[t] = doc[t] || []).push(f),
  createElement: () => ({ setAttribute() {} }) };
global.window = { addEventListener: (t, f) => (win[t] = win[t] || []).push(f),
  confirm: (m) => { messages.push(m); return false; } };
eval(src);
function quitter() {
  let bloque = false;
  win.beforeunload.forEach((f) => f({ preventDefault() { bloque = true; } }));
  return bloque;
}
function retirer() {
  let annule = false;
  const bouton = { form: formRetrait, getAttribute: () => 'Retirer ce cas ?' };
  const clic = { target: { closest: () => bouton }, preventDefault() { annule = true; } };
  doc.click.forEach((f) => f(clic));
  return annule;
}
const r = {};
r.quitterSansModif = quitter();
r.retirerAnnule = retirer();
r.messageSansModif = messages[0];
form.elements[1].value = 'Projet modifié';
r.quitterAvecModif = quitter();
retirer();
r.messageAvecModif = messages[1];
form.elements[1].value = 'Projet';
r.quitterApresRetourInitial = quitter();
form.elements[2].value = 'Nouvelle description';
doc.submit.forEach((f) => f({ target: form, submitter: null }));
r.quitterApresEnvoi = quitter();
process.stdout.write(JSON.stringify(r));
"""


def _node(tmp_path: Path, harnais: str, *args: str):
    script = tmp_path / "harnais.js"
    script.write_text(harnais, encoding="utf-8")
    sortie = subprocess.run(
        [NODE or "node", str(script), *args], capture_output=True, encoding="utf-8",
        timeout=60, check=True,
    )
    return json.loads(sortie.stdout)


_DONNEES_VIDES = {
    "filtres": {"statuts": [], "couvertures": [], "domaines": [], "connectivites": [],
                "avancements": [], "cas_usages": []},
    "collectivites": [],
}


@avec_node
def test_carte_erreurs_de_chargement(tmp_path):
    scenarios = [
        [{"status": 503, "corps": {"error": "x"}}, {"status": 200, "corps": _DONNEES_VIDES}],
        [{"status": 401, "corps": {"error": "Non autorisé"}}],
        [{"status": 429}],
        ["reseau"],
        [{"status": 200}],  # corps illisible (page HTML)
        [{"status": 200, "corps": {"error": "x"}}],  # JSON inattendu
    ]
    fichier = tmp_path / "scenarios.json"
    fichier.write_text(json.dumps(scenarios), encoding="utf-8")
    # La page charge des modules de fonctions pures AVANT restitution.js :
    # le harnais exécute les mêmes fichiers, dans l'ordre du template
    page = (RACINE / "templates" / "restitution.html").read_text(encoding="utf-8")
    scripts = re.findall(r'<script src="/static/(js/[\w-]+\.js)\?v=', page)
    assert scripts[-1] == "js/restitution.js"
    carte = tmp_path / "carte.js"
    carte.write_text(
        "\n".join((STATIC / s).read_text(encoding="utf-8") for s in scripts), encoding="utf-8"
    )
    res = _node(tmp_path, _HARNAIS_CARTE, str(carte), str(fichier))

    for r in res:
        assert r["erreurs"] == []
        assert r["tuile"] == "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
        assert r["etats"][0]["contenu"] == "none"
        assert 'role="alert"' in r["etats"][0]["overlay"]

    indispo = "Le service est momentanément indisponible. Réessayez dans quelques instants."
    # 503 : message, bouton Réessayer, puis chargement réussi
    s503 = res[0]["etats"]
    assert indispo in s503[0]["overlay"] and "Réessayer" in s503[0]["overlay"]
    assert s503[1]["appels"] == 2 and s503[1]["contenu"] == "" and s503[1]["affichage"] == "none"
    # 401 : lien de reconnexion, pas de bouton Réessayer
    s401 = res[1]["etats"]
    session = "Votre session a expiré. Reconnectez-vous pour afficher la cartographie."
    assert session in s401[0]["overlay"]
    assert 'href="/login"' in s401[0]["overlay"] and "carte-reessayer" not in s401[0]["overlay"]
    assert len(s401) == 1
    # 429 : jamais lu comme du JSON
    trop = "Trop de requêtes en peu de temps. Réessayez dans une minute."
    assert trop in res[2]["etats"][0]["overlay"]
    for r in res[3:]:
        assert indispo in r["etats"][0]["overlay"]
    # Premier chargement : la page ne prend jamais le focus d'elle-même
    assert all(r["etats"][0]["focus"] == "body" for r in res)


@avec_node
def test_carte_focus_rendu_apres_reessayer(tmp_path):
    """Régression corrigée : « Réessayer » détruisait le bouton qui avait le
    focus, qui retombait sur <body>. Le focus est rendu au nouveau bouton,
    au lien de reconnexion ou à l'onglet actif — jamais volé à qui a tabulé
    ailleurs."""
    echec = {"status": 503, "corps": {"error": "x"}}
    scenarios = [
        [echec, echec],
        [echec, {"status": 200, "corps": _DONNEES_VIDES}],
        [echec, {"status": 401, "corps": {"error": "Non autorisé"}}],
        {"reponses": [echec, echec], "focusAilleurs": True},
    ]
    fichier = tmp_path / "scenarios.json"
    fichier.write_text(json.dumps(scenarios), encoding="utf-8")
    page = (RACINE / "templates" / "restitution.html").read_text(encoding="utf-8")
    scripts = re.findall(r'<script src="/static/(js/[\w-]+\.js)\?v=', page)
    carte = tmp_path / "carte.js"
    carte.write_text(
        "\n".join((STATIC / s).read_text(encoding="utf-8") for s in scripts), encoding="utf-8"
    )
    res = _node(tmp_path, _HARNAIS_CARTE, str(carte), str(fichier))
    assert all(r["erreurs"] == [] for r in res)
    assert [r["etats"][1]["focus"] for r in res] == [
        "carte-reessayer", "onglet-general", "lien-reconnexion", "ailleurs",
    ]


@avec_node
def test_reperes_d_avancement_ne_prennent_pas_le_focus(tmp_path):
    """Les repères sont dans un conteneur aria-hidden : un clic souris ne leur
    donne pas le focus (avertissement du navigateur), le curseur le reçoit
    sans anneau de focus."""
    harnais = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[2], 'utf8');
const ecouteurs = {};
const appelsFocus = [];
const curseur = { value: '2', className: 'avancement-curseur niveau-2', attrs: {},
  addEventListener() {}, setAttribute(k, v) { this.attrs[k] = v; },
  focus(options) { appelsFocus.push(options || null); } };
const repere = { textContent: 'Expérimentation', classList: { toggle() {} },
  getAttribute: () => '4',
  addEventListener(t, f) { ecouteurs[t] = f; } };
global.document = {
  getElementById: (id) => (id === 'avancement_niveau' ? curseur : { textContent: '' }),
  querySelectorAll: () => [repere],
};
eval(src);
let empeche = false;
ecouteurs.mousedown({ preventDefault() { empeche = true; } });
ecouteurs.click();
process.stdout.write(JSON.stringify({ empeche, valeur: curseur.value, appelsFocus }));
"""
    r = _node(tmp_path, harnais, str(STATIC / "js/usage.js"))
    assert r["empeche"] is True
    assert r["valeur"] == "4"
    assert r["appelsFocus"] == [{"focusVisible": False}]


@avec_node
def test_saisie_non_enregistree(tmp_path):
    r = _node(tmp_path, _HARNAIS_SAISIE, str(STATIC / "js/app.js"))
    assert r["quitterSansModif"] is False
    assert r["retirerAnnule"] is True
    assert r["messageSansModif"] == "Retirer ce cas ?"
    assert r["quitterAvecModif"] is True
    assert r["messageAvecModif"] == (
        "Retirer ce cas ?\n\nAttention : vos modifications non enregistrées seront perdues."
    )
    assert r["quitterApresRetourInitial"] is False
    assert r["quitterApresEnvoi"] is False
