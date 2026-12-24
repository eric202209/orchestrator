"""The API can serve a built dashboard without changing any API route."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.dashboard import BuiltDashboardMiddleware

PAGE = '<div id="root"></div>'


@pytest.fixture
def client(tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(PAGE)
    (dist / "assets" / "app.js").write_text("export {}")
    (tmp_path / "secret.txt").write_text("outside")
    (dist / "link.txt").symlink_to(tmp_path / "secret.txt")
    app = FastAPI()

    @app.get("/")
    def root():
        return {"status": "running"}

    @app.api_route("/api/v1/items/", methods=["GET", "POST"])
    def items():
        return {"items": []}

    app.add_middleware(BuiltDashboardMiddleware, dist_dir=str(dist))
    return TestClient(app)


def test_pages_and_assets_are_served(client):
    for path in ("/", "/projects/1/tasks/2", "/authors", "/assets"):
        response = client.get(path)
        assert response.status_code == 200 and response.text == PAGE, path
        assert response.headers["cache-control"] == "no-cache"
    assert client.get("/assets/app.js").text == "export {}"
    assert client.head("/").status_code == 200


def test_api_routes_redirects_and_errors_are_unchanged(client):
    assert client.get("/api/v1/items/").json() == {"items": []}
    redirect = client.post("/api/v1/items", follow_redirects=False)
    assert redirect.status_code == 307
    for path in ("/api/v1/unknown", "/api", "/auth/unknown"):
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.json() == {"detail": "Not Found"}
    assert client.post("/projects/1").status_code == 404


def test_missing_assets_and_files_outside_the_build_are_not_served(client):
    for path in (
        "/assets/old.js",
        "/..%2fsecret.txt",
        "/%2e%2e/secret.txt",
        "/link.txt",
    ):
        response = client.get(path)
        assert response.status_code == 404 and "outside" not in response.text, path
