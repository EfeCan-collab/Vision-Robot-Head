"""Pictures and the font used by the phone page and the desktop window."""

from importlib import resources

from starlette.requests import Request
from starlette.responses import Response

ASSETS = {"head.webp": "image/webp", "robot.webp": "image/webp",
          "onest-latin.woff2": "font/woff2", "onest-latin-ext.woff2": "font/woff2"}


async def asset(req: Request):
    """No key needed: a page's CSS can't send one, and nothing here is private."""
    name = req.path_params["name"]
    if name not in ASSETS:
        return Response(status_code=404)
    data = resources.files("robot_app").joinpath(f"web/{name}").read_bytes()
    return Response(data, media_type=ASSETS[name], headers={"Cache-Control": "max-age=86400"})
