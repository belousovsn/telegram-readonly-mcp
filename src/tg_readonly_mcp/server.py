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
from pydantic import BaseModel, Field
from telethon import errors, utils
from telethon.tl.functions.messages import SearchGlobalRequest
from telethon.tl.types import (
    Channel,
    InputMessagesFilterEmpty,
    InputPeerEmpty,
    MessageMediaDocument,
    MessageMediaPhoto,
)

from . import archive, paper
from .core import (
    BlockedRequestError,
    Guard,
    NotConfiguredError,
    chat_kind,
    downloads_dir,
    fetch_folders,
    folder_matches,
    folder_title,
    load_profile,
    load_session,
    make_client,
    save_profile,
)

mcp = MCPServer(
    "telegram-readonly",
    instructions=(
        "Search and read messages in the user's Telegram groups and channels. Read-only. "
        "Private chats, bots and Saved Messages are not available. "
        "When a request is about a subject rather than a named chat, call list_chats first: it shows "
        "the user's Telegram folders and the topics of each chat, so you can search only the chats "
        "that fit (folder, topic or chats in search_messages) instead of all of them. "
        "The set of chats is read from Telegram live: chats the user joined appear within two "
        "minutes, left ones disappear. If list_chats shows chats without a topic, offer to suggest "
        "topics for them and save the ones the user accepts with save_chat_profiles."
    ),
)
RO = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
LOCAL_WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)

DIALOGS_TTL = 120     # joined and left chats show up within this many seconds
FOLDERS_TTL = 300
ARCHIVE_CHECK = 300   # how often a search first pulls new messages into the archive
ARCHIVE_BUDGET = 40   # seconds a search may spend on that before it searches what is there
MAX_SCOPE = 40        # chats searched one by one through Telegram when there is no archive
_lock = asyncio.Lock()
_archive_lock = asyncio.Lock()
_archive_checked = 0.0
_folders: list = []
_folders_at = 0.0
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


async def folders() -> list:
    """The user's Telegram folders. Blacklisted chats are filtered out later, per chat."""
    global _folders, _folders_at
    client, _ = await ready()
    if not _folders_at or time.time() - _folders_at > FOLDERS_TTL:
        _folders, _folders_at = await fetch_folders(client), time.time()
    return _folders


def chat_folders(entity, fs: list) -> list[str]:
    return [folder_title(f) for f in fs if folder_matches(f, entity)]


def pick_folder(name: str, fs: list):
    low = name.strip().lower()
    exact = [f for f in fs if folder_title(f).lower() == low]
    part = [f for f in fs if low in folder_title(f).lower()]
    found = exact or part
    if len(found) == 1:
        return found[0]
    names = ", ".join(folder_title(f) for f in (found or fs)) or "none"
    raise ValueError(f"{'Several folders match' if found else 'No folder'} '{name}'. Folders: {names}")


async def current_chats() -> dict[int, object]:
    """Groups and channels the user is in right now and the AI may see, by marked id."""
    _, guard = await ready()
    return {utils.get_peer_id(d.entity): d for d in await dialogs() if guard.allowed(d.entity)}


def topic_chat_ids(topic: str, profile: dict, current: dict) -> set[int]:
    """Chats with this topic among the current ones. Chats the user left keep their topics in the
    profile and get them back on rejoining, but are not searched."""
    low = topic.strip().lower()
    ids = {int(cid) for cid, p in profile.items() if any(low == t.lower() for t in p.get("topics", []))}
    ids &= current.keys()
    if not ids:
        topics = sorted({t for cid, p in profile.items() if int(cid) in current for t in p.get("topics", [])})
        raise ValueError(f"No chats with topic '{topic}'. Topics: {', '.join(topics) or 'none yet'}")
    return ids


def without_topic(profile: dict, current: dict) -> list[str]:
    """Current chats missing from the profile. A chat saved with no topics but with a description
    was looked at on purpose and does not count."""
    return [d.name for cid, d in current.items() if str(cid) not in profile]


async def scope(chats: list[str], folder: str, topic: str) -> tuple[list | None, str]:
    """The chats a search is limited to (None for all groups and channels) and a note for the AI."""
    if not (chats or folder or topic):
        return None, ""
    picked = {utils.get_peer_id(e): e for e in [await resolve(c) for c in chats]}
    note = ""
    if folder or topic:
        current = await current_chats()
        ds = [d.entity for d in current.values()]
        if folder:
            f = pick_folder(folder, await folders())
            ds = [e for e in ds if folder_matches(f, e)]
        if topic:
            profile = load_profile()
            ids = topic_chat_ids(topic, profile, current)
            ds = [e for e in ds if utils.get_peer_id(e) in ids]
            missing = without_topic(profile, current)
            if missing:
                note = (f"Note: {len(missing)} chats have no topic yet and were not searched by topic "
                        f"(e.g. {', '.join(missing[:5])}). Suggest topics for them to the user.\n")
        picked.update({utils.get_peer_id(e): e for e in ds})
    if not picked:
        raise ValueError("No available chats match these folder and topic filters")
    return list(picked.values()), note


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


@mcp.tool(annotations=RO, structured_output=False)
@expected_errors
async def list_chats(query: str = "", folder: str = "", topic: str = "", limit: int = 200) -> str:
    """List the groups and channels available for search, with their Telegram folders and topics.

    Without filters it starts with a summary: all folders, all topics and the local archive.
    query: part of a title or @username. folder: a Telegram folder title. topic: a topic from the
    chat profile (see save_chat_profiles).
    """
    try:
        _, guard = await ready()
        fs, profile, current = await folders(), load_profile(), await current_chats()
        low = query.lower().lstrip("@")
        f = pick_folder(folder, fs) if folder else None
        ids = topic_chat_ids(topic, profile, current) if topic else None
        rows, counts, topics = [], {}, {}
        for cid, d in current.items():
            e = d.entity
            in_folders = chat_folders(e, fs)
            p = profile.get(str(cid), {})
            for name in in_folders:
                counts[name] = counts.get(name, 0) + 1
            for t in p.get("topics", []):
                topics[t] = topics.get(t, 0) + 1
            uname = getattr(e, "username", None)
            if low and low not in d.name.lower() and low not in (uname or "").lower():
                continue
            if (f and not folder_matches(f, e)) or (ids is not None and cid not in ids):
                continue
            rows.append(
                f"{d.name} · {chat_kind(e)} · id {cid}"
                + (f" · @{uname}" if uname else "")
                + (f" · {d.unread_count} unread" if d.unread_count else "")
                + (f" · folders: {', '.join(in_folders)}" if in_folders else "")
                + (f" · topics: {', '.join(p['topics'])}" if p.get("topics") else "")
                + (f"\n    {p['about']}" if p.get("about") else "")
            )
        head = ""
        if not (query or folder or topic):
            head += "Folders: " + (", ".join(f"{n} ({c})" for n, c in counts.items()) or "none") + "\n"
            head += "Topics: " + (", ".join(f"{n} ({c})" for n, c in sorted(topics.items())) or
                                  "none yet, see save_chat_profiles") + "\n"
            missing = without_topic(profile, current)
            if profile and missing:
                head += (f"Without topic ({len(missing)}, e.g. joined after the profile was made): "
                         f"{', '.join(missing[:20])}{' …' if len(missing) > 20 else ''}\n")
            gone = [p.get("title", cid) for cid, p in profile.items() if int(cid) not in current]
            if gone:
                head += (f"Left or hidden ({len(gone)}): their topics are kept and come back on rejoining: "
                         f"{', '.join(gone[:10])}{' …' if len(gone) > 10 else ''}\n")
            head += archive_summary() + "\n"
        return notes(guard) + head + f"Chats: {len(rows)}\n" + ("\n".join(rows[:limit]) or "Nothing found")
    except errors.FloodWaitError as e:
        return flood(e)


class ChatProfile(BaseModel):
    chat: str = Field(description="title, @username, t.me link or id")
    topics: list[str] = Field(description="1-3 short topics, e.g. 'running', 'Yerevan housing'; empty clears")
    about: str = Field("", description="one line: what this chat is about and what is posted there")


@mcp.tool(annotations=LOCAL_WRITE, structured_output=False)
@expected_errors
async def save_chat_profiles(profiles: list[ChatProfile]) -> str:
    """Save topics and a one-line description for chats, so later searches can target the right chats.

    Writes only the local file profile.json, nothing goes to Telegram. To build a profile: look at
    list_chats and the recent messages of each chat (read_chat), suggest topics to the user, and save
    what the user agrees with. Reuse existing topic names, keep the list short, 10-20 topics in all.
    Saving a chat replaces its previous topics and description. A chat that fits no topic (a test
    chat, a bot log) is saved with empty topics and a description, so it is no longer reported as
    a chat without a topic. Empty topics and an empty description remove the chat from the profile.
    """
    profile = load_profile()
    saved = []
    for p in profiles:
        e = await resolve(p.chat)
        cid = str(utils.get_peer_id(e))
        topics = [t.strip() for t in p.topics if t.strip()]
        if topics or p.about.strip():
            profile[cid] = {"title": utils.get_display_name(e), "topics": topics, "about": p.about.strip()}
        else:
            profile.pop(cid, None)
        saved.append(utils.get_display_name(e))
    save_profile(profile)
    return f"Saved {len(saved)}: " + ", ".join(saved)


def archive_summary() -> str:
    db = archive.connect()
    if db is None:
        return "Archive: off (search goes to Telegram; `tg-readonly-mcp archive --days 30` turns it on)"
    try:
        n, since = archive.coverage(db)
        when = datetime.fromtimestamp(since).strftime("%Y-%m-%d") if since else "-"
        return f"Archive: {n} messages since {when}, kept {archive.get_days(db)} days"
    finally:
        db.close()


async def update_archive() -> str:
    """Pulls new messages into the archive, at most every ARCHIVE_CHECK seconds. Returns a note or ''."""
    global _archive_checked
    db = archive.connect()
    if db is None:
        return ""
    days = archive.get_days(db)
    db.close()
    async with _archive_lock:
        current = await current_chats()
        db = archive.connect()
        try:
            changed = archive.chat_ids(db) != set(current)  # joined, left, hidden or shown again
        finally:
            db.close()
        if not changed and time.time() - _archive_checked < ARCHIVE_CHECK:
            return ""
        client, guard = await ready()
        ds = await dialogs(force=not changed)
        res = await archive.sync(client, ds, guard.allowed, days, media_kind,
                                 deadline=time.time() + ARCHIVE_BUDGET)
        if res.unfinished:
            return (f"Note: the archive is still catching up, {len(res.unfinished)} chats not updated yet; "
                    "search again later for the newest messages.\n")
        _archive_checked = time.time()
    return ""


def fmt_row(r) -> str:
    when = datetime.fromtimestamp(r["date"]).strftime("%Y-%m-%d %H:%M")
    cid, (bare, kind) = r["chat_id"], utils.resolve_id(r["chat_id"])
    url = ""
    if kind.__name__ == "PeerChannel":
        url = f"https://t.me/{r['username']}/{r['id']}" if r["username"] else f"https://t.me/c/{bare}/{r['id']}"
    head = (f"[{when}] {r['title']}" + (f" · {r['sender']}" if r["sender"] else "") + f" · id {r['id']}"
            + (f" · {url}" if url else f" · chat {cid}"))
    text = r["text"] or ""
    if len(text) > 2000:
        text = text[:2000] + " …[truncated]"
    return f"{head}\n" + (f"[{r['media']}] " if r["media"] else "") + text


@mcp.tool(annotations=RO, structured_output=False)
@expected_errors
async def search_messages(query: str, chats: list[str] | None = None, folder: str = "", topic: str = "",
                          days: int = 0, limit: int = 30, source: str = "auto") -> str:
    """Search messages by keywords, in all groups and channels or only in some of them.

    query: words to search for; all words must occur. Separate alternatives with OR in capitals,
    e.g. "rent OR lease". In the local archive words match in any grammatical form; in Telegram
    only whole words and word beginnings match, so try other forms if results are poor.
    chats: titles, @usernames, t.me links or ids of chats to search.
    folder: a Telegram folder title; topic: a topic from list_chats. Both narrow the search to
    matching chats; chats adds to them. None of the three means all groups and channels.
    days: only the last N days; 0 means no limit.
    limit: maximum number of messages, up to 100.
    source: "auto" uses the local archive when it is on, "telegram" asks Telegram directly
    (for messages older than the archive keeps).
    """
    try:
        client, guard = await ready()
        limit = max(1, min(limit, 100))
        since = datetime.now(timezone.utc) - timedelta(days=days) if days else None
        targets, note = await scope(chats or [], folder, topic)
        if source != "telegram" and archive.archive_file().exists():
            note += await update_archive()
            allowed = {utils.get_peer_id(d.entity) for d in await dialogs() if guard.allowed(d.entity)}
            ids = allowed if targets is None else allowed & {utils.get_peer_id(e) for e in targets}
            db = archive.connect()
            try:
                found = archive.search(db, query, ids, int(since.timestamp()) if since else None, limit)
                n, start = archive.coverage(db)
            finally:
                db.close()
            when = datetime.fromtimestamp(start).strftime("%Y-%m-%d") if start else "-"
            head = f"Source: local archive, messages since {when}. Older ones: source=\"telegram\".\n"
            rows = [fmt_row(r) for r in found]
        else:
            head = ""
            if targets is None:
                rows = [fmt(m, c, s) for m, c, s in await global_search(query, since, limit)]
            else:
                if len(targets) > MAX_SCOPE:
                    raise ValueError(f"{len(targets)} chats match; narrow down to {MAX_SCOPE} or fewer, "
                                     "or turn on the local archive")
                found = []
                for e in targets:
                    async for m in client.iter_messages(e, search=query, limit=limit):
                        if since and m.date < since:
                            break
                        found.append((m, e))
                found.sort(key=lambda t: t[0].date, reverse=True)
                rows = [fmt(m, e, m.sender) for m, e in found[:limit]]
        body = f"Found: {len(rows)}\n\n" + "\n\n".join(rows) if rows else "Nothing found"
        return notes(guard) + note + head + body
    except errors.FloodWaitError as e:
        return flood(e)


@mcp.tool(annotations=RO, structured_output=False)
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


@mcp.tool(annotations=RO, structured_output=False)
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


async def chat_signals() -> dict[int, dict]:
    """What the user's own behaviour in Telegram says about each visible chat."""
    current, fs = await current_chats(), await folders()
    now = datetime.now(timezone.utc)
    out = {}
    for cid, d in current.items():
        until = getattr(getattr(d.dialog, "notify_settings", None), "mute_until", None)
        if isinstance(until, int):
            until = datetime.fromtimestamp(until, timezone.utc)
        out[cid] = {"unread": d.unread_count, "muted": bool(until and until > now),
                    "folders": chat_folders(d.entity, fs)}
    return out


async def refresh_counts(hours: int, budget: float = 60) -> None:
    """Takes fresh views, reactions and comment counts of the last channel posts from Telegram:
    the archive got them when a post was new, before anyone reacted. Only channels: in groups
    the counts say little, and each chat costs a request that Telegram rate-limits."""
    client, _ = await ready()
    current = await current_chats()
    db = archive.connect()
    if db is None:
        return
    deadline = time.time() + budget
    try:
        by_chat: dict[int, list[int]] = {}
        for cid, mid in db.execute("SELECT chat_id, id FROM messages WHERE date >= ? AND text != ''",
                                   (int(time.time()) - hours * 3600,)):
            by_chat.setdefault(cid, []).append(mid)
        for cid, ids in by_chat.items():
            e = current[cid].entity if cid in current else None
            if not (isinstance(e, Channel) and e.broadcast):
                continue
            if time.time() > deadline:
                return
            msgs = await client.get_messages(e, ids=sorted(ids)[-30:])  # as many as the material shows
            archive.set_counts(db, cid, [(m.id, *archive.counts(m)) for m in msgs if m])
    finally:
        db.close()


@mcp.tool(annotations=RO, structured_output=False)
@expected_errors
async def read_comments(chat: str, message_id: int, limit: int = 40) -> str:
    """Read the comments under a channel post, the ones with the most reactions first.

    chat: the channel: title, @username, t.me link or id. message_id: the post.
    limit: how many comments to show, up to 150. Up to 300 newest comments are read and sorted.
    The comments are kept in the local archive, so save_edition can quote them.
    """
    try:
        client, guard = await ready()
        entity = await resolve(chat)
        if not (isinstance(entity, Channel) and entity.broadcast):
            raise ValueError("Comments are only under channel posts. In a group, read the replies with "
                             "read_chat around_message_id.")
        post = await client.get_messages(entity, ids=message_id)
        if not post:
            raise ValueError(f"Post {message_id} not found in this channel")
        if not (post.replies and post.replies.comments):
            raise ValueError(f"Post {message_id} has no comments: the channel has no discussion group")
        rows = []
        async for m in client.iter_messages(entity, reply_to=message_id, limit=300):
            if getattr(m, "action", None):
                continue
            text = (m.message or "").strip() or (f"[{media_kind(m)}]" if m.media else "")
            if text:
                sender = utils.get_display_name(m.sender) if m.sender else None
                rows.append((m.id, int(m.date.timestamp()), sender, text, archive.reaction_count(m)))
        db = archive.connect()
        if db is not None:
            try:
                archive.save_comments(db, utils.get_peer_id(entity), message_id, rows)
            finally:
                db.close()
        total = post.replies.replies
        top = sorted(rows, key=lambda r: (-r[4], r[1]))[:max(1, min(limit, 150))]
        head = (f"{total} comments under post {message_id} of {utils.get_display_name(entity)} "
                f"(chat id {utils.get_peer_id(entity)}). Read {len(rows)} newest, shown by reactions:\n"
                f"Post: {(post.message or '')[:300]}\n\n")
        lines = [f"[comment {mid} · {re_} reactions · {datetime.fromtimestamp(d).strftime('%d.%m %H:%M')}"
                 + (f" · {s}" if s else "") + f"] {t[:500]}" for mid, d, s, t, re_ in top]
        return notes(guard) + head + ("\n".join(lines) or "No comments")
    except errors.FloodWaitError as e:
        return flood(e)


@mcp.tool(annotations=RO, structured_output=False)
@expected_errors
async def paper_material(hours: int = 24) -> str:
    """Raw material for the morning paper: the last messages from the local archive, by chat.

    Then write the edition and pass it to save_edition. How to write it:
    - Group messages into 8-20 stories by subject, across chats: the same news in three channels
      is one story. Leave out what is noise for this user (ads, greetings, chatter).
    - size 3 for the 1-3 stories the user most likely cares about, 2 for notable ones, 1 for the
      rest. Judge by the signals: a chat with few unread messages is one the user reads; muted
      chats and chats with thousands unread matter less. If the user lets you read their own notes,
      use what they say the user is busy with.
    - headline: short and concrete, like a newspaper ("Hobby Games привезли «Манчкина»").
      summary: one or two sentences for the tile. theses: 2-6 short facts with names, dates and
      numbers. body: a paragraph instead of theses when one source tells the whole story.
    - urgent: true when the user has to act soon (sign-up with few places, a sale ending, an event
      tomorrow); until: the date it stops mattering, e.g. "21.12".
    - sources: every story lists the messages it is based on, as chat id and message ids.
    - takes: when channels see the same news differently, one sentence per channel on how it sees
      it, with the chat id and id of its post. Only where the views really differ.
    - Comments: the number of comments says nothing about how important a story is, so never
      size or pick a story by it. What matters are the comments with the most reactions, whether a
      post has 10 comments or 1000. For a story worth it, call read_comments for its main channel
      post and put the 1-3 comments with the most reactions in quotes (chat_id, post_id and id from
      read_comments); skip those that are only a sticker, a photo or a video. discussion: one
      sentence on what those top comments say, if it adds something. Never quote a comment you
      have not read there.
    - photo: the page puts the headline of a size 2 or 3 story on a photo. Collect the messages
      marked [photo] among the sources of these stories, look at them all in one call of
      paper_photos and choose at most one per story. It has to show what the headline is about.
      Leave photo out when it shows something else from the same channel, or has text, a logo
      card, a chart or a screenshot on it: the headline would lie on top of that. A story
      without a photo is fine, most have none.
    - Write in the user's language. Calm tone, no advice on what the user should do.
    hours: how far back to look; 24 for a daily edition.
    """
    try:
        await update_archive()
        await refresh_counts(max(1, min(hours, 24 * 7)))
        return paper.material(await chat_signals(), load_profile(), max(1, min(hours, 24 * 7)))
    except errors.FloodWaitError as e:
        return flood(e)


class PaperSource(BaseModel):
    chat_id: int = Field(description="chat id as in paper_material")
    ids: list[int] = Field(description="message ids from that chat")


PREVIEW_SIDE = 800    # longest side of a photo shown to the AI
PAGE_SIDE = 1280      # and of one saved for the page
MAX_PREVIEWS = 30


async def photo_bytes(client, m, max_side: int) -> bytes | None:
    """The photo of a message in the largest size Telegram has up to max_side, as JPEG."""
    if not isinstance(m.media, MessageMediaPhoto) or not getattr(m.media.photo, "sizes", None):
        return None
    sizes = [s for s in m.media.photo.sizes if getattr(s, "w", 0) and getattr(s, "h", 0)]
    if not sizes:
        return None
    fit = [s for s in sizes if max(s.w, s.h) <= max_side]
    best = max(fit, key=lambda s: s.w * s.h) if fit else min(sizes, key=lambda s: s.w * s.h)
    return await client.download_media(m, file=bytes, thumb=best.type)


@mcp.tool(annotations=RO, structured_output=False)
@expected_errors
async def paper_photos(photos: list[PaperSource]) -> list[str | Image]:
    """Look at photos from messages to choose the ones for the morning paper. Saves nothing.

    photos: chat ids and ids of messages marked [photo] in paper_material, up to 30 in one call.
    Each photo comes after a line with its chat id and message id. Pass the chosen one as photo
    of the story in save_edition. How to choose is described in paper_material.
    """
    client, _ = await ready()
    out: list[str | Image] = []
    left = MAX_PREVIEWS
    for src in photos:
        ids = src.ids[:left]
        if len(ids) < len(src.ids):
            out.append(f"chat {src.chat_id}: {len(src.ids) - len(ids)} photos not shown, "
                       f"{MAX_PREVIEWS} is the limit of one call")
        if not ids:
            continue
        left -= len(ids)
        try:
            msgs = await client.get_messages(await resolve(str(src.chat_id)), ids=ids)
            for mid, m in zip(ids, msgs):
                data = await photo_bytes(client, m, PREVIEW_SIDE) if m else None
                out.append(f"chat {src.chat_id}, id {mid}" + ("" if data else ": no photo"))
                if data:
                    out.append(Image(data=data, format="jpeg"))
        except errors.FloodWaitError as e:
            return [*out, flood(e)]
        except (ValueError, errors.RPCError) as e:
            out.append(f"chat {src.chat_id}: {e}")
    return out or ["No photos asked for"]


async def save_photos(stories: list[PaperStory]) -> list[str]:
    """Downloads the photos chosen for the stories. Returns problems: the edition is saved without
    the photos that failed."""
    problems = []
    for i, s in enumerate(stories, 1):
        if s.photo is None:
            continue
        path = paper.photo_file(s.photo.chat_id, s.photo.id)
        if path.exists():
            continue
        try:
            client, _ = await ready()
            m = await client.get_messages(await resolve(str(s.photo.chat_id)), ids=s.photo.id)
            data = await photo_bytes(client, m, PAGE_SIDE) if m else None
            if not data:
                raise ValueError("this message has no photo")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except Exception as e:  # a photo is never worth losing the edition
            problems.append(f"story {i}: photo {s.photo.id} in chat {s.photo.chat_id}: {e}")
    return problems


class PaperPhoto(BaseModel):
    chat_id: int = Field(description="chat id as in paper_photos")
    id: int = Field(description="id of the message with the photo")


class PaperTake(BaseModel):
    chat_id: int = Field(description="the channel whose view this is")
    id: int = Field(description="its post the view is taken from")
    text: str = Field(description="one sentence: how this channel sees the news")


class PaperQuote(BaseModel):
    chat_id: int = Field(description="the channel, as in read_comments")
    post_id: int
    id: int = Field(description="comment id from read_comments")


class PaperStory(BaseModel):
    headline: str
    summary: str = ""
    theses: list[str] = []
    body: str = ""
    topic: str = Field("", description="a topic from the chat profile, shown above the headline")
    size: int = Field(1, description="1 small, 2 medium, 3 large")
    photo: PaperPhoto | None = Field(None, description="for size 2 and 3: the photo behind the headline, "
                                                       "chosen with paper_photos")
    urgent: bool = False
    until: str = Field("", description="for urgent stories: the date it stops mattering")
    sources: list[PaperSource] = []
    takes: list[PaperTake] = Field([], description="how different channels see the news")
    discussion: str = Field("", description="what commenters agree on, or how they split")
    quotes: list[PaperQuote] = Field([], description="comments with the most reactions, read with read_comments")


@mcp.tool(annotations=LOCAL_WRITE.model_copy(update={"openWorldHint": True}), structured_output=False)
@expected_errors
async def save_edition(stories: list[PaperStory], title: str = "") -> str:
    """Save an edition of the morning paper written from paper_material. Writes only local files;
    the chosen photos are downloaded from Telegram.
    The user reads it with `tg-readonly-mcp paper`, which opens the page in the browser."""
    no_photo = await save_photos(stories)
    eid, problems = paper.save_edition(title, [s.model_dump() for s in stories])
    msg = f"Saved edition {eid} with {len(stories)} stories. The user opens it with: tg-readonly-mcp paper"
    if problems:
        msg += "\nSources not found, left out:\n" + "\n".join(problems[:20])
    if no_photo:
        msg += "\nPhotos not downloaded, these stories are shown without one:\n" + "\n".join(no_photo)
    return msg


def run():
    mcp.run()
