"""HTTP endpoints the app uses to show and change the assistant's data.
All of them need the app key, like the rest of the brain."""

from __future__ import annotations

from datetime import datetime, timedelta

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .assistant import Assistant, RobotUnreachable
from .store import PERSONALITIES, parse_time
from .tv import KEYS, TvError


def assistant_routes(assistant: Assistant, authorized) -> list[Route]:
    store = assistant.store

    def guarded(handler):
        async def endpoint(req: Request) -> Response:
            if not authorized(req):
                return Response(status_code=403)
            try:
                return JSONResponse(await handler(req))
            except RobotUnreachable as e:
                return JSONResponse({"error": str(e)}, status_code=502)
            except TvError as e:
                return JSONResponse({"error": str(e)}, status_code=502)
            except (ValueError, TypeError, AttributeError, KeyError) as e:
                return JSONResponse({"error": str(e) or repr(e)}, status_code=400)
        return endpoint

    async def profile(req: Request):
        if req.method == "PUT":
            return await assistant.set_profile(await req.json())
        return {"profile": store.profile, "personalities": PERSONALITIES}

    async def voices(req: Request):
        return (await assistant.robot_settings())["voices"]

    async def camera(req: Request):
        if req.method == "PUT":
            body = await req.json()
            # The switch first: turning the camera off must not depend on anything else in the request.
            if "enabled" in body:
                if not isinstance(body["enabled"], bool):
                    raise ValueError("enabled must be true or false")
                await assistant.set_camera(body["enabled"])
            if "proactive_minutes" in body:
                store.update_profile({"camera_comments_minutes": body["proactive_minutes"]})
        else:
            await assistant.robot_settings()
        return {"enabled": assistant.camera_on, "proactive_minutes": store.profile["camera_comments_minutes"]}

    async def notes(req: Request):
        if req.method == "POST":
            body = await req.json()
            return store.add_note(str(body["text"]), str(body.get("title", "")))
        return store.find_notes(req.query_params.get("search", ""))

    async def events(req: Request):
        if req.method == "POST":  # the owner adds it by hand, so no question is needed
            return store.add_event(store.make_event(**await req.json()))
        start = req.query_params.get("from")
        after = parse_time(start) if start else datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        days = max(1, min(int(req.query_params.get("days", 31)), 400))
        return {"events": store.agenda(after, after + timedelta(days=days)), "pending": assistant.pending_list()}

    async def pending(req: Request):
        approve = (await req.json())["approve"]
        return {"result": await assistant.answer(req.path_params["id"], approve is True, from_app=True)}

    async def memories(req: Request):
        return store.data["memories"]

    def remove(kind: str):
        async def handler(req: Request):
            return {"deleted": store.delete(kind, req.path_params["id"]) is not None}
        return handler

    async def tvs(req: Request):
        return assistant.tvs.describe()

    async def tv_control(req: Request):
        """Remote control buttons in the app: straight to the TV, without asking Claude."""
        body = await req.json()
        name = str(body.get("tv", ""))
        if "on" in body:
            if body["on"] is True:
                await assistant.tvs.turn_on(name)
            else:
                await assistant.tvs.use(name, lambda tv: tv.power(False))
        else:
            if body["key"] not in KEYS:
                raise ValueError(f"unknown button; use {', '.join(KEYS)}")
            await assistant.tvs.use(name, lambda tv: tv.keys([body["key"]]))
        return {"ok": True}

    async def health(req: Request):
        return await assistant.robot_health((await req.json())["action"] if req.method == "POST" else None)

    return [
        Route("/api/profile", guarded(profile), methods=["GET", "PUT"]),
        Route("/api/voices", guarded(voices), methods=["GET"]),
        Route("/api/camera", guarded(camera), methods=["GET", "PUT"]),
        Route("/api/notes", guarded(notes), methods=["GET", "POST"]),
        Route("/api/notes/{id}", guarded(remove("notes")), methods=["DELETE"]),
        Route("/api/calendar", guarded(events), methods=["GET", "POST"]),
        Route("/api/calendar/pending/{id}", guarded(pending), methods=["POST"]),
        Route("/api/calendar/{id}", guarded(remove("events")), methods=["DELETE"]),
        Route("/api/memories", guarded(memories), methods=["GET"]),
        Route("/api/memories/{id}", guarded(remove("memories")), methods=["DELETE"]),
        Route("/api/tvs", guarded(tvs), methods=["GET"]),
        Route("/api/tvs/control", guarded(tv_control), methods=["POST"]),
        Route("/api/health", guarded(health), methods=["GET", "POST"]),
    ]
