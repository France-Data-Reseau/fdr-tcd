"""Lot front : pages rendues (accessibilité, CSP, police auto-hébergée, garde
de saisie). Données synthétiques du conftest, aucun réseau."""

from html.parser import HTMLParser

import pytest

from tests.conftest import connecter

PAGES = {
    "menu": "/",
    "contribution": "/contribution",
    "collectivite": "/collectivite/5",
    "collectivite_nouveau": "/collectivite/nouveau",
    "projet": "/projet/10?collectivite_id=5",
    "projet_nouveau": "/projet/nouveau?collectivite_id=5",
    "usage": "/projet/10/usage/20?collectivite_id=5",
    "cas_usage": "/projet/10/cas-usage/nouveau?collectivite_id=5",
    "partenaire": "/projet/10/partenaire/nouveau?collectivite_id=5",
    "programme": "/projet/10/programme/nouveau?collectivite_id=5",
    "document": "/projet/10/document/nouveau?collectivite_id=5",
    "cartographie": "/cartographie",
    "admin": "/admin",
    "introuvable": "/projet/999?collectivite_id=5",
}


class Analyse(HTMLParser):
    """Relevé minimal de la structure d'une page."""

    VIDES = {"input", "br", "img", "meta", "link", "hr", "source", "area", "col", "embed",
             "wbr", "track", "param", "base"}

    def __init__(self):
        super().__init__()
        self.pile: list[str] = []
        self.elements: list[tuple[str, dict[str, str], tuple[str, ...]]] = []
        self.li_hors_liste = 0

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "li" and (not self.pile or self.pile[-1] not in ("ul", "ol", "menu")):
            self.li_hors_liste += 1
        self.elements.append((tag, a, tuple(self.pile)))
        if tag not in self.VIDES:
            self.pile.append(tag)

    def handle_endtag(self, tag):
        if tag in self.pile:
            while self.pile and self.pile.pop() != tag:
                pass

    def trouver(self, tag: str | None = None, **attrs: str):
        """Éléments du type ``tag`` portant exactement ces attributs."""
        return [
            a for t, a, _ in self.elements
            if (tag is None or t == tag) and all(a.get(k) == v for k, v in attrs.items())
        ]


def analyser(html: str) -> Analyse:
    page = Analyse()
    page.feed(html)
    return page


@pytest.fixture
def admin(client):
    connecter(client, "admin@exemple.fr")
    return client


@pytest.fixture
def pages(admin):
    rendus = {nom: admin.get(url) for nom, url in PAGES.items()}
    for nom, rep in rendus.items():
        attendu = 404 if nom == "introuvable" else 200
        assert rep.status_code == attendu, nom
    return {nom: rep.text for nom, rep in rendus.items()}


def test_aucun_appel_a_un_service_de_polices(pages, client):
    for nom, html in {**pages, "login": client.get("/login").text}.items():
        assert "fonts.googleapis.com" not in html, nom
        assert "fonts.gstatic.com" not in html, nom
        assert 'rel="preconnect"' not in html, nom


def test_fichiers_de_police_servis(client):
    for fichier in ("inter-v20-latin.woff2", "inter-v20-latin-ext.woff2"):
        rep = client.get(f"/static/fonts/inter/{fichier}")
        assert rep.status_code == 200
        assert rep.content[:4] == b"wOF2"
    licence = client.get("/static/fonts/inter/OFL.txt")
    assert licence.status_code == 200
    assert "SIL OPEN FONT LICENSE" in licence.text


def test_pages_compatibles_avec_la_csp(pages):
    """Aucun script inline, aucun gestionnaire on*=, aucun lien javascript:."""
    for nom, html in pages.items():
        page = analyser(html)
        for tag, attrs, _ in page.elements:
            if tag == "script":
                assert attrs.get("src", "").startswith("/static/"), (nom, attrs)
            assert not [k for k in attrs if k.startswith("on")], (nom, tag, attrs)
            assert not attrs.get("href", "").strip().lower().startswith("javascript:"), nom


def test_structure_des_listes(pages):
    for nom, html in pages.items():
        assert analyser(html).li_hors_liste == 0, nom


def test_champs_tous_nommes(pages):
    for nom, html in pages.items():
        page = analyser(html)
        cibles = {a["for"] for t, a, _ in page.elements if t == "label" and a.get("for")}
        for tag, attrs, parents in page.elements:
            if tag not in ("input", "select", "textarea"):
                continue
            if attrs.get("type") in ("hidden", "submit", "button"):
                continue
            nomme = (
                "label" in parents or attrs.get("aria-label") or attrs.get("aria-labelledby")
                or attrs.get("id") in cibles
            )
            assert nomme, (nom, tag, attrs)


@pytest.mark.parametrize("page,nom_radio", [("partenaire", "partenaire_existant_id"),
                                            ("programme", "programme_existant_id")])
def test_radios_groupees_dans_un_fieldset(pages, page, nom_radio):
    analyse = analyser(pages[page])
    radios = [(a, parents) for t, a, parents in analyse.elements
              if t == "input" and a.get("name") == nom_radio]
    assert radios
    for _, parents in radios:
        assert "fieldset" in parents and "ul" in parents
    legendes = analyse.trouver("legend")
    assert len(legendes) == 1 and "visuellement-masque" in legendes[0]["class"]


def test_cartographie_modale_onglets_et_filtres(pages):
    page = analyser(pages["cartographie"])
    cadre = page.trouver("div", role="dialog")
    assert len(cadre) == 1
    assert cadre[0]["aria-modal"] == "true"
    assert cadre[0]["aria-labelledby"] == "modal-titre"
    assert cadre[0]["tabindex"] == "-1"

    labels = {a["for"] for a in page.trouver("label") if a.get("for")}
    for ident in ("f-couverture", "f-statut", "f-domaine", "f-connectivite", "av-slider"):
        assert ident in labels
    curseur = page.trouver("input", id="av-slider")[0]
    assert curseur["aria-valuetext"] == "Tous"

    assert len(page.trouver(role="tablist")) == 1
    onglets = page.trouver("button", role="tab")
    assert [o["aria-selected"] for o in onglets] == ["true", "false"]
    for onglet in onglets:
        panneau = page.trouver(id=onglet["aria-controls"])[0]
        assert panneau["role"] == "tabpanel"
        assert panneau["aria-labelledby"] == onglet["id"]
    assert page.trouver(id="loading-overlay")[0]["role"] == "status"


def test_recherche_de_l_accueil_nommee(pages):
    recherche = analyser(pages["contribution"]).trouver("input", id="search")[0]
    assert recherche["aria-label"] == "Rechercher une collectivité"


def test_admin_noms_accessibles_propres_a_chaque_ligne(pages):
    page = analyser(pages["admin"])
    for nom in ("droits", "collectivite"):
        libelles = [a["aria-label"] for a in page.trouver("select", name=nom)]
        assert len(libelles) == 4 and len(set(libelles)) == 4
    boutons = [a["aria-label"] for a in page.trouver("button") if a.get("aria-label")]
    assert "Enregistrer les modifications de Alice Admin" in boutons
    assert len(set(boutons)) == len(boutons) == 4
    droits = [a["aria-label"] for a in page.trouver("select", name="droits")]
    assert "Droits de Eric Editeur" in droits


def test_message_flash_annonce(client):
    connecter(client, "admin@exemple.fr")
    html = client.get("/").text
    assert 'class="flash flash-success" role="status"' in html
    assert "Bienvenue, Alice" in html


@pytest.mark.parametrize("page", ["projet", "projet_nouveau", "usage", "collectivite",
                                  "collectivite_nouveau"])
def test_formulaires_d_edition_proteges(pages, page):
    formulaires = [a for t, a, _ in analyser(pages[page]).elements if t == "form"]
    assert sum("data-saisie-protegee" in a for a in formulaires) == 1


def test_retirer_reste_confirme(pages):
    for page in ("projet", "usage"):
        boutons = [a for a in analyser(pages[page]).trouver("button") if "data-confirmer" in a]
        assert boutons, page
