"""Serve a built dashboard from the API process, so running it needs no Node.js."""

from pathlib import PurePosixPath

from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse
from starlette.staticfiles import StaticFiles

_API_PATHS = ("/api", "/auth", "/docs", "/redoc", "/openapi.json", "/health")


class BuiltDashboardMiddleware:
    """Answer page and asset reads; every other request reaches the API unchanged.

    A mount at ``/`` would also match unknown API paths and disable FastAPI's
    trailing-slash redirects.
    """

    def __init__(self, app, dist_dir: str):
        self.app = app
        self.files = StaticFiles(directory=dist_dir)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (
            scope["type"] != "http"
            or scope["method"] not in {"GET", "HEAD"}
            or any(path == p or path.startswith(p + "/") for p in _API_PATHS)
        ):
            return await self.app(scope, receive, send)
        try:
            response = await self.files.get_response(self.files.get_path(scope), scope)
        except HTTPException as exc:
            if exc.status_code != 404 or PurePosixPath(path).suffix:
                response = PlainTextResponse(str(exc.detail), exc.status_code)
            else:
                # Client-side routes such as /projects/1 are all index.html,
                # which names the current asset files and must be revalidated.
                response = await self.files.get_response("index.html", scope)
                response.headers["Cache-Control"] = "no-cache"
        await response(scope, receive, send)
