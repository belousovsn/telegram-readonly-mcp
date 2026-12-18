"""MCP server: search and read Telegram groups and channels, read-only.

Private chats, bots, Saved Messages and everything in the blacklist are invisible.
"""

from __future__ import annotations

import asyncio
import functools
import re
import time
from datetime import datetime, timedelta, timezone

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image
from mcp.types import ToolAnnotations
from telethon import errors, utils
from telethon.tl.functions.messages import SearchGlobalRequest
from telethon.tl.types import (
    Channel,
    InputMessagesFilterEmpty,
    InputPeerEmpty,
    MessageMediaDocument,
    MessageMediaPhoto,
)

from .core import (
    BlockedRequestError,
    Guard,
    NotConfiguredError,
    chat_kind,
    downloads_dir,
    load_session,
    make_client,
)

mcp = MCPServer(
    "telegram-readonly",
    instructions=(
        "Search and read messages in the user's Telegram groups and channels. Read-only. "
        "Private chats, bots and Saved Messages are not available."
    ),
)
RO = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

DIALOGS_TTL = 600
_lock = asyncio.Lock()
_client = None
_guard: Guard | None = None
_dialogs: list = []
_dialogs_at = 0.0

SETUP_HINT = "Run `tg-readonly-mcp setup` in a terminal to connect Telegram."


async def ready():
    global _client, _guard
    async with _lock:
        if _client is None:
            session = load_session()
            if not session:
                raise RuntimeError(f"Not signed in to Telegram. {SETUP_HINT}")
            client = make_client(session)
            await client.connect()
            if not await client.is_user_authorized():
                await client.disconnect()
                raise RuntimeError(f"The Telegram session was ended or expired. {SETUP_HINT}")
            _client, _guard = client, Guard(client)
        await _guard.refresh()
    return _client, _guard


async def dialogs(force: bool = False) -> list:
    """Groups and channels from the dialog list, archive included. The blacklist is not applied here."""
    global _dialogs, _dialogs_at
    client, _ = await ready()
    if force or not _dialogs or time.time() - _dialogs_at > DIALOGS_TTL:
        _dialogs = [d async for d in client.iter_dialogs() if chat_kind(d.entity)]
        _dialogs_at = time.time()
    return _dialogs


def notes(guard: Guard) -> str:
    return "".join(f"Warning: {w}\n" for w in guard.warnings)


async def resolve(chat: str):
    """Finds a chat among your own dialogs by @username, t.me link, id or title."""
    _, guard = await ready()
    q = chat.strip()
    low = q.lower()
    uname = low.split("t.me/")[-1].split("/")[0].lstrip("@") if ("t.me/" in low or low.startswith("@")) else None
    cid = None
    if "t.me/c/" in low:
        uname, cid = None, int(low.split("t.me/c/")[1].split("/")[0])
    elif q.lstrip("-").isdigit():
        cid = int(q)
    for force in (False, True):
        ds = [d for d in await dialogs(force=force) if guard.allowed(d.entity)]
        for d in ds:
            e = d.entity
            if uname and (getattr(e, "username", "") or "").lower() == uname:
                return e
            if cid is not None and cid in (e.id, utils.get_peer_id(e)):
                return e
        if uname is None and cid is None:
            exact = [d.entity for d in ds if d.name.lower() == low]
            if len(exact) == 1:
                return exact[0]
            part = [d.entity for d in ds if low in d.name.lower()]
            if len(part) == 1:
                return part[0]
            if len(part) > 1:
                names = "; ".join(f"{utils.get_display_name(e)} (id {utils.get_peer_id(e)})" for e in part[:15])
                raise ValueError(f"Several chats match '{chat}', be more specific: {names}")
    raise ValueError(f"Chat '{chat}' is not among the available groups and channels")


def link(chat, msg_id: int) -> str:
    if isinstance(chat, Channel):
        return f"https://t.me/{chat.username}/{msg_id}" if chat.username else f"https://t.me/c/{chat.id}/{msg_id}"
    return ""


def size_text(n: int | None) -> str:
    if not n:
        return ""
    return f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


def duration_text(seconds) -> str:
    if not seconds:
        return ""
    s = int(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def media_kind(m) -> str:
    """What is attached, in a few words: 'voice 0:42', 'video 1:15, 12.3 MB', 'file report.pdf, 1.2 MB'."""
    media = m.media
    if isinstance(media, MessageMediaPhoto):
        return "photo" if media.photo else "photo (expired)"
    if not isinstance(media, MessageMediaDocument):
        return type(media).__name__.removeprefix("MessageMedia").lower()
    f = m.file
    if f is None:
        return "file (expired)"
    dur, size = duration_text(f.duration), size_text(f.size)
    if m.voice:
        parts = ["voice", dur]
    elif m.video_note:
        parts = ["round video", dur]
    elif m.sticker:
        parts = ["sticker", f.emoji or ""]
    elif m.gif:
        parts = ["gif"]
    elif m.video:
        parts = ["video", dur + (f", {size}" if size else "")]
    elif m.audio:
        title = " – ".join(x for x in (f.performer, f.title) if x)
        parts = ["audio", title or (f.name or ""), dur]
    else:
        parts = ["file", (f.name or f.mime_type or "") + (f", {size}" if size else "")]
    return " ".join(p for p in parts if p)


def media_label(m) -> str:
    if getattr(m, "action", None):
        return "[service message] "
    if not getattr(m, "media", None):
        return ""
    return f"[{media_kind(m)}] "


def fmt(m, chat, sender=None, max_len: int = 2000) -> str:
    when = m.date.astimezone().strftime("%Y-%m-%d %H:%M")
    who = ""
    if sender is not None and utils.get_peer_id(sender) != utils.get_peer_id(chat):
        who = f" · {utils.get_display_name(sender)}"
    elif getattr(m, "post_author", None):
        who = f" · {m.post_author}"
    text = (getattr(m, "message", None) or "").strip()
    if len(text) > max_len:
        text = text[:max_len] + " …[truncated]"
    url = link(chat, m.id)
    head = f"[{when}] {utils.get_display_name(chat)}{who} · id {m.id}" + (f" · {url}" if url else "")
    return f"{head}\n{media_label(m)}{text}"


async def global_search(query: str, since, limit: int) -> list[tuple]:
    client, guard = await ready()
    found = []
    # Two separate requests, groups only and channels only: private chats are never even requested.
    for scope in ("groups_only", "broadcasts_only"):
        offset_rate, offset_peer, offset_id, got = 0, InputPeerEmpty(), 0, 0
        for _ in range(5):
            res = await client(SearchGlobalRequest(
                q=query, filter=InputMessagesFilterEmpty(), min_date=since, max_date=None,
                offset_rate=offset_rate, offset_peer=offset_peer, offset_id=offset_id,
                limit=50, **{scope: True},
            ))
            if not res.messages:
                break
            ents = {utils.get_peer_id(e): e for e in [*res.chats, *res.users]}
            for m in res.messages:
                chat = ents.get(utils.get_peer_id(m.peer_id))
                if not guard.allowed(chat):
                    continue
                sender = ents.get(utils.get_peer_id(m.from_id)) if m.from_id else None
                found.append((m, chat, sender))
                got += 1
            next_rate = getattr(res, "next_rate", None)
            if got >= limit or next_rate is None or len(res.messages) < 50:
                break
            last = res.messages[-1]
            offset_rate, offset_id = next_rate, last.id
            offset_peer = utils.get_input_peer(ents[utils.get_peer_id(last.peer_id)])
    found.sort(key=lambda t: t[0].date, reverse=True)
    return found[:limit]


def flood(e: errors.FloodWaitError) -> str:
    return f"Telegram asks to wait {e.seconds} s before the next request (FLOOD_WAIT). Try again later."


def expected_errors(fn):
    """Passes known failures to the AI as readable messages. Without this the SDK shows only
    'Error executing tool', and the AI can't tell the user to run setup."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except (NotConfiguredError, BlockedRequestError, ValueError, RuntimeError, errors.RPCError) as e:
            raise ToolError(str(e)) from e
    return wrapper


@mcp.tool(annotations=RO)
@expected_errors
async def list_chats(query: str = "", limit: int = 100) -> str:
    """List the groups and channels available for search. query: part of a title or @username."""
    try:
        _, guard = await ready()
        low = query.lower().lstrip("@")
        rows = []
        for d in await dialogs():
            e = d.entity
            if not guard.allowed(e):
                continue
            uname = getattr(e, "username", None)
            if low and low not in d.name.lower() and low not in (uname or "").lower():
                continue
            rows.append(
                f"{d.name} · {chat_kind(e)} · id {utils.get_peer_id(e)}"
                + (f" · @{uname}" if uname else "")
                + (f" · {d.unread_count} unread" if d.unread_count else "")
            )
        return notes(guard) + f"Found: {len(rows)}\n" + ("\n".join(rows[:limit]) or "Nothing found")
    except errors.FloodWaitError as e:
        return flood(e)


@mcp.tool(annotations=RO)
@expected_errors
async def search_messages(query: str, chat: str = "", days: int = 0, limit: int = 30) -> str:
    """Search messages by keywords.

    query: words to search for. Telegram matches whole words and word prefixes, with no
    stemming or synonyms; if results are poor, try another word form or a synonym.
    chat: optional title, @username, t.me link or id. Empty means all groups and channels.
    days: only the last N days; 0 means no limit.
    limit: maximum number of messages, up to 100.
    """
    try:
        client, guard = await ready()
        limit = max(1, min(limit, 100))
        since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
        if chat:
            entity = await resolve(chat)
            rows = []
            async for m in client.iter_messages(entity, search=query, limit=limit):
                if since and m.date < since:
                    break
                rows.append(fmt(m, entity, m.sender))
        else:
            rows = [fmt(m, c, s) for m, c, s in await global_search(query, since, limit)]
        return notes(guard) + (f"Found: {len(rows)}\n\n" + "\n\n".join(rows) if rows else "Nothing found")
    except errors.FloodWaitError as e:
        return flood(e)


@mcp.tool(annotations=RO)
@expected_errors
async def read_chat(chat: str, limit: int = 40, around_message_id: int = 0, before_message_id: int = 0) -> str:
    """Read messages of one group or channel in chronological order. Does not mark anything as read.

    chat: title, @username, t.me link or id.
    around_message_id: show the context around this message (for example one found by search).
    before_message_id: page back through history from this message. Neither = the latest messages.
    limit: maximum number of messages, up to 200.
    """
    try:
        client, guard = await ready()
        entity = await resolve(chat)
        limit = max(1, min(limit, 200))
        if around_message_id:
            half = limit // 2
            ids = list(range(max(1, around_message_id - half), around_message_id + half + 1))
            msgs = [m for m in await client.get_messages(entity, ids=ids) if m]
        else:
            msgs = [m async for m in client.iter_messages(entity, limit=limit, offset_id=before_message_id)]
        msgs.sort(key=lambda m: m.id)
        return notes(guard) + ("\n\n".join(fmt(m, entity, m.sender, max_len=4000) for m in msgs) or "No messages")
    except errors.FloodWaitError as e:
        return flood(e)


IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
IMAGE_MAX = 5 * 1024 * 1024  # larger images are saved but not shown to the AI


def safe_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")[:80]


@mcp.tool(annotations=RO)
@expected_errors
async def download_media(chat: str, message_id: int, max_mb: int = 50) -> list[str | Image]:
    """Download the photo, video, voice message, audio or file attached to one message.

    Saves the file to the user's Downloads folder and returns its path. Photos and image
    files are also returned as an image you can look at; for a video you get its preview frame.
    Voice messages, audio and video can't be listened to or watched here, only saved.
    chat: title, @username, t.me link or id.
    message_id: id of the message, as shown by search_messages or read_chat. In an album
    every photo is a separate message with its own id.
    max_mb: refuse files larger than this many megabytes, up to 2000.
    """
    try:
        client, guard = await ready()
        entity = await resolve(chat)
        m = await client.get_messages(entity, ids=message_id)
        if not m:
            raise ValueError(f"Message {message_id} not found in this chat")
        if not isinstance(m.media, (MessageMediaPhoto, MessageMediaDocument)) or m.file is None:
            what = media_kind(m) if m.media else "text only"
            raise ValueError(f"Message {message_id} has no file to download ({what})")
        f = m.file
        limit_mb = max(1, min(max_mb, 2000))
        if f.size and f.size > limit_mb * 1024 * 1024:
            raise ValueError(
                f"The file is {size_text(f.size)}, more than max_mb={limit_mb}. "
                "Call again with a larger max_mb if the user wants it."
            )
        folder = downloads_dir() / (safe_name(utils.get_display_name(entity)) or str(utils.get_peer_id(entity)))
        folder.mkdir(parents=True, exist_ok=True)
        ext = ".ogg" if m.voice else (f.ext or utils.get_extension(m.media) or "")
        name = safe_name(f.name or "")
        path = folder / (f"{message_id} {name}" if name else f"{message_id}{ext}")
        if not (path.exists() and (not f.size or path.stat().st_size == f.size)):
            path.unlink(missing_ok=True)
            saved = await client.download_media(m, file=str(path))
            if not saved:
                raise ValueError(f"Telegram returned no file for message {message_id}")
        size = path.stat().st_size
        out: list[str | Image] = [
            notes(guard) + f"{media_label(m)}saved to {path} ({size_text(size)})\n" + fmt(m, entity, m.sender)
        ]
        mime = "image/jpeg" if isinstance(m.media, MessageMediaPhoto) else (f.mime_type or "")
        if mime in IMAGE_TYPES and size <= IMAGE_MAX:
            out.append(Image(path=path, format=mime.removeprefix("image/")))
        elif m.video or m.video_note or m.gif:
            try:
                thumb = await client.download_media(m, file=bytes, thumb=-1)
            except Exception:
                thumb = None
            if thumb:
                out.append(Image(data=thumb, format="jpeg"))
        return out
    except errors.FloodWaitError as e:
        return [flood(e)]


def run():
    mcp.run()
