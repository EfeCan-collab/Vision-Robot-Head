// Robot Head relay (Cloudflare Workers + Durable Objects, free plan).
//
// Each robot keeps one WebSocket open to its own Durable Object:
//   wss://<relay>/r/<robot id>/_robot     (Authorization: Bearer <robot secret>)
// Phones open https://<relay>/r/<robot id>/ and everything under it (pages,
// API calls, the chat WebSocket) is passed through that socket to the robot.
// Accounts, the Claude API key and the conversation stay on the robot; the
// relay only carries messages and stores a hash of the robot's secret.
//
// Frames on the robot socket (JSON):
//   relay -> robot  {t:"http", id, method, path, headers, body}   body is base64
//   robot -> relay  {t:"http_res", id, status, headers, body}
//   relay -> robot  {t:"ws_open", id, path} / {t:"ws_msg", id, data} / {t:"ws_close", id}
//   robot -> relay  {t:"ws_msg", id, data} / {t:"ws_close", id, code}

const ID_RE = /^[a-z0-9]{16,40}$/;
const HTTP_TIMEOUT_MS = 30000;
const MAX_BODY = 8 * 1024 * 1024;
const REQ_HEADERS = ["content-type", "accept", "x-app-key", "accept-language", "user-agent"];

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname === "/" || url.pathname === "") {
      return new Response("Robot Head relay is running.", { headers: { "content-type": "text/plain" } });
    }
    const m = url.pathname.match(/^\/r\/([^/]+)(\/.*)?$/);
    if (!m || !ID_RE.test(m[1])) return new Response("not found", { status: 404 });
    if (!m[2]) return Response.redirect(`${url.origin}/r/${m[1]}/${url.search}`, 301);
    // One Durable Object per robot, kept in eastern Europe (close to Turkey).
    const stub = env.ROBOTS.get(env.ROBOTS.idFromName(m[1]), { locationHint: "eeur" });
    return stub.fetch(request);
  },
};

function b64encode(buf) {
  let s = "";
  const bytes = new Uint8Array(buf);
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

function b64decode(str) {
  const bin = atob(str || "");
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function sha256(text) {
  const d = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export class RobotRelay {
  constructor(ctx, env) {
    this.ctx = ctx;
    this.pending = new Map(); // http request id -> resolve
  }

  robot() {
    return this.ctx.getWebSockets("robot")[0] || null;
  }

  phone(id) {
    return this.ctx.getWebSockets("phone:" + id)[0] || null;
  }

  async fetch(request) {
    const url = new URL(request.url);
    const path = url.pathname.replace(/^\/r\/[^/]+/, "") || "/";
    const upgrade = (request.headers.get("upgrade") || "").toLowerCase() === "websocket";

    if (path === "/_robot") return this.connectRobot(request, upgrade);

    const robot = this.robot();
    if (!robot) return offlinePage();

    if (upgrade) {
      const id = crypto.randomUUID();
      const pair = new WebSocketPair();
      this.ctx.acceptWebSocket(pair[1], ["phone", "phone:" + id]);
      pair[1].serializeAttachment({ id });
      robot.send(JSON.stringify({ t: "ws_open", id, path: path + url.search }));
      return new Response(null, { status: 101, webSocket: pair[0] });
    }

    const body = request.body ? await request.arrayBuffer() : new ArrayBuffer(0);
    if (body.byteLength > MAX_BODY) return new Response("too large", { status: 413 });
    const headers = {};
    for (const h of REQ_HEADERS) { const v = request.headers.get(h); if (v) headers[h] = v; }
    const id = crypto.randomUUID();
    const answer = new Promise((resolve) => {
      this.pending.set(id, resolve);
      setTimeout(() => { if (this.pending.delete(id)) resolve(null); }, HTTP_TIMEOUT_MS);
    });
    robot.send(JSON.stringify({ t: "http", id, method: request.method, path: path + url.search, headers,
                                body: body.byteLength ? b64encode(body) : "" }));
    const res = await answer;
    if (!res) return new Response("The robot didn't answer in time.", { status: 504 });
    const out = new Headers();
    for (const [k, v] of Object.entries(res.headers || {})) out.set(k, v);
    out.set("cache-control", out.get("cache-control") || "no-store");
    return new Response(res.status === 204 ? null : b64decode(res.body), { status: res.status, headers: out });
  }

  async connectRobot(request, upgrade) {
    if (!upgrade) return new Response("expected a WebSocket", { status: 426 });
    const secret = (request.headers.get("authorization") || "").replace(/^Bearer\s+/i, "");
    if (secret.length < 32) return new Response("missing robot secret", { status: 401 });
    const hash = await sha256(secret);
    const known = await this.ctx.storage.get("secret_hash");
    if (known && known !== hash) return new Response("wrong robot secret", { status: 403 });
    if (!known) await this.ctx.storage.put("secret_hash", hash); // first robot to connect owns this id
    for (const old of this.ctx.getWebSockets("robot")) old.close(4000, "replaced by a new connection");
    const pair = new WebSocketPair();
    this.ctx.acceptWebSocket(pair[1], ["robot"]);
    return new Response(null, { status: 101, webSocket: pair[0] });
  }

  async webSocketMessage(ws, message) {
    const tags = this.ctx.getTags(ws);
    if (tags.includes("robot")) {
      let f;
      try { f = JSON.parse(message); } catch { return; }
      if (f.t === "http_res") {
        const resolve = this.pending.get(f.id);
        if (resolve) { this.pending.delete(f.id); resolve(f); }
      } else if (f.t === "ws_msg") {
        const p = this.phone(f.id);
        if (p) p.send(f.data);
      } else if (f.t === "ws_close") {
        const p = this.phone(f.id);
        if (p) p.close(f.code && f.code >= 3000 ? f.code : 1000, "closed by robot");
      } else if (f.t === "ping") {
        ws.send(JSON.stringify({ t: "pong" }));
      }
      return;
    }
    const { id } = ws.deserializeAttachment() || {};
    const robot = this.robot();
    if (!robot) { ws.close(1013, "robot offline"); return; }
    robot.send(JSON.stringify({ t: "ws_msg", id, data: typeof message === "string" ? message : "" }));
  }

  async webSocketClose(ws, code) {
    try { ws.close(code >= 1000 && code < 5000 && code !== 1005 && code !== 1006 ? code : 1000, "bye"); } catch {}
    const tags = this.ctx.getTags(ws);
    if (tags.includes("robot")) {
      for (const p of this.ctx.getWebSockets("phone")) p.close(1012, "robot went offline");
      return;
    }
    const { id } = ws.deserializeAttachment() || {};
    const robot = this.robot();
    if (robot && id) robot.send(JSON.stringify({ t: "ws_close", id }));
  }

  async webSocketError(ws) {
    await this.webSocketClose(ws, 1011);
  }
}

function offlinePage() {
  const html = `<!DOCTYPE html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Robot</title><body style="font:16px system-ui;margin:0;display:grid;place-items:center;height:100vh;text-align:center;padding:20px">
<div><h2>Robot çevrimdışı · Robot offline</h2><p>Robot açık ve internete bağlı mı? · Is the robot on and online?</p>
<button onclick="location.reload()" style="font:inherit;padding:10px 18px;border-radius:10px">Tekrar dene · Retry</button></div>`;
  return new Response(html, { status: 503, headers: { "content-type": "text/html; charset=utf-8", "retry-after": "10" } });
}
