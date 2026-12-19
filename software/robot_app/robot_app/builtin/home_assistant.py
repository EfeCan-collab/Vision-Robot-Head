"""Built-in MCP server for Home Assistant (lights, TVs, AC, plugs, scenes, ...).

Uses Home Assistant's REST API with a long-lived access token, which works on
every Home Assistant install with no extra add-ons:
  Home Assistant -> your profile -> Security -> Long-lived access tokens -> Create.

The app starts this server itself when `home_assistant` is set in config.json.
You can also run it on its own for Claude Desktop:
  python -m robot_app mcp home_assistant      (needs HA_URL and HA_TOKEN)
"""

from __future__ import annotations

import json
import os

import httpx2
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

# Domains the robot may control. Locks, alarm panels and garage doors are left
# out on purpose; add them with HA_ALLOW_DOMAINS if you really want that.
DEFAULT_DOMAINS = {
    "light", "switch", "climate", "media_player", "fan", "cover", "scene", "script",
    "remote", "input_boolean", "vacuum", "humidifier", "water_heater", "button", "automation",
}


def build_server(base_url: str, token: str, allowed: set[str]) -> MCPServer:
    base_url = base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    mcp = MCPServer(
        "home-assistant",
        instructions=(
            "Controls the user's smart home through Home Assistant. Find devices with "
            "ha_find_entities (search by name, room or domain) before acting; never guess entity ids. "
            "Typical calls: light.turn_on {brightness_pct, color_name}, light.turn_off, "
            "climate.set_temperature {temperature}, climate.set_hvac_mode {hvac_mode: cool|heat|off|auto}, "
            "media_player.turn_on/turn_off/volume_set {volume_level 0-1}/select_source {source}, "
            "remote.send_command {command} for IR remotes, scene.turn_on."
        ),
    )

    async def request(method: str, path: str, body: dict | None = None):
        async with httpx2.AsyncClient(timeout=15) as client:
            try:
                r = await client.request(method, base_url + path, headers=headers, json=body)
            except httpx2.HTTPError as e:
                raise ToolError(f"can't reach Home Assistant at {base_url}: {e!r}") from e
        if r.status_code == 401:
            raise ToolError("Home Assistant rejected the token (401). Create a new long-lived access token.")
        if r.status_code >= 400:
            raise ToolError(f"Home Assistant error {r.status_code}: {r.text[:300]}")
        ctype = r.headers.get("content-type", "")
        return r.json() if "json" in ctype else r.text

    @mcp.tool()
    async def ha_find_entities(search: str = "", domain: str = "", area: str = "", limit: int = 60) -> str:
        """Find devices. search matches entity id or friendly name (case-insensitive), domain filters
        e.g. light/climate/media_player, area is a room name as named in Home Assistant."""
        states = await request("GET", "/api/states")
        in_area: set[str] | None = None
        if area:
            text = await request("POST", "/api/template", {"template": "{{ area_entities(%s) | tojson }}" % json.dumps(area)})
            in_area = set(json.loads(text) if isinstance(text, str) else text)
        s = search.lower()
        out = []
        for st in states:
            eid = st["entity_id"]
            name = st.get("attributes", {}).get("friendly_name", "")
            if domain and not eid.startswith(domain + "."):
                continue
            if in_area is not None and eid not in in_area:
                continue
            if s and s not in eid.lower() and s not in name.lower():
                continue
            out.append({"entity_id": eid, "name": name, "state": st["state"]})
        return json.dumps({"count": len(out), "entities": out[: max(1, min(limit, 300))]}, ensure_ascii=False)

    @mcp.tool()
    async def ha_get_state(entity_id: str) -> str:
        """Full state and attributes of one entity (brightness, temperature, sources, etc.)."""
        st = await request("GET", f"/api/states/{entity_id}")
        return json.dumps(st, ensure_ascii=False)[:4000]

    @mcp.tool()
    async def ha_call_service(domain: str, service: str, entity_id: str = "", data: dict | None = None) -> str:
        """Run a Home Assistant action, e.g. domain="light", service="turn_on", entity_id="light.desk",
        data={"brightness_pct": 40}. entity_id may be a comma-separated list."""
        if domain not in allowed:
            raise ToolError(f"domain {domain!r} is not allowed. Allowed: {', '.join(sorted(allowed))}")
        body = dict(data or {})
        if entity_id:
            ids = [e.strip() for e in entity_id.split(",") if e.strip()]
            bad = [e for e in ids if e.split(".")[0] not in allowed]
            if bad:
                raise ToolError(f"entities in a domain that isn't allowed: {bad}")
            body["entity_id"] = ids if len(ids) > 1 else ids[0]
        changed = await request("POST", f"/api/services/{domain}/{service}", body)
        summary = [{"entity_id": c["entity_id"], "state": c["state"]} for c in changed] if isinstance(changed, list) else changed
        return json.dumps({"ok": True, "changed": summary}, ensure_ascii=False)[:3000]

    return mcp


def main(argv: list[str] | None = None) -> None:
    url = os.environ.get("HA_URL", "http://homeassistant.local:8123")
    token = os.environ.get("HA_TOKEN", "")
    if not token:
        raise SystemExit("HA_TOKEN is not set (create a long-lived access token in your Home Assistant profile)")
    extra = {d.strip() for d in os.environ.get("HA_ALLOW_DOMAINS", "").split(",") if d.strip()}
    build_server(url, token, DEFAULT_DOMAINS | extra).run()
