"""Personal accounts on the robot (sign up / log in from the phone app).

Everything stays on the robot, in `accounts.json` next to config.json:
password hashes (scrypt) and hashed session tokens. Nothing goes to a cloud.

* Sign up needs the 4-digit code the robot says out loud, so only someone
  next to the robot can create an account. The first account is the owner.
* Log in needs the username and password (works from outside too, e.g.
  over Tailscale). Wrong passwords are rate-limited.
* A session token works wherever the app key works (`?k=` or X-App-Key), so
  every existing page and API accepts it.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse

USERNAME_RE = re.compile(r"^[\w.\-]{2,32}$")
MIN_PASSWORD = 8
LOGIN_FAILS_PER_HOUR = 10  # per username, plus a global limit below
GLOBAL_FAILS_PER_HOUR = 40
SESSION_DAYS = 180


def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32).hex()


def _token_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Accounts:
    def __init__(self, path: Path):
        self.path = path
        self.data = self._load()
        self.fails: dict[str, list[float]] = {}

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data.setdefault("users", {})
        data.setdefault("sessions", {})
        return data

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
        if os.name == "posix":
            os.chmod(self.path, 0o600)

    # ----------------------------------------------------------- checks --
    def user_for(self, token: str) -> str | None:
        """The username a session token belongs to, or None."""
        if not token:
            return None
        s = self.data["sessions"].get(_token_id(token))
        if not s or s.get("expires", 0) < time.time() or s.get("user") not in self.data["users"]:
            return None
        return s["user"]

    def _limited(self, username: str) -> bool:
        now = time.time()
        for k in list(self.fails):
            self.fails[k] = [t for t in self.fails[k] if now - t < 3600]
        total = sum(len(v) for v in self.fails.values())
        return len(self.fails.get(username, [])) >= LOGIN_FAILS_PER_HOUR or total >= GLOBAL_FAILS_PER_HOUR

    def _new_session(self, username: str, device: str) -> str:
        token = secrets.token_urlsafe(32)
        self.data["sessions"][_token_id(token)] = {
            "user": username, "device": device[:40], "created": time.time(),
            "expires": time.time() + SESSION_DAYS * 86400}
        # drop expired sessions
        now = time.time()
        self.data["sessions"] = {k: v for k, v in self.data["sessions"].items() if v.get("expires", 0) > now}
        self._save()
        return token

    # ------------------------------------------------------------ routes --
    async def status(self, req: Request):
        return JSONResponse({"has_accounts": bool(self.data["users"])})

    async def signup(self, req: Request, pairing) -> JSONResponse:
        body = await _json(req)
        username = str(body.get("username", "")).strip().lower()
        password = str(body.get("password", ""))
        if not USERNAME_RE.match(username):
            return JSONResponse({"error": "username: 2-32 letters, digits, . _ -", "field": "username"}, status_code=400)
        if len(password) < MIN_PASSWORD:
            return JSONResponse({"error": f"password: at least {MIN_PASSWORD} characters", "field": "password"},
                                status_code=400)
        if username in self.data["users"]:
            return JSONResponse({"error": "that username is taken", "field": "username"}, status_code=409)
        error = pairing.verify(body)  # proves the person is next to the robot
        if error is not None:
            return error
        salt = secrets.token_bytes(16)
        self.data["users"][username] = {
            "salt": salt.hex(), "hash": await asyncio.to_thread(_hash_password, password, salt), "created": time.time(),
            "role": "owner" if not self.data["users"] else "member"}
        token = self._new_session(username, str(body.get("device", "phone")))
        return JSONResponse({"token": token, "username": username, "role": self.data["users"][username]["role"]})

    async def login(self, req: Request) -> JSONResponse:
        body = await _json(req)
        username = str(body.get("username", "")).strip().lower()
        password = str(body.get("password", ""))
        if self._limited(username):
            return JSONResponse({"error": "too many wrong passwords; try again later"}, status_code=429)
        user = self.data["users"].get(username)
        # hash even for unknown users, so timing doesn't reveal which names exist
        salt = bytes.fromhex(user["salt"]) if user else b"\0" * 16
        digest = await asyncio.to_thread(_hash_password, password, salt)
        ok = hmac.compare_digest(digest, user["hash"] if user else "0" * 64)
        if not (user and ok):
            self.fails.setdefault(username, []).append(time.time())
            return JSONResponse({"error": "wrong username or password"}, status_code=403)
        token = self._new_session(username, str(body.get("device", "phone")))
        return JSONResponse({"token": token, "username": username, "role": user["role"]})

    def _me(self, req: Request) -> tuple[str | None, str]:
        token = req.query_params.get("k") or req.headers.get("x-app-key", "")
        return self.user_for(token), token

    async def me(self, req: Request) -> JSONResponse:
        user, _ = self._me(req)
        if not user:
            return JSONResponse({"error": "not logged in"}, status_code=403)
        u = self.data["users"][user]
        return JSONResponse({"username": user, "role": u["role"]})

    async def logout(self, req: Request) -> JSONResponse:
        user, token = self._me(req)
        if user:
            self.data["sessions"].pop(_token_id(token), None)
            self._save()
        return JSONResponse({"ok": True})

    async def change_password(self, req: Request) -> JSONResponse:
        user, token = self._me(req)
        if not user:
            return JSONResponse({"error": "not logged in"}, status_code=403)
        body = await _json(req)
        u = self.data["users"][user]
        old = await asyncio.to_thread(_hash_password, str(body.get("old", "")), bytes.fromhex(u["salt"]))
        if not hmac.compare_digest(old, u["hash"]):
            return JSONResponse({"error": "current password is wrong"}, status_code=403)
        new = str(body.get("new", ""))
        if len(new) < MIN_PASSWORD:
            return JSONResponse({"error": f"password: at least {MIN_PASSWORD} characters"}, status_code=400)
        salt = secrets.token_bytes(16)
        u["salt"], u["hash"] = salt.hex(), await asyncio.to_thread(_hash_password, new, salt)
        # sign out everywhere else
        keep = _token_id(token)
        self.data["sessions"] = {k: v for k, v in self.data["sessions"].items() if v["user"] != user or k == keep}
        self._save()
        return JSONResponse({"ok": True})

    async def list_users(self, req: Request) -> JSONResponse:
        """Owner only: accounts and their signed-in devices."""
        user, _ = self._me(req)
        if not user or self.data["users"][user]["role"] != "owner":
            return JSONResponse({"error": "owner only"}, status_code=403)
        out = []
        for name, u in self.data["users"].items():
            devices = [s["device"] for s in self.data["sessions"].values() if s["user"] == name]
            out.append({"username": name, "role": u["role"], "devices": devices})
        return JSONResponse({"users": out})

    async def remove_user(self, req: Request) -> JSONResponse:
        """Owner only: deletes another account and signs it out everywhere."""
        user, _ = self._me(req)
        if not user or self.data["users"][user]["role"] != "owner":
            return JSONResponse({"error": "owner only"}, status_code=403)
        name = str((await _json(req)).get("username", "")).lower()
        if name == user or name not in self.data["users"]:
            return JSONResponse({"error": "can't remove that account"}, status_code=400)
        del self.data["users"][name]
        self.data["sessions"] = {k: v for k, v in self.data["sessions"].items() if v["user"] != name}
        self._save()
        return JSONResponse({"ok": True})


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
        return body if isinstance(body, dict) else {}
    except Exception:
        return {}
