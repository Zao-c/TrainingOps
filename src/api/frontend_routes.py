"""Serve the Vite build and its explicit application entry points."""
import mimetypes
import re
from pathlib import Path

DIST = Path(__file__).resolve().parents[2] / "web" / "dist"
PAGES = re.compile(r"/app(?:/|/login|/learn|/learn/assistant|/learn/troubleshoot|/learn/bookings|/learn/reports|/learn/tasks(?:/[A-Za-z0-9_-]{1,64})?|/manage(?:/equipment|/tasks|/incidents|/ask|/access|/audit)?|/teach(?:/approvals|/classes(?:/[A-Za-z0-9_-]{1,64})?|/courses|/tasks|/reviews|/bookings|/resources|/incidents|/library|/plans|/assistant)?|/learn/courses(?:/[A-Za-z0-9_-]{1,64}(?:/lessons/[A-Za-z0-9_-]{1,64})?)?)?")
ASSET = re.compile(r"/app/assets/([A-Za-z0-9_.-]+\.(?:js|css|webp|png|svg|woff2))")


def frontend_response(method, pathname, dist=None):
    if method not in ("GET", "HEAD") or not (pathname == "/app" or pathname.startswith("/app/")):
        return None
    dist = (dist or DIST).resolve()
    asset = ASSET.fullmatch(pathname)
    asset_request = asset is not None
    if asset_request:
        file = dist / "assets" / asset[1]
    elif PAGES.fullmatch(pathname):
        file = dist / "index.html"
    else:
        return _response(404, b"Page not found")
    if not file.resolve().is_relative_to(dist) or (asset_request and not file.is_file()):
        return _response(404, b"Asset not found")
    if not file.is_file():
        return _response(503, b"Frontend unavailable. Run npm --prefix web run build.")
    mime = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
    if file.suffix == ".js":
        mime = "text/javascript"
    return _response(200, file.read_bytes(), mime,
                     "public, max-age=31536000, immutable" if asset_request else "no-cache")


def _response(status, body, content_type="text/plain; charset=utf-8", cache="no-store"):
    return status, {"Content-Type": content_type, "Content-Length": str(len(body)),
                    "Cache-Control": cache}, body
