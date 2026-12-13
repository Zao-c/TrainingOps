from src.api.frontend_routes import frontend_response


def test_frontend_serves_build_and_deep_links(tmp_path):
    (tmp_path / "index.html").write_text("<main>TrainingOps</main>", encoding="utf-8")
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app-valid.js").write_text("export {}", encoding="utf-8")

    for path in ("/app", "/app/login", "/app/learn", "/app/learn/courses/CP-valid",
                 "/app/learn/courses/CP-valid/lessons/LSN-valid", "/app/manage", "/app/manage/equipment",
                 "/app/manage/tasks", "/app/manage/incidents", "/app/manage/access",
                 "/app/manage/ask", "/app/manage/audit"):
        status, headers, data = frontend_response("GET", path, tmp_path)
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        assert headers["Cache-Control"] == "no-cache"
        assert b"TrainingOps" in data
    status, headers, data = frontend_response("HEAD", "/app/assets/app-valid.js", tmp_path)
    assert status == 200 and headers["Content-Type"] == "text/javascript"
    assert "immutable" in headers["Cache-Control"]


def test_frontend_keeps_other_endpoints_and_rejects_invalid_asset_paths(tmp_path):
    assert frontend_response("GET", "/api/student/courses", tmp_path) is None
    assert frontend_response("GET", "/main", tmp_path) is None
    assert frontend_response("GET", "/app/learn", tmp_path)[0] == 503
    for path in ("/app/assets/missing.js", "/app/assets/../index.html",
                 "/app/assets/%2e%2e/index.html", "/app/index.html", "/app/other"):
        assert frontend_response("GET", path, tmp_path)[0] == 404
