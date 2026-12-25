"""Controls the TV over Wi-Fi, without extra hardware or Home Assistant:
Android TV / Google TV, Samsung (Tizen) and LG (webOS).

Pairing happens in conversation: the robot finds the TV, the TV shows a code
(Android) or a question (Samsung, LG), and the owner answers it once.
Other TVs still work through Home Assistant or the infrared remote.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from pathlib import Path
from urllib.parse import urlparse

import httpx2
from anthropic.lib.tools import beta_async_tool

log = logging.getLogger(__name__)

CLIENT_NAME = "RobotHead"
WAKE_S = 4  # a TV that just woke up ignores app launches for a moment
KINDS = ("android", "samsung", "lg")

# name -> (Android link, Samsung app ids to try, LG app id)
APPS = {
    "youtube": ("https://www.youtube.com", ["111299001912"], "youtube.leanback.v4"),
    "netflix": ("netflix://", ["3201907018807", "11101200001"], "netflix"),
    "prime video": ("https://app.primevideo.com", ["3201910019365", "3201512006785"], "amazon"),
    "disney+": ("https://www.disneyplus.com", ["3201901017640"], None),
    "spotify": ("spotify://", ["3201606009684"], None),
}

# our key name -> (Android, Samsung, LG)
KEYS = {
    "play": ("MEDIA_PLAY", "KEY_PLAY", "PLAY"), "pause": ("MEDIA_PAUSE", "KEY_PAUSE", "PAUSE"),
    "stop": ("MEDIA_STOP", "KEY_STOP", "STOP"),
    "rewind": ("MEDIA_REWIND", "KEY_REWIND", "REWIND"),
    "fast_forward": ("MEDIA_FAST_FORWARD", "KEY_FF", "FASTFORWARD"),
    "up": ("DPAD_UP", "KEY_UP", "UP"), "down": ("DPAD_DOWN", "KEY_DOWN", "DOWN"),
    "left": ("DPAD_LEFT", "KEY_LEFT", "LEFT"), "right": ("DPAD_RIGHT", "KEY_RIGHT", "RIGHT"),
    "ok": ("DPAD_CENTER", "KEY_ENTER", "ENTER"), "back": ("BACK", "KEY_RETURN", "BACK"),
    "home": ("HOME", "KEY_HOME", "HOME"),
    "volume_up": ("VOLUME_UP", "KEY_VOLUP", "VOLUMEUP"), "volume_down": ("VOLUME_DOWN", "KEY_VOLDOWN", "VOLUMEDOWN"),
    "mute": ("VOLUME_MUTE", "KEY_MUTE", "MUTE"),
    "channel_up": ("CHANNEL_UP", "KEY_CHUP", "CHANNELUP"),
    "channel_down": ("CHANNEL_DOWN", "KEY_CHDOWN", "CHANNELDOWN"),
}


class TvError(RuntimeError):
    pass


def wake_on_lan(mac: str) -> None:
    raw = bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", mac))
    if len(raw) != 6:
        return
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(3):
            s.sendto(b"\xff" * 6 + raw * 16, ("255.255.255.255", 9))


# --------------------------------------------------------------- one per TV ---
class AndroidTv:
    def __init__(self, info: dict, folder: Path):
        from androidtvremote2 import AndroidTVRemote

        self.info = info
        self.remote = AndroidTVRemote(CLIENT_NAME, str(folder / "tv_cert.pem"), str(folder / "tv_key.pem"), info["host"])

    async def start_pairing(self) -> str:
        await self.remote.async_generate_cert_if_missing()
        _, self.info["mac"] = await self.remote.async_get_name_and_mac()
        await self.remote.async_start_pairing()
        return "The TV now shows a 6-character code. Ask the owner to read it, then call tv_pair_code."

    async def finish_pairing(self, code: str) -> None:
        await self.remote.async_finish_pairing(code)

    async def connect(self) -> None:
        await self.remote.async_connect()

    async def is_on(self) -> bool:
        return bool(self.remote.is_on)

    async def power(self, on: bool) -> None:
        if bool(self.remote.is_on) != on:
            self.remote.send_key_command("POWER")

    async def keys(self, names: list[str]) -> None:
        for name in names:
            self.remote.send_key_command(KEYS[name][0])
            await asyncio.sleep(0.25)

    async def open_app(self, app: str, link: str) -> None:
        self.remote.send_launch_app_command(link or APPS[app][0])

    async def youtube(self, video_id: str) -> None:
        self.remote.send_launch_app_command(f"https://www.youtube.com/watch?v={video_id}")

    async def type(self, text: str) -> None:
        self.remote.send_text(text)

    async def close(self) -> None:
        self.remote.disconnect()


class SamsungTv:
    def __init__(self, info: dict, folder: Path):
        from samsungtvws.async_remote import SamsungTVWSAsyncRemote

        self.info = info
        self.remote = SamsungTVWSAsyncRemote(info["host"], token=info.get("token"), port=8002, timeout=30,
                                             key_press_delay=0.25, name=CLIENT_NAME)

    async def _device(self) -> dict:
        async with httpx2.AsyncClient(timeout=4) as http:
            return (await http.get(f"http://{self.info['host']}:8001/api/v2/")).json().get("device", {})

    async def start_pairing(self) -> str:
        self.info["mac"] = (await self._device()).get("wifiMac", "")
        await self.connect()  # waits until the owner chooses Allow on the TV
        return ""

    async def connect(self) -> None:
        await self.remote.start_listening()
        if self.remote.token:
            self.info["token"] = self.remote.token

    async def is_on(self) -> bool:
        return (await self._device()).get("PowerState", "on") == "on"

    async def power(self, on: bool) -> None:
        if await self.is_on() != on:
            await self._send_key("KEY_POWER")

    async def _send_key(self, key: str) -> None:
        from samsungtvws.remote import SendRemoteKey

        await self.remote.send_command(SendRemoteKey.click(key))

    async def keys(self, names: list[str]) -> None:
        for name in names:
            await self._send_key(KEYS[name][1])

    async def _launch(self, app: str, meta: str = "") -> None:
        from samsungtvws.remote import ChannelEmitCommand

        installed = {a.get("appId") for a in await self.remote.app_list() or []}
        ids = APPS[app][1]
        app_id = next((i for i in ids if i in installed), ids[0])
        await self.remote.send_command(ChannelEmitCommand.launch_app(app_id, "DEEP_LINK", meta))

    async def open_app(self, app: str, link: str) -> None:
        if link:
            raise TvError("Samsung TVs can't open links directly; open the app without a link")
        await self._launch(app)

    async def youtube(self, video_id: str) -> None:
        await self._launch("youtube", f"v={video_id}")

    async def type(self, text: str) -> None:
        from samsungtvws.remote import SendInputString

        await self.remote.send_command(SendInputString.send(text))

    async def close(self) -> None:
        await self.remote.close()


class LgTv:
    def __init__(self, info: dict, folder: Path):
        from aiowebostv import WebOsClient

        self.info = info
        self.client = WebOsClient(info["host"], info.get("token"))

    async def start_pairing(self) -> str:
        await self.connect()  # waits until the owner accepts on the TV
        return ""

    async def connect(self) -> None:
        await self.client.connect()
        self.info["token"] = self.client.client_key
        macs = getattr(self.client, "mac_addresses", None)
        if macs:
            self.info["mac"] = next(iter(macs.values()))

    async def is_on(self) -> bool:
        return bool(self.client.tv_state.is_on)

    async def power(self, on: bool) -> None:
        if on == await self.is_on():
            return
        if on:
            raise TvError("the LG TV is in standby; turn on 'Turn on via Wi-Fi' in its settings")
        await self.client.power_off()

    async def keys(self, names: list[str]) -> None:
        for name in names:
            if name in ("play", "pause", "stop", "rewind", "fast_forward", "volume_up", "volume_down"):
                await getattr(self.client, name)()
            else:
                await self.client.button(KEYS[name][2])
            await asyncio.sleep(0.2)

    async def open_app(self, app: str, link: str) -> None:
        if link:
            raise TvError("LG TVs can't open links directly; open the app without a link")
        if not APPS[app][2]:
            raise TvError(f"opening {app} isn't supported on LG yet; use the home key and arrows")
        await self.client.launch_app(APPS[app][2])

    async def youtube(self, video_id: str) -> None:
        await self.client.launch_app_with_params(
            APPS["youtube"][2], {"contentTarget": f"https://www.youtube.com/tv?v={video_id}"})

    async def type(self, text: str) -> None:
        raise TvError("typing isn't supported on LG TVs; use the arrow keys")

    async def close(self) -> None:
        await self.client.disconnect()


DRIVERS = {"android": AndroidTv, "samsung": SamsungTv, "lg": LgTv}


# ---------------------------------------------------------------- the manager ---
class TvManager:
    def __init__(self, path: Path):
        self.path = path  # tvs.json: contains pairing tokens, so it is never sent to the app
        self.tvs: dict[str, dict] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        self.open: dict[str, object] = {}
        self.pairing: tuple[str, object] | None = None
        self._lock = asyncio.Lock()

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.tvs, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.path)

    def describe(self) -> list[dict]:
        return [{"name": n, "kind": t["kind"], "host": t["host"]} for n, t in self.tvs.items()]

    async def close(self) -> None:
        for tv in self.open.values():
            try:
                await tv.close()
            except Exception:
                log.debug("closing TV failed", exc_info=True)
        self.open.clear()

    # ------------------------------------------------------- finding TVs --
    async def find(self, seconds: float = 4) -> list[dict]:
        found = await asyncio.gather(_find_android(seconds), _find_ssdp(seconds))
        return [tv for group in found for tv in group]

    async def pair(self, name: str, host: str, kind: str) -> str:
        if kind not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        if not ipaddress.ip_address(host).is_private:
            raise ValueError("host must be the TV's address on the home network")
        info = {"kind": kind, "host": host}
        tv = DRIVERS[kind](info, self.path.parent)
        try:
            next_step = await asyncio.wait_for(tv.start_pairing(), 60)
        except Exception as e:
            raise TvError(f"pairing with the TV at {host} failed (is it on, and did the owner accept?): {e!r}") from e
        if next_step:
            self.pairing = (name, tv)
            return next_step
        self._paired(name, tv)
        return f"connected to {name}"

    async def pair_code(self, code: str) -> str:
        if self.pairing is None:
            raise ValueError("no pairing is in progress; call tv_connect first")
        name, tv = self.pairing
        self.pairing = None
        try:
            await tv.finish_pairing(re.sub(r"\s", "", code).upper())
            await tv.connect()
        except Exception as e:
            raise TvError(f"the code didn't work, start again with tv_connect: {e!r}") from e
        self._paired(name, tv)
        return f"connected to {name}"

    def _paired(self, name: str, tv) -> None:
        self.tvs[name] = tv.info
        self.open[name] = tv
        self._save()

    # --------------------------------------------------------- using one --
    def _pick(self, name: str) -> str:
        if not self.tvs:
            raise TvError("no TV is connected yet. Offer to set it up: tv_find, then tv_connect. "
                          "For a TV that isn't supported, use Home Assistant or the infrared remote if you have them.")
        if not name:
            return next(iter(self.tvs))
        match = next((n for n in self.tvs if n.casefold() == name.casefold()), None)
        if match is None:
            raise ValueError(f"no TV called {name!r}; there is {', '.join(self.tvs)}")
        return match

    async def _connected(self, name: str):
        if name not in self.open:
            tv = DRIVERS[self.tvs[name]["kind"]](self.tvs[name], self.path.parent)
            await asyncio.wait_for(tv.connect(), 8)
            self.open[name] = tv
            self._save()  # tokens can be renewed
        return self.open[name]

    async def _drop(self, name: str) -> None:
        tv = self.open.pop(name, None)
        if tv:
            try:
                await asyncio.wait_for(tv.close(), 5)
            except Exception:
                log.debug("closing TV failed", exc_info=True)

    async def use(self, name: str, action):
        """Runs action(tv). The connection stays open for speed; if it went stale, reconnects once."""
        async with self._lock:
            name = self._pick(name)
            for last_try in (False, True):
                fresh = name not in self.open
                try:
                    return await action(await self._connected(name))
                except (TvError, ValueError):
                    raise
                except Exception as e:
                    await self._drop(name)
                    if fresh or last_try:
                        raise TvError(f"{name} doesn't answer: {e!r}. It may be off, or its address changed "
                                      "(tv_find and tv_connect fix that).") from e

    async def turn_on(self, name: str = "") -> str:
        """Makes sure the TV is on, and awake enough to take the next command."""
        name = self._pick(name)
        mac = self.tvs[name].get("mac")
        if mac:
            wake_on_lan(mac)
        for attempt in range(4):  # a sleeping TV needs a few seconds before it answers
            try:
                was_on = await self.use(name, lambda tv: tv.is_on())
                if not was_on:
                    await self.use(name, lambda tv: tv.power(True))
                if not was_on or attempt:
                    await asyncio.sleep(WAKE_S)
                return f"{name} is on"
            except TvError:
                if attempt == 3:
                    raise
                await asyncio.sleep(2)

    # ------------------------------------------------------------- tools --
    def tools(self) -> list:
        @beta_async_tool
        async def tv_find() -> str:
            """Look for TVs on the home Wi-Fi, to set one up. The TV must be on."""
            return json.dumps({"found": await self.find(), "already_connected": self.describe()}, ensure_ascii=False)

        @beta_async_tool
        async def tv_connect(name: str, host: str, kind: str) -> str:
            """Pair with a TV from tv_find. name: what the owner calls it, e.g. "salon". kind: android,
            samsung or lg. First tell the owner to look at the TV: Samsung and LG ask them to
            allow the connection, Android shows a code."""
            return await self.pair(name, host, kind)

        @beta_async_tool
        async def tv_pair_code(code: str) -> str:
            """Finish pairing with an Android TV, with the code the owner read from the screen."""
            return await self.pair_code(code)

        @beta_async_tool
        async def tv_power(on: bool, tv: str = "") -> str:
            """Turn the TV on or off. tv: its name, empty for the first one."""
            if on:
                return await self.turn_on(tv)
            await self.use(tv, lambda t: t.power(False))
            return "the TV is off"

        @beta_async_tool
        async def tv_play_youtube(search: str, tv: str = "") -> str:
            """Find a video on YouTube and play it on the TV: music, a trailer, a channel, any topic."""
            video_id, title = await find_youtube(search)
            await self.turn_on(tv)
            await self.use(tv, lambda t: t.youtube(video_id))
            return f"sent to the TV: {title}"

        @beta_async_tool
        async def tv_open_app(app: str, link: str = "", tv: str = "") -> str:
            """Open an app on the TV: youtube, netflix, prime video, disney+ or spotify. link (Android TV
            only): the page of one film, e.g. https://www.netflix.com/title/<id>?source=30; only use a link
            you are sure of. Without one, the app opens on its home screen: then help the owner find the
            film with tv_keys and tv_type, and say honestly that it isn't playing yet."""
            app = app.strip().lower()
            if app not in APPS:
                raise ValueError(f"known apps: {', '.join(APPS)}")
            if link and urlparse(link).scheme != "https":
                raise ValueError("link must start with https://")
            await self.turn_on(tv)
            await self.use(tv, lambda t: t.open_app(app, link))
            return f"opened {app}"

        @beta_async_tool
        async def tv_keys(keys: list[str], tv: str = "") -> str:
            """Press remote control buttons, in order: play, pause, stop, rewind, fast_forward, up, down,
            left, right, ok, back, home, volume_up, volume_down, mute, channel_up, channel_down.
            Repeat a name to press it more than once."""
            bad = [k for k in keys if k not in KEYS]
            if bad or not keys:
                raise ValueError(f"unknown buttons {bad}; use {', '.join(KEYS)}")
            await self.use(tv, lambda t: t.keys(keys[:30]))
            return "pressed " + ", ".join(keys[:30])

        @beta_async_tool
        async def tv_type(text: str, tv: str = "") -> str:
            """Type into the search box that is selected on the TV (Android TV and Samsung)."""
            await self.use(tv, lambda t: t.type(text))
            return "typed"

        return [tv_find, tv_connect, tv_pair_code, tv_power, tv_play_youtube, tv_open_app, tv_keys, tv_type]


async def find_youtube(search: str) -> tuple[str, str]:
    """The first video on YouTube's own results page (no API key needed)."""
    try:
        async with httpx2.AsyncClient(timeout=10, follow_redirects=True) as http:
            r = await http.get("https://www.youtube.com/results", params={"search_query": search},
                               headers={"User-Agent": "Mozilla/5.0", "Cookie": "SOCS=CAI"})
    except httpx2.HTTPError as e:
        raise TvError(f"can't reach YouTube: {e!r}") from e
    return first_video(r.text)


def first_video(page: str) -> tuple[str, str]:
    m = re.search(r'"videoRenderer":\{"videoId":"([\w-]{11})"', page)
    if not m:
        raise TvError("no video found on YouTube; open the app with tv_open_app instead")
    title = re.search(r'"title":\{"runs":\[\{"text":("(?:[^"\\]|\\.)*")', page[m.end():])
    return m.group(1), json.loads(title.group(1)) if title else "a video"


# ---------------------------------------------------------------- discovery ---
async def _find_android(seconds: float) -> list[dict]:
    from zeroconf import ServiceStateChange
    from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

    kind, names = "_androidtvremote2._tcp.local.", set()

    def changed(zeroconf, service_type, name, state_change):
        if state_change is ServiceStateChange.Added:
            names.add(name)

    found = []
    async with AsyncZeroconf() as zc:
        browser = AsyncServiceBrowser(zc.zeroconf, kind, handlers=[changed])
        await asyncio.sleep(seconds)
        await browser.async_cancel()
        for name in names:
            info = AsyncServiceInfo(kind, name)
            if await info.async_request(zc.zeroconf, 1500):
                host = next(iter(info.parsed_scoped_addresses()), None)
                if host:
                    found.append({"name": name.split(".")[0], "host": host, "kind": "android"})
    return found


class _Ssdp(asyncio.DatagramProtocol):
    def __init__(self):
        self.replies: dict[str, str] = {}

    def datagram_received(self, data, addr):
        self.replies[addr[0]] = self.replies.get(addr[0], "") + data.decode(errors="replace").lower()

    def error_received(self, exc):
        log.debug("ssdp: %r", exc)


async def _find_ssdp(seconds: float) -> list[dict]:
    """Samsung and LG TVs answer UPnP discovery."""
    targets = {"samsung": "urn:samsung.com:device:RemoteControlReceiver:1",
               "lg": "urn:lge-com:service:webos-second-screen:1"}
    transport, proto = await asyncio.get_running_loop().create_datagram_endpoint(_Ssdp, local_addr=("0.0.0.0", 0))
    try:
        for target in [*targets.values(), "urn:dial-multiscreen-org:service:dial:1"]:
            transport.sendto((f'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\n'
                              f"MX: 2\r\nST: {target}\r\n\r\n").encode(), ("239.255.255.250", 1900))
        await asyncio.sleep(seconds)
    finally:
        transport.close()
    found = []
    for host, text in proto.replies.items():
        if "samsung" in text:
            found.append({"name": "Samsung TV", "host": host, "kind": "samsung"})
        elif "webos" in text or "lge-com" in text:
            found.append({"name": "LG TV", "host": host, "kind": "lg"})
    return found
