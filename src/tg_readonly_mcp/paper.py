"""Morning paper: a daily edition of stories from the user's chats, shown as a local web page.

An AI writes the edition: it reads `material()` (the archive's messages of the last day with
signals about each chat), groups them into stories and passes them to `save_edition()`.
This module stores editions, turns sources into links and excerpts from the archive, serves the
page on 127.0.0.1 and logs what the reader does there: which stories were shown, opened, how long
they were read and which sources were clicked. Version 1 does not learn from the log yet.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import socket
import sqlite3
import time
import webbrowser
from datetime import datetime
from importlib import resources

from telethon import utils

from . import archive
from .core import _write_private, data_dir

DEFAULT_PORT = 47615
SIZES = {1, 2, 3}
KEPT_EDITIONS = 30  # editions the page links to; photos of older ones are deleted
PHOTO_NAME = re.compile(r"-?\d+_\d+\.jpg")


def paper_file():
    return data_dir() / "paper.sqlite3"


def photos_dir():
    return data_dir() / "paper_photos"


def photo_file(chat_id: int, msg_id: int):
    """The photo of a message, saved by the server before the edition that uses it."""
    return photos_dir() / f"{chat_id}_{msg_id}.jpg"


def token_file():
    return data_dir() / "paper_token.txt"


def page_token() -> str:
    """Kept between runs, so the page link can be bookmarked."""
    if token_file().exists():
        return token_file().read_text(encoding="utf-8").strip()
    token = secrets.token_urlsafe(18)
    _write_private(token_file(), token)
    return token


SCHEMA = """
CREATE TABLE IF NOT EXISTS editions(id INTEGER PRIMARY KEY, created INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS events(
    ts INTEGER, edition INTEGER, story TEXT, kind TEXT, value REAL, chat_id INTEGER, session TEXT
);
CREATE INDEX IF NOT EXISTS events_edition ON events(edition, story);
"""


def connect() -> sqlite3.Connection:
    paper_file().parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(paper_file(), timeout=30)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


# ---------- material for the AI ----------

def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def material(signals: dict[int, dict], profile: dict, hours: int = 24, max_chars: int = 150_000) -> str:
    """The last `hours` of archived messages, grouped by chat, with what is known about each chat.

    signals: {chat id: {"unread": int, "muted": bool, "folders": [...]}} for the chats the AI may
    see right now. Chats saved in the profile with no topics (test chats, bot logs) are left out,
    and so are messages without text (photos of an album). A text posted in several chats is shown
    once, with the other chats listed.
    """
    db = archive.connect()
    if db is None:
        raise ValueError("The local archive is off. Turn it on with: tg-readonly-mcp archive --days 7")
    since = int(time.time()) - hours * 3600
    try:
        rows = db.execute(
            "SELECT m.chat_id, m.id, m.date, m.sender, m.text, m.media, m.views, m.reactions, m.replies, c.title "
            "FROM messages m "
            "JOIN chats c ON c.id = m.chat_id WHERE m.date >= ? AND m.text != '' ORDER BY m.date",
            (since,)).fetchall()
    finally:
        db.close()

    by_chat: dict[int, list] = {}
    seen: dict[str, tuple[int, int]] = {}
    also: dict[tuple[int, int], list[str]] = {}
    for r in rows:
        cid = r["chat_id"]
        p = profile.get(str(cid))
        if cid not in signals or (p is not None and not p.get("topics")):
            continue
        key = _clean(r["text"]).lower()[:200]
        if len(key) > 60 and key in seen:  # the same post in another chat
            also.setdefault(seen[key], []).append(r["title"])
            continue
        seen[key] = (cid, r["id"])
        by_chat.setdefault(cid, []).append(r)

    def topic_of(cid):
        return (profile.get(str(cid), {}).get("topics") or ["~"])[0]

    chats = sorted(by_chat, key=lambda c: (topic_of(c), -len(by_chat[c])))
    per_chat, chars = 30, 400
    while True:
        out = []
        for cid in chats:
            msgs = by_chat[cid]
            p, s = profile.get(str(cid), {}), signals[cid]
            head = f"## {msgs[0]['title']} · chat {cid}"
            if p.get("topics"):
                head += f" · topics: {', '.join(p['topics'])}"
            if s.get("folders"):
                head += f" · folders: {', '.join(s['folders'])}"
            head += f" · {len(msgs)} new · unread in Telegram: {s.get('unread', 0)}"
            if s.get("muted"):
                head += " · muted"
            out.append(head)
            if p.get("about"):
                out.append(f"about: {p['about']}")
            shown = msgs if len(msgs) <= per_chat else msgs[-per_chat:]
            for r in shown:
                text = _clean(r["text"])
                if len(text) > chars:
                    text = text[:chars] + "…"
                when = datetime.fromtimestamp(r["date"]).strftime("%d.%m %H:%M")
                line = f"[id {r['id']} · {when}" + (f" · {r['sender']}" if r["sender"] else "") + "] "
                line += (f"[{r['media']}] " if r["media"] else "") + text
                reach = _reach(r)
                if reach:
                    line += f" ({reach})"
                if (cid, r["id"]) in also:
                    line += f" (also in: {', '.join(also[(cid, r['id'])])})"
                out.append(line)
            if len(msgs) > len(shown):
                out.append(f"…and {len(msgs) - len(shown)} earlier messages not shown")
            out.append("")
        body = "\n".join(out)
        if len(body) <= max_chars or per_chat <= 5:
            break
        per_chat, chars = max(5, per_chat * 2 // 3), max(200, chars - 50)
    start = datetime.fromtimestamp(since).strftime("%Y-%m-%d %H:%M")
    head = (f"Material for the paper: {sum(len(v) for v in by_chat.values())} messages with text in "
            f"{len(by_chat)} chats since {start}. 'unread in Telegram' is how many messages the user "
            "has not opened in that chat: a small number means the user reads the chat, a large one "
            "means they skim or ignore it. 'muted' means notifications are off. Counts in brackets after "
            "a message (views, reactions, comments) are as Telegram showed them when this material was made; "
            "the number of comments says nothing about importance. Read the comments of a post with "
            "read_comments and quote the ones with the most reactions.\n\n")
    return head + body


def _short(n: int) -> str:
    return f"{n / 1000:.1f}k".replace(".0k", "k") if n >= 1000 else str(n)


def _reach(r) -> str:
    """How people responded to a message: views, reactions, comments."""
    bits = []
    if r["views"]:
        bits.append(f"{_short(r['views'])} views")
    if r["reactions"]:
        bits.append(f"{_short(r['reactions'])} reactions")
    if r["replies"]:
        bits.append(f"{_short(r['replies'])} comments")
    return ", ".join(bits)


# ---------- editions ----------

def _url(chat_id: int, username: str | None, msg_id: int) -> str:
    bare, kind = utils.resolve_id(chat_id)
    if kind.__name__ != "PeerChannel":
        return ""
    return f"https://t.me/{username}/{msg_id}" if username else f"https://t.me/c/{bare}/{msg_id}"


def save_edition(title: str, stories: list[dict]) -> tuple[int, list[str]]:
    """Checks and stores an edition. Sources are looked up in the archive: each becomes a link,
    the chat title, the date and an excerpt. Returns the edition id and problems found."""
    if not stories:
        raise ValueError("An edition needs at least one story")
    problems: list[str] = []
    db = archive.connect()
    if db is None:
        raise ValueError("The local archive is off, so sources can't be checked")
    out = []
    try:
        for i, s in enumerate(stories, 1):
            sources = []
            for src in s.get("sources", []):
                for mid in src.get("ids", []):
                    r = db.execute("SELECT m.*, c.title, c.username FROM messages m JOIN chats c ON c.id = m.chat_id "
                                   "WHERE m.chat_id = ? AND m.id = ?", (src["chat_id"], mid)).fetchone()
                    if r is None:
                        problems.append(f"story {i}: message {mid} in chat {src['chat_id']} is not in the archive")
                        continue
                    text = _clean(r["text"])
                    sources.append({
                        "chat_id": r["chat_id"], "id": r["id"], "chat": r["title"], "sender": r["sender"],
                        "date": r["date"], "media": r["media"],
                        "excerpt": text[:400] + ("…" if len(text) > 400 else ""),
                        "url": _url(r["chat_id"], r["username"], r["id"]),
                    })
            takes = []
            for t in s.get("takes", []):
                r = db.execute("SELECT m.date, c.title, c.username FROM messages m JOIN chats c ON c.id = m.chat_id "
                               "WHERE m.chat_id = ? AND m.id = ?", (t["chat_id"], t["id"])).fetchone()
                if r is None:
                    problems.append(f"story {i}: take from message {t['id']} in chat {t['chat_id']} is not in the archive")
                    continue
                takes.append({"chat_id": t["chat_id"], "chat": r["title"], "date": r["date"], "text": t["text"].strip(),
                              "url": _url(t["chat_id"], r["username"], t["id"])})
            quotes = []
            for q in s.get("quotes", []):
                r = db.execute("SELECT k.*, c.title, c.username FROM comments k LEFT JOIN chats c ON c.id = k.chat_id "
                               "WHERE k.chat_id = ? AND k.post_id = ? AND k.id = ?",
                               (q["chat_id"], q["post_id"], q["id"])).fetchone()
                if r is None:
                    problems.append(f"story {i}: comment {q['id']} under post {q['post_id']} in chat {q['chat_id']} "
                                    "was not read with read_comments")
                    continue
                base = _url(r["chat_id"], r["username"], r["post_id"])
                text = _clean(r["text"])
                quotes.append({"chat_id": r["chat_id"], "chat": r["title"], "sender": r["sender"], "date": r["date"],
                               "reactions": r["reactions"], "text": text[:600] + ("…" if len(text) > 600 else ""),
                               "url": f"{base}?comment={r['id']}" if base else ""})
            photo = ""
            if s.get("photo"):
                path = photo_file(s["photo"]["chat_id"], s["photo"]["id"])
                if path.exists():
                    photo = path.name
            size = s.get("size", 1)
            out.append({
                "id": f"s{i}",
                "headline": s["headline"].strip(),
                "summary": (s.get("summary") or "").strip(),
                "theses": [t.strip() for t in s.get("theses", []) if t.strip()],
                "body": (s.get("body") or "").strip(),
                "topic": (s.get("topic") or "").strip(),
                "size": size if size in SIZES else 1,
                "photo": photo,
                "urgent": bool(s.get("urgent")),
                "until": (s.get("until") or "").strip(),
                "sources": sources,
                "takes": takes,
                "discussion": (s.get("discussion") or "").strip(),
                "quotes": quotes,
            })
    finally:
        db.close()
    data = {"title": title.strip(), "created": int(time.time()), "stories": out}
    pdb = connect()
    try:
        cur = pdb.execute("INSERT INTO editions(created, data) VALUES(?, ?)",
                          (data["created"], json.dumps(data, ensure_ascii=False)))
        pdb.commit()
        _drop_old_photos(pdb)
        return cur.lastrowid, problems
    finally:
        pdb.close()


def _drop_old_photos(db: sqlite3.Connection) -> None:
    """Deletes photos that none of the last KEPT_EDITIONS editions show."""
    if not photos_dir().exists():
        return
    used = {s.get("photo") for r in db.execute("SELECT data FROM editions ORDER BY id DESC LIMIT ?", (KEPT_EDITIONS,))
            for s in json.loads(r["data"])["stories"]}
    for f in photos_dir().glob("*.jpg"):
        if f.name not in used:
            f.unlink(missing_ok=True)


def get_edition(edition_id: int | None = None) -> dict | None:
    db = connect()
    try:
        if edition_id:
            row = db.execute("SELECT id, data FROM editions WHERE id = ?", (edition_id,)).fetchone()
        else:
            row = db.execute("SELECT id, data FROM editions ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        data = json.loads(row["data"])
        data["id"] = row["id"]
        for s in data["stories"]:  # without its file a story is shown as plain text
            if s.get("photo") and not (photos_dir() / s["photo"]).exists():
                s["photo"] = ""
        data["others"] = [{"id": r["id"], "created": r["created"]} for r in
                          db.execute("SELECT id, created FROM editions ORDER BY id DESC LIMIT ?", (KEPT_EDITIONS,))]
        return data
    finally:
        db.close()


EVENT_KINDS = {"view", "impression", "open", "close", "sources", "source_click", "heartbeat"}


def log_events(events: list[dict], session: str) -> int:
    rows = []
    now = int(time.time())
    for e in events[:500]:
        if e.get("kind") not in EVENT_KINDS:
            continue
        rows.append((int(e.get("ts") or now), int(e.get("edition") or 0), str(e.get("story") or "")[:20],
                     e["kind"], float(e.get("value") or 0), e.get("chat_id"), session[:40]))
    db = connect()
    try:
        db.executemany("INSERT INTO events VALUES(?,?,?,?,?,?,?)", rows)
        db.commit()
    finally:
        db.close()
    return len(rows)


def reading_stats(edition_id: int) -> list[dict]:
    """Per story of an edition: shown, opened, seconds read, sources clicked."""
    db = connect()
    try:
        return [dict(r) for r in db.execute(
            "SELECT story, SUM(kind='impression') shown, SUM(kind='open') opened, "
            "ROUND(SUM(CASE WHEN kind='close' THEN value ELSE 0 END) / 1000.0) seconds, "
            "SUM(kind='source_click') clicks FROM events WHERE edition = ? AND story != '' "
            "GROUP BY story ORDER BY story", (edition_id,))]
    finally:
        db.close()


# ---------- the page ----------

def app(token: str, touched):
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    from starlette.requests import Request
    from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
    from starlette.routing import Route

    async def page(request: Request):
        if request.query_params.get("t") != token:
            return Response("Open the link that `tg-readonly-mcp paper` printed.", status_code=403)
        touched()
        html = resources.files("tg_readonly_mcp").joinpath("paper.html").read_text(encoding="utf-8")
        return HTMLResponse(html.replace("__TOKEN__", token),
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def edition(request: Request):
        if request.headers.get("x-token") != token:
            return Response(status_code=403)
        touched()
        eid = request.query_params.get("id")
        return JSONResponse(get_edition(int(eid)) if eid and eid.isdigit() else get_edition())

    async def events(request: Request):
        # sendBeacon can't set headers, so the token also comes as a query parameter
        if token not in (request.headers.get("x-token"), request.query_params.get("t")):
            return Response(status_code=403)
        touched()
        body = json.loads(await request.body() or b"{}")
        return JSONResponse({"logged": log_events(body.get("events", []), str(body.get("session", "")))})

    async def photo(request: Request):
        # <img> can't set headers, so the token comes as a query parameter
        if request.query_params.get("t") != token:
            return Response(status_code=403)
        name = request.path_params["name"]
        path = photos_dir() / name
        if not PHOTO_NAME.fullmatch(name) or not path.exists():
            return Response(status_code=404)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    return Starlette(routes=[
        Route("/", page),
        Route("/api/edition", edition),
        Route("/api/events", events, methods=["POST"]),
        Route("/api/photo/{name}", photo),
    ], middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])])


def _port_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


async def serve(open_browser: bool = True, port: int | None = None, idle_minutes: int = 30) -> None:
    """Serves the paper until it has been idle for `idle_minutes` or Ctrl+C."""
    import uvicorn

    token = page_token()
    port = port or DEFAULT_PORT
    url = f"http://127.0.0.1:{port}/?t={token}"
    if not _port_free(port):  # already running: just open it
        print(f"The paper is already open at {url}")
        if open_browser:
            webbrowser.open(url)
        return
    last = [time.time()]
    server = uvicorn.Server(uvicorn.Config(app(token, lambda: last.__setitem__(0, time.time())),
                                           host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    print(f"The paper is open at {url}")
    print(f"It closes after {idle_minutes} minutes without reading, or press Ctrl+C.", flush=True)
    if open_browser:
        webbrowser.open(url)
    while not task.done() and time.time() - last[0] < idle_minutes * 60:
        await asyncio.sleep(5)
    server.should_exit = True
    await task
