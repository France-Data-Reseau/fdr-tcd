"""Route /health : vivacité sans I/O externe."""

from fastapi.testclient import TestClient

from app.main import app


def test_health_repond_sans_grist():
    client = TestClient(app)  # hors context manager : lifespan non exécuté
    reponse = client.get("/health")
    assert reponse.status_code == 200
    corps = reponse.json()
    assert corps["statut"] == "ok"
    assert "version" in corps


def test_favicon_sans_contenu_ni_erreur():
    """Pas d'icône d'onglet (comme la v1) : 204 vide, jamais 404 (erreur
    console du navigateur), sans session ni I/O."""
    client = TestClient(app)
    reponse = client.get("/favicon.ico", follow_redirects=False)
    assert reponse.status_code == 204
    assert reponse.content == b""


def test_docs_desactivees():
    client = TestClient(app)
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
