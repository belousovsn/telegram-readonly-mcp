"""Setup wizard: a local web page on 127.0.0.1 that walks through the whole setup."""

from __future__ import annotations

import asyncio
import contextlib
import re
import secrets
import socket
import webbrowser
from importlib import resources

import segno
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from telethon import errors, utils

from . import clients
from .core import (
    blacklist_file,
    chat_kind,
    entity_ids,
    entity_usernames,
    fetch_folders,
    folder_title,
    forget_session,
    load_credentials,
    load_session,
    make_client,
    parse_blacklist,
    save_credentials,
    save_session,
    write_blacklist,
)


def qr_svg(url: str) -> str:
    return segno.make(url, error="m").svg_inline(scale=6, border=2, dark="#111", light="#fff")


class Wizard:
    def __init__(self):
        self.token = secrets.token_urlsafe(24)
        self.login_client = None
        self.qr = None
        self.qr_task: asyncio.Task | None = None
        self.login = {"state": "idle", "svg": "", "error": ""}
        self.reader = None
        self.me = None
        self.stop = asyncio.Event()

    # ----- helpers -----

    async def get_reader(self):
        """Read-only client on the saved session, or None if not signed in."""
        if self.reader is None:
            session = load_session()
            if not session or not load_credentials():
                return None
            client = make_client(session)
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                return None
            self.reader = client
            self.me = utils.get_display_name(await client.get_me())
        return self.reader

    async def drop_clients(self):
        for c in (self.reader, self.login_client):
            if c is not None:
                with contextlib.suppress(Exception):
                    await c.disconnect()
        if self.qr_task:
            self.qr_task.cancel()
        self.reader = self.login_client = self.qr = self.qr_task = None
        self.me = None

    async def finish_login(self):
        save_session(self.login_client.session.save())
        await self.login_client.disconnect()
        self.login_client = None
        self.login = {"state": "done", "svg": "", "error": ""}
        await self.get_reader()

    async def wait_qr(self):
        try:
            while True:
                try:
                    await self.qr.wait(timeout=30)
                    await self.finish_login()
                    return
                except asyncio.TimeoutError:
                    await self.qr.recreate()
                    self.login["svg"] = qr_svg(self.qr.url)
        except errors.SessionPasswordNeededError:
            self.login = {"state": "password", "svg": "", "error": ""}
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            self.login = {"state": "error", "svg": "", "error": str(e)}

    # ----- API -----

    async def state(self, _):
        reader = await self.get_reader()
        return {
            "credentials": load_credentials() is not None,
            "signed_in": reader is not None,
            "me": self.me,
            "login": self.login,
            "apps": clients.status(),
            "snippet": clients.manual_snippet(),
            "data_dir": str(blacklist_file().parent),
        }

    async def credentials(self, body):
        api_id = str(body.get("api_id", "")).strip()
        api_hash = str(body.get("api_hash", "")).strip().lower()
        if not api_id.isdigit():
            return {"error": "api_id"}
        if not re.fullmatch(r"[0-9a-f]{32}", api_hash):
            return {"error": "api_hash"}
        await self.drop_clients()
        save_credentials(int(api_id), api_hash)
        self.login = {"state": "idle", "svg": "", "error": ""}
        return {"ok": True}

    async def qr_start(self, _):
        await self.drop_clients()
        self.login_client = make_client(read_only=False)
        await self.login_client.connect()
        try:
            self.qr = await self.login_client.qr_login()
        except errors.ApiIdInvalidError:
            self.login = {"state": "error", "svg": "", "error": "api_id_invalid"}
            return self.login
        self.login = {"state": "waiting", "svg": qr_svg(self.qr.url), "error": ""}
        self.qr_task = asyncio.create_task(self.wait_qr())
        return self.login

    async def qr_status(self, _):
        return self.login

    async def password(self, body):
        try:
            await self.login_client.sign_in(password=body.get("password", ""))
        except errors.PasswordHashInvalidError:
            return {**self.login, "error": "wrong_password"}
        await self.finish_login()
        return self.login

    async def apps(self, body):
        errs = clients.apply(set(body.get("selected", [])))
        return {"apps": clients.status(), "errors": errs}

    async def chats(self, _):
        reader = await self.get_reader()
        if reader is None:
            return {"error": "not_signed_in"}
        bl = parse_blacklist(blacklist_file().read_text(encoding="utf-8")) if blacklist_file().exists() else None
        folders = [folder_title(f) for f in await fetch_folders(reader)]
        rows = []
        async for d in reader.iter_dialogs():
            e = d.entity
            kind = chat_kind(e)
            if not kind:
                continue
            blocked = bool(bl and (entity_ids(e) & bl.ids or entity_usernames(e) & bl.usernames))
            rows.append({"id": utils.get_peer_id(e), "title": d.name, "kind": kind,
                         "username": getattr(e, "username", None), "blocked": blocked})
        return {
            "folders": [{"title": t, "blocked": bool(bl and t.lower() in bl.folders)} for t in folders],
            "chats": rows,
        }

    async def blacklist(self, body):
        chats = [(int(c["id"]), str(c.get("title", "")).replace("\n", " ")) for c in body.get("chats", [])]
        write_blacklist([str(f) for f in body.get("folders", [])], chats)
        return {"ok": True}

    async def logout(self, _):
        """Ends the session in Telegram itself (it disappears from Devices) and deletes the local copy."""
        session = load_session()
        await self.drop_clients()
        if session and load_credentials():
            client = make_client(session, read_only=False)
            with contextlib.suppress(Exception):
                await client.connect()
                await client.log_out()
        forget_session()
        self.login = {"state": "idle", "svg": "", "error": ""}
        return {"ok": True}

    async def finish(self, _):
        self.stop.set()
        return {"ok": True}

    # ----- web -----

    def app(self) -> Starlette:
        def api(handler):
            async def endpoint(request: Request):
                if request.headers.get("x-token") != self.token:
                    return Response(status_code=403)
                body = await request.json() if request.method == "POST" else {}
                try:
                    return JSONResponse(await handler(body))
                except errors.FloodWaitError as e:
                    return JSONResponse({"error": "flood", "seconds": e.seconds})
                except Exception as e:  # noqa: BLE001
                    return JSONResponse({"error": "exception", "detail": f"{type(e).__name__}: {e}"})
            return endpoint

        async def page(request: Request):
            if request.query_params.get("t") != self.token:
                return Response("Open the link printed in the terminal.", status_code=403)
            html = resources.files("tg_readonly_mcp").joinpath("wizard.html").read_text(encoding="utf-8")
            return HTMLResponse(html.replace("__TOKEN__", self.token),
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

        routes = [Route("/", page)]
        for path, handler, method in [
            ("/api/state", self.state, "GET"),
            ("/api/credentials", self.credentials, "POST"),
            ("/api/qr/start", self.qr_start, "POST"),
            ("/api/qr/status", self.qr_status, "GET"),
            ("/api/password", self.password, "POST"),
            ("/api/apps", self.apps, "POST"),
            ("/api/chats", self.chats, "GET"),
            ("/api/blacklist", self.blacklist, "POST"),
            ("/api/logout", self.logout, "POST"),
            ("/api/finish", self.finish, "POST"),
        ]:
            routes.append(Route(path, api(handler), methods=[method]))
        return Starlette(routes=routes, middleware=[
            Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"]),
        ])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def serve(open_browser: bool = True, port: int | None = None) -> None:
    wizard = Wizard()
    port = port or free_port()
    url = f"http://127.0.0.1:{port}/?t={wizard.token}"
    server = uvicorn.Server(uvicorn.Config(wizard.app(), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    print("Setup is open in your browser. If it did not open, go to:")
    print(f"  {url}")
    print("Close this window or press Ctrl+C when you are done.", flush=True)
    if open_browser:
        webbrowser.open(url)
    stop = asyncio.create_task(wizard.stop.wait())
    await asyncio.wait([task, stop], return_when=asyncio.FIRST_COMPLETED)
    server.should_exit = True
    await task
    await wizard.drop_clients()
    print("Setup finished.")
