"""The assistant features: profile, memory, notes, calendar, camera switch and TV.

    python tests/test_assistant.py

Part 1 checks the pieces on their own (the TVs are fakes: no real TV is needed).
Part 2 runs the real brain and robot server (simulated) with a scripted Claude.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import wave
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedOK

from anthropic import AsyncAnthropic
from robot_app import tv as tvmod
from robot_app.agent import Agent
from robot_app.config import AppConfig
from robot_app.mcp_hub import HubTool, McpHub
from robot_app.store import FMT, Store, parse_time
from robot_app.tv import TvManager, first_video
from robot_head import health
from robot_head.head import Head, load_calibration
from robot_head.link import LinkError, SimLink
from robot_head.listen import Listener
from robot_head.media import Camera, CameraOff, Voice, _shift_pitch
from robot_head.settings import RobotSettings

sys.path.insert(0, str(Path(__file__).parent / "fixtures"))
from fake_claude import sse_body  # noqa: E402

API_PORT, ROBOT_PORT, BRAIN_PORT = 8778, 8779, 8777
PY = sys.executable


def raises(kind, fn, *args, **kw):
    try:
        fn(*args, **kw)
    except kind as e:
        return str(e)
    raise AssertionError(f"{fn} should have raised {kind}")


# ------------------------------------------------------------------ part 1 ---
def test_store(tmp: Path) -> None:
    s = Store(tmp / "a.json")
    assert s.profile["name"] == "Vision" and s.profile["wake_words"] == ["vizyon"]
    assert s.update_profile({"name": "Jarvis"})["wake_words"] == []
    raises(ValueError, s.update_profile, {"name": " "})
    raises(ValueError, s.update_profile, {"personality": "evil"})
    raises(ValueError, s.update_profile, {"nope": 1})
    assert s.update_profile({"camera_comments_minutes": 1})["camera_comments_minutes"] == 5

    s.add_note("süt al", "Market")
    assert s.find_notes("market SÜT") and not s.find_notes("ekmek")

    # repeats, short months and leap days
    s.add_event(s.make_event("rent", "2027-01-31 10:00", repeat="monthly"))
    days = [e["start"][:10] for e in s.agenda(parse_time("2027-02-01"), parse_time("2027-05-01"))]
    assert days == ["2027-02-28", "2027-03-31", "2027-04-30"], days
    s.add_event(s.make_event("bday", "2004-02-29", repeat="yearly"))
    days = [e["start"] for e in s.agenda(parse_time("2027-02-01"), parse_time("2028-03-01")) if e["title"] == "bday"]
    assert days == ["2027-02-28", "2028-02-29"], days
    raises(ValueError, s.make_event, "x", "tomorrow")
    raises(ValueError, s.make_event, "x", "2027-01-02 10:00", "2027-01-01 10:00")

    # reminders come once, survive a restart and are dropped when they're too old
    s = Store(tmp / "b.json")
    s.add_event(s.make_event("dentist", "2027-03-01 15:00", remind_minutes=60))
    s.add_event(s.make_event("standup", "2027-02-01 09:00", repeat="daily", remind_minutes=10))
    s.add_event(s.make_event("holiday", "2027-03-01"))
    s.add_event(s.make_event("silent", "2027-03-01 15:00", remind_minutes=-1))

    def due(when):
        return sorted(e["title"] for e, _ in s.due_reminders(parse_time(when)))

    assert due("2027-03-01 08:49") == []
    assert due("2027-03-01 08:50") == ["standup"]
    assert due("2027-03-01 09:00") == ["holiday"]
    assert due("2027-03-01 13:59") == []
    s = Store(tmp / "b.json")
    assert due("2027-03-01 14:00") == ["dentist"]
    assert due("2027-03-01 14:01") == []
    assert due("2027-03-02 08:55") == ["standup"]
    assert due("2027-03-03 12:00") == []

    (tmp / "c.json").write_text("{broken")
    assert Store(tmp / "c.json").data["notes"] == [] and (tmp / "c.damaged").exists()
    print("OK: profile, notes, calendar, reminders")


def test_robot_settings(tmp: Path) -> None:
    (tmp / "x-a-low.onnx").write_text("")
    voice = Voice(None, simulate=True, piper_model=str(tmp / "x-a-low.onnx"))
    listener = Listener(voice, None, "", "", "", ["robot"], "")
    cam = Camera(simulate=True)
    path = tmp / "settings.json"
    s = RobotSettings(path, cam, voice, listener)
    assert cam.capture()
    s.update({"camera_enabled": False, "voice": {"pitch": -3, "speed": 1.2}, "wake_words": ["Jarvis"]})
    raises(CameraOff, cam.capture)
    raises(ValueError, s.update, {"voice": {"pitch": 40}})
    raises(ValueError, s.update, {"voice": {"name": "../evil"}})
    raises(ValueError, s.update, {"camera_enabled": "yes"})

    # switched off while a photo is being taken: the photo is thrown away
    slow = Camera("sh -c 'echo photo'")
    with mock.patch("robot_head.media.subprocess.run",
                    side_effect=lambda *a, **k: (setattr(slow, "enabled", False),
                                                 mock.Mock(returncode=0, stdout=b"jpg"))[1]):
        raises(CameraOff, slow.capture)

    # the camera stays off after a restart, and also when the file is damaged
    cam2 = Camera(simulate=True)
    RobotSettings(path, cam2, Voice(None, simulate=True, piper_model=voice.piper_model))
    assert cam2.enabled is False
    path.write_text("{")
    cam3 = Camera(simulate=True)
    RobotSettings(path, cam3, voice)
    assert cam3.enabled is False

    assert listener.has_wake_word("hey jarvis ışığı aç") and listener.has_wake_word("robot saat kaç")
    assert listener.has_wake_word("robota söyle") and not listener.has_wake_word("bugün hava güzel")

    wav = tmp / "t.wav"
    with wave.open(str(wav), "wb") as w:
        w.setparams((1, 2, 16000, 0, "NONE", ""))
        w.writeframes(b"\0\1" * 1600)
    _shift_pitch(str(wav), 6)
    with wave.open(str(wav)) as w:
        assert w.getframerate() == round(16000 * 2 ** 0.5) and w.getnframes() == 1600

    class DeadLink(SimLink):
        def command(self, line, timeout=1.0):
            raise LinkError("no reply from ESP32")

    h = health.read(Head(DeadLink(), load_calibration(None)), cam, voice)
    assert h["controller"]["ok"] is False and h["face_board"] is None and h["fan"] is None, h
    assert health._flag("OK PONG pca1=0 pca2=1", "pca1") is False and health._flag("OK PONG", "pca1") is None
    print("OK: camera switch, voice settings, wake words, maintenance readings")


async def test_tv(tmp: Path) -> None:
    import androidtvremote2
    import aiowebostv

    tvmod.WAKE_S = 0
    mgr = TvManager(tmp / "tvs.json")
    try:
        await mgr.turn_on()
        raise AssertionError
    except tvmod.TvError as e:
        assert "no TV" in str(e)

    # Android TV: code pairing, deep links, keys, reconnecting after a dropped connection
    remote = mock.create_autospec(androidtvremote2.AndroidTVRemote, instance=True)
    remote.async_get_name_and_mac.return_value = ("TV", "aa:bb:cc:dd:ee:ff")
    remote.is_on = False
    remote.send_key_command.side_effect = lambda k, *a: setattr(remote, "is_on", not remote.is_on) if k == "POWER" else None
    with mock.patch("androidtvremote2.AndroidTVRemote", return_value=remote), \
            mock.patch.object(tvmod, "wake_on_lan") as wol:
        assert "code" in await mgr.pair("salon", "192.168.1.50", "android")
        await mgr.pair_code(" a1b2c3 ")
        remote.async_finish_pairing.assert_awaited_with("A1B2C3")
        await mgr.turn_on("Salon")
        await mgr.turn_on("salon")
        assert remote.is_on and wol.called and [c.args[0] for c in remote.send_key_command.call_args_list] == ["POWER"]
        await mgr.use("", lambda t: t.youtube("dQw4w9WgXcQ"))
        remote.send_launch_app_command.assert_called_with("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        tools = {t.name: t for t in mgr.tools()}
        await tools["tv_open_app"].call({"app": "Netflix"})
        remote.send_launch_app_command.assert_called_with("netflix://")
        remote.send_launch_app_command.side_effect = [androidtvremote2.ConnectionClosed("gone"), None]
        await mgr.use("", lambda t: t.open_app("netflix", ""))
        assert remote.async_connect.await_count == 2
        await tools["tv_keys"].call({"keys": ["pause"]})
        remote.send_key_command.assert_called_with("MEDIA_PAUSE")

    # LG
    lg = mock.create_autospec(aiowebostv.WebOsClient, instance=True)
    lg.client_key, lg.mac_addresses, lg.tv_state = "key", {"wifi": "aa:bb:cc:dd:ee:00"}, mock.Mock(is_on=True)
    with mock.patch("aiowebostv.WebOsClient", return_value=lg):
        await mgr.pair("yatak", "192.168.1.51", "lg")
        await mgr.use("yatak", lambda t: t.youtube("abc"))
        lg.launch_app_with_params.assert_awaited_with(
            "youtube.leanback.v4", {"contentTarget": "https://www.youtube.com/tv?v=abc"})
        await mgr.use("yatak", lambda t: t.keys(["pause", "ok"]))
        assert lg.pause.await_count == 1 and lg.button.await_args.args == ("ENTER",)
        await mgr.use("yatak", lambda t: t.power(False))
        assert lg.power_off.await_count == 1

    # Samsung: the real library, with the network replaced
    sent = []

    class Socket:
        def __init__(self):
            self.inbox = asyncio.Queue()
            self.inbox.put_nowait(json.dumps({"event": "ms.channel.connect", "data": {"token": "tok"}}))

        async def recv(self):
            if (msg := await self.inbox.get()) is None:
                raise ConnectionClosedOK(None, None)
            return msg

        async def send(self, raw):
            sent.append(json.loads(raw))
            if sent[-1].get("params", {}).get("event") == "ed.installedApp.get":
                self.inbox.put_nowait(json.dumps({"event": "ed.installedApp.get", "data": {
                    "data": [{"appId": "11101200001", "app_type": 2, "name": "Netflix"}]}}))

        async def close(self):
            self.inbox.put_nowait(None)

    async def device(self):
        return {"PowerState": "on", "wifiMac": "aa:bb:cc:dd:ee:01"}

    async def fake_connect(*a, **k):
        return Socket()

    with mock.patch("samsungtvws.async_connection.connect", fake_connect), \
            mock.patch.object(tvmod.SamsungTv, "_device", device):
        await mgr.pair("mutfak", "192.168.1.52", "samsung")
        await mgr.use("mutfak", lambda t: t.open_app("netflix", ""))
        assert sent[-1]["params"]["data"]["appId"] == "11101200001", sent[-1]
        await mgr.use("mutfak", lambda t: t.keys(["pause"]))
        assert sent[-1]["params"]["DataOfCmd"] == "KEY_PAUSE"
        await mgr.close()
    assert TvManager(tmp / "tvs.json").tvs["mutfak"]["token"] == "tok"
    try:
        await mgr.pair("x", "8.8.8.8", "samsung")
        raise AssertionError
    except ValueError:
        pass
    assert first_video('{"videoRenderer":{"videoId":"dQw4w9WgXcQ","thumbnail":{},"title":{"runs":[{"text":"A \\"B\\""}]}') \
        == ("dQw4w9WgXcQ", 'A "B"')
    print("OK: TV control (Android TV, LG, Samsung)")


# ------------------------------------------------------------------ part 2 ---
received: list[dict] = []
script: list = []  # what the scripted Claude does next: (tool, args) or None = end of turn


def result_of(body: dict) -> str:
    block = body["messages"][-1]["content"][0]
    return block["content"] if isinstance(block["content"], str) else block["content"][0].get("text", "[image]")


async def messages(request: Request):
    body = await request.json()
    received.append(body)
    step = script.pop(0) if script else None
    if callable(step):
        step = step(body)
    content = ([{"type": "tool_use", "id": f"t{len(received)}", "name": step[0], "input": step[1]}]
               if step else [{"type": "text", "text": f"end {len(received)}"}])
    return Response(sse_body({
        "id": f"msg_{len(received)}", "type": "message", "role": "assistant", "model": body["model"],
        "stop_reason": "tool_use" if step else "end_turn", "stop_sequence": None, "content": content,
        "usage": {"input_tokens": 1, "output_tokens": 1}}), media_type="text/event-stream")


async def test_look_around() -> None:
    """Looking around by itself leaves no trace unless the robot had something to say."""
    def handler(request):
        body = json.loads(request.content)
        step = script.pop(0) if script else None
        content = ([{"type": "tool_use", "id": f"l{len(script)}", "name": step[0], "input": step[1]}]
                   if step else [{"type": "text", "text": "ok"}])
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=sse_body({
            "id": "m", "type": "message", "role": "assistant", "model": body["model"], "content": content,
            "stop_reason": "tool_use" if step else "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}))

    hub = McpHub([])
    for name in ("capture_image", "speak"):
        tool = mock.Mock(to_dict=lambda n=name: {"name": n, "input_schema": {"type": "object"}},
                         call=mock.AsyncMock(return_value="done"))
        hub.tools[name] = HubTool("robot-head", name, tool, False)
    client = AsyncAnthropic(api_key="x", http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
    agent = Agent(AppConfig(), hub, mock.Mock(spec=["text", "tool_call", "tool_result", "notice"]), client=client)
    script[:] = [("capture_image", {})]
    await agent.look_around()
    assert agent.messages == []
    script[:] = [("capture_image", {}), ("speak", {"text": "Yeni gözlük!"})]
    await agent.look_around()
    assert len(agent.messages) == 6
    print("OK: looking around")


async def test_end_to_end(tmp: Path) -> None:
    (tmp / "config.json").write_text(json.dumps({
        "api_key": "test-key", "robot": {"url": f"http://127.0.0.1:{ROBOT_PORT}/mcp", "token": "robot-token"}}))
    (tmp / "app_key.txt").write_text("app-key")
    api = uvicorn.Server(uvicorn.Config(Starlette(routes=[Route("/v1/messages", messages, methods=["POST"])]),
                                        host="127.0.0.1", port=API_PORT, log_level="warning"))
    api_task = asyncio.create_task(api.serve())
    env = dict(os.environ, ANTHROPIC_BASE_URL=f"http://127.0.0.1:{API_PORT}")
    brain_url = f"http://127.0.0.1:{BRAIN_PORT}"
    # The brain starts first, as it can at boot; it must find the robot by itself later.
    procs = [subprocess.Popen([PY, "-m", "robot_app", "brain", "--config", str(tmp / "config.json"),
                               "--port", str(BRAIN_PORT)], env=env, cwd=tmp)]
    http = httpx2.AsyncClient(headers={"X-App-Key": "app-key"}, base_url=brain_url, timeout=20)
    try:
        for _ in range(60):
            await asyncio.sleep(0.25)
            try:
                if (await http.get("/api/info")).status_code == 200:
                    break
            except httpx2.HTTPError:
                pass
        await asyncio.sleep(1)
        procs.append(subprocess.Popen([PY, "-m", "robot_head", "serve", "--sim", "--no-idle", "--host", "127.0.0.1",
                                       "--port", str(ROBOT_PORT), "--token", "robot-token"], cwd=tmp))
        async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=app-key") as ws:
            async def wait_for(pred, timeout=30):
                async with asyncio.timeout(timeout):
                    while not pred(ev := json.loads(await ws.recv())):
                        pass
                    return ev

            async def say(text, *steps):
                script[:] = list(steps)
                n = len(received)
                await ws.send(json.dumps({"type": "chat", "text": text}))
                await wait_for(lambda e: e["type"] == "text" and e["text"].startswith("end"))
                return received[n:]

            await wait_for(lambda e: e["type"] == "status" and e.get("camera") is True)
            print("brain found the robot after a late start")

            # every endpoint needs the key
            async with httpx2.AsyncClient(base_url=brain_url) as stranger:
                for path in ("profile", "camera", "notes", "calendar", "memories", "tvs", "voices", "health"):
                    assert (await stranger.get(f"/api/{path}")).status_code == 403, path

            # a new name and character are used in the very next request, and by the microphone
            r = (await http.put("/api/profile", json={"name": "Jarvis", "personality": "funny",
                                                      "voice": {"pitch": -2}})).json()
            assert "warning" not in r, r
            robot = httpx2.AsyncClient(headers={"Authorization": "Bearer robot-token"})
            settings = (await robot.get(f"http://127.0.0.1:{ROBOT_PORT}/settings")).json()
            assert settings["wake_words"] == ["Jarvis"] and settings["voice"]["pitch"] == -2, settings
            assert (await http.put("/api/profile", json={"voice": {"pitch": 99}})).status_code == 400
            assert (await http.get("/api/profile")).json()["profile"]["voice"] == {"pitch": -2}
            calls = await say("ben kahveyi şekersiz içerim", ("remember", {"fact": "Kahveyi şekersiz içer"}))
            assert "Your name is Jarvis" in calls[0]["system"] and "Playful" in calls[0]["system"]
            assert "şekersiz" not in calls[0]["system"] and "şekersiz" in calls[1]["system"]
            assert calls[0]["messages"][-1]["content"].startswith("[")

            # calendar: the robot can't approve its own proposal in the same turn
            start = (datetime.now() + timedelta(minutes=20)).strftime(FMT)
            found = {}

            def confirm(body):
                if "id" not in found:
                    found["id"] = json.loads(result_of(body))["pending_id"]
                return "confirm_pending", {"pending_id": found["id"]}

            calls = await say("dişçiye gitmem lazım", ("calendar_add", {"title": "Dişçi", "start": start}), confirm)
            assert "hasn't answered" in result_of(calls[-1]), result_of(calls[-1])
            cal = (await http.get("/api/calendar")).json()
            assert cal["events"] == [] and cal["pending"][0]["id"] == found["id"], cal
            calls = await say("evet", confirm)
            assert result_of(calls[-1]).startswith("added")
            assert (await http.get("/api/calendar", params={"days": 2})).json()["events"][0]["title"] == "Dişçi"
            await wait_for(lambda e: e["type"] == "notice" and "Dişçi" in e["text"])
            print("calendar event added after a yes, and announced")

            # camera: off at once, old photo gone, can't be switched on without the owner
            calls = await say("ne görüyorsun", ("capture_image", {}))
            assert '"type": "image"' in json.dumps(calls[-1]["messages"])
            calls = await say("kamerayı kapat", ("camera_off", {}), ("capture_image", {}),
                              ("camera_on", {}), lambda b: ("confirm_pending", {
                                  "pending_id": json.loads(result_of(b))["pending_id"]}))
            assert '"type": "image"' not in json.dumps(calls[-1]["messages"])
            async with connect(f"ws://127.0.0.1:{BRAIN_PORT}/ws?k=app-key") as page:  # nor in a page opened now
                kinds = [e["type"] for e in json.loads(await page.recv())["events"]]
                assert "user" in kinds and "image" not in kinds, kinds
            assert "switched off" in result_of(calls[2]) and "hasn't answered" in result_of(calls[-1])
            assert (await http.get("/api/camera")).json()["enabled"] is False
            assert not any("robot_settings" in t["name"] for t in calls[0]["tools"])
            assert (await http.put("/api/camera", json={"enabled": True})).json()["enabled"] is True

            # notes and memory from the app
            await http.post("/api/notes", json={"text": "vida M3x10 al"})
            note = (await http.get("/api/notes", params={"search": "m3x10"})).json()[0]
            assert (await http.delete(f"/api/notes/{note['id']}")).json()["deleted"]
            memory = (await http.get("/api/memories")).json()[0]
            await http.delete(f"/api/memories/{memory['id']}")
            assert (await http.get("/api/memories")).json() == []

            # maintenance: real readings, switches, and nothing invented for missing sensors
            h = (await http.get("/api/health")).json()
            assert h["simulated"] and h["controller"]["ok"] and h["face_board"] and h["body_board"], h
            assert h["neck"] == {"on": False, "calibrated": False} and h["camera_enabled"] is True, h
            assert h["head_temp_c"] is None and h["servo_current_a"] is None
            for action, fan in (("fan_off", False), ("fan_on", True)):
                assert (await http.post("/api/health", json={"action": action})).json()["fan"] is fan
            assert (await http.post("/api/health", json={"action": "test_jaw"})).status_code == 200
            assert (await http.post("/api/health", json={"action": "test_neck"})).status_code == 400
            assert (await http.post("/api/health", json={"action": "explode"})).status_code == 400
            assert not any("health" in t["name"] for t in calls[0]["tools"])

            # TV buttons without a TV, and the pictures the phone app needs (relative, for the relay)
            assert (await http.post("/api/tvs/control", json={"key": "pause"})).status_code == 502
            assert (await http.post("/api/tvs/control", json={"key": "nope"})).status_code == 400
            page = (await http.get("/")).text
            for name in ("head.webp", "robot.webp", "onest-latin.woff2", "onest-latin-ext.woff2"):
                assert f"assets/{name}" in page and f"/assets/{name}" not in page and (await http.get(f"/assets/{name}")).status_code == 200, name
            assert (await http.get("/assets/phone.html")).status_code == 404

            # robot gone: the app must not claim that the camera is off
            procs[1].terminate()
            procs[1].wait()
            assert (await http.put("/api/camera", json={"enabled": False})).status_code == 502
            assert (await http.get("/api/health")).status_code == 502
            await robot.aclose()
        print("OK: end to end")
    finally:
        await http.aclose()
        for p in procs:
            p.terminate()
        api.should_exit = True
        await api_task


async def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    for name in ("store", "settings", "tv", "e2e"):
        (tmp / name).mkdir()
    test_store(tmp / "store")
    test_robot_settings(tmp / "settings")
    await test_tv(tmp / "tv")
    await test_look_around()
    await test_end_to_end(tmp / "e2e")
    print("OK: all checks passed")


if __name__ == "__main__":
    asyncio.run(main())
