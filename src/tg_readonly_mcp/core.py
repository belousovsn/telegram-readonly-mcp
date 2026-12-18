"""Settings, the read-only Telegram client, chat filtering and the blacklist."""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from telethon import TelegramClient, utils
from telethon.sessions import StringSession
from telethon.tl.types import Channel, Chat, DialogFilter, DialogFilterChatlist

DEVICE_MODEL = "AI read-only search"
APP_VERSION = "0.1.0"


def data_dir() -> Path:
    return Path(os.environ.get("TG_READONLY_MCP_HOME") or Path.home() / ".tg-readonly-mcp")


def config_file() -> Path:
    return data_dir() / "config.json"


def session_file() -> Path:
    return data_dir() / "session.txt"


def blacklist_file() -> Path:
    return data_dir() / "blacklist.txt"


def profile_file() -> Path:
    return data_dir() / "profile.json"


def downloads_dir() -> Path:
    """Where download_media saves files. Outside data_dir on purpose: the user opens these files."""
    custom = os.environ.get("TG_READONLY_MCP_DOWNLOADS")
    return Path(custom) if custom else Path.home() / "Downloads" / "Telegram read-only"


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ---------- credentials and session ----------

def load_credentials() -> tuple[int, str] | None:
    api_id = os.environ.get("TG_API_ID", "")
    api_hash = os.environ.get("TG_API_HASH", "")
    if not (api_id and api_hash) and config_file().exists():
        cfg = json.loads(config_file().read_text(encoding="utf-8"))
        api_id, api_hash = str(cfg.get("api_id", "")), cfg.get("api_hash", "")
    if str(api_id).isdigit() and re.fullmatch(r"[0-9a-fA-F]{32}", api_hash or ""):
        return int(api_id), api_hash
    return None


def save_credentials(api_id: int, api_hash: str) -> None:
    _write_private(config_file(), json.dumps({"api_id": api_id, "api_hash": api_hash}, indent=2))


def load_session() -> str:
    return session_file().read_text(encoding="utf-8").strip() if session_file().exists() else ""


def save_session(value: str) -> None:
    _write_private(session_file(), value)


def forget_session() -> None:
    session_file().unlink(missing_ok=True)


# ---------- chat profile: topics and a short description per chat ----------

def load_profile() -> dict[str, dict]:
    """{marked chat id as str: {"title", "topics": [...], "about"}}."""
    if not profile_file().exists():
        return {}
    return json.loads(profile_file().read_text(encoding="utf-8")).get("chats", {})


def save_profile(chats: dict[str, dict]) -> None:
    _write_private(profile_file(), json.dumps({"chats": chats}, ensure_ascii=False, indent=2))


# ---------- read-only client ----------

# The only requests the client can send to Telegram. Everything else
# (sending, deleting, marking as read, view counters, joining chats,
# online status) is refused before it reaches the network.
ALLOWED_REQUESTS = frozenset({
    # used by the library itself
    "GetConfigRequest",
    "GetCdnConfigRequest",
    "GetStateRequest",
    "GetDifferenceRequest",
    "GetChannelDifferenceRequest",
    "ExportAuthorizationRequest",
    "ImportAuthorizationRequest",
    # reading
    "GetUsersRequest",
    "GetChatsRequest",
    "GetChannelsRequest",
    "GetDialogsRequest",
    "GetDialogFiltersRequest",
    "GetHistoryRequest",
    "GetMessagesRequest",
    "SearchRequest",
    "SearchGlobalRequest",
    # downloading attached photos and files; asked without cdn_supported, so no CDN requests follow
    "GetFileRequest",
    # comments under channel posts, read from the channel's discussion group
    "GetRepliesRequest",
})


class BlockedRequestError(RuntimeError):
    pass


class ReadOnlyClient(TelegramClient):
    # _call, not __call__: client(request) ends up here, and so do file downloads,
    # which Telethon sends through _call directly.
    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        for r in request if isinstance(request, (list, tuple)) else [request]:
            name = type(r).__name__
            if name not in ALLOWED_REQUESTS:
                raise BlockedRequestError(f"{name} is blocked: this server is read-only")
        return await super()._call(sender, request, ordered=ordered, flood_sleep_threshold=flood_sleep_threshold)


class NotConfiguredError(RuntimeError):
    pass


def make_client(session: str = "", read_only: bool = True, credentials: tuple[int, str] | None = None):
    creds = credentials or load_credentials()
    if not creds:
        raise NotConfiguredError("Telegram API credentials are missing. Run: tg-readonly-mcp setup")
    cls = ReadOnlyClient if read_only else TelegramClient
    return cls(
        StringSession(session),
        *creds,
        device_model=DEVICE_MODEL,
        system_version="MCP server",
        app_version=APP_VERSION,
        receive_updates=False,
        flood_sleep_threshold=30,
    )


# ---------- blacklist ----------

_TME = re.compile(r"^(?:https?://)?(?:t|telegram)\.me/(?:s/)?(c/)?([A-Za-z0-9_]+)", re.I)
FOLDER_PREFIXES = ("folder:", "папка:")


@dataclass
class Blacklist:
    folders: set[str] = field(default_factory=set)    # lower-case folder titles
    usernames: set[str] = field(default_factory=set)  # lower-case, without @
    ids: set[int] = field(default_factory=set)        # both marked (-100…) and bare ids


def parse_blacklist(text: str) -> Blacklist:
    bl = Blacklist()
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        low = line.lower()
        prefix = next((p for p in FOLDER_PREFIXES if low.startswith(p)), None)
        if prefix:
            bl.folders.add(line[len(prefix):].strip().lower())
        elif re.fullmatch(r"-?\d+", line):
            n = int(line)
            bl.ids.update({n, abs(n)})
            s = str(abs(n))
            if s.startswith("100") and len(s) > 10:
                bl.ids.add(int(s[3:]))
        elif m := _TME.match(line):
            if m.group(1):
                bl.ids.add(int(m.group(2)))
            else:
                bl.usernames.add(m.group(2).lower())
        else:
            bl.usernames.add(line.lstrip("@").lower())
    return bl


BLACKLIST_HEADER = """\
# Blacklist / Чёрный список
# Chats listed here are invisible to the AI: not searchable, not listed, not readable.
# The file is re-read on every request, no restart needed.
# Private chats, bots and Saved Messages are always hidden and need no entry here.
#
# Telegram folder, by its title:   folder: Work      (или: папка: Работа)
# Channel or group:                @username | https://t.me/username | -1001234567890
# Text after # is a comment.
"""


def write_blacklist(folders: list[str], chats: list[tuple[int, str]], extra_lines: list[str] = ()) -> None:
    lines = [BLACKLIST_HEADER]
    lines += [f"folder: {f}" for f in folders]
    lines += [f"{cid}  # {title}" for cid, title in chats]
    lines += list(extra_lines)
    _write_private(blacklist_file(), "\n".join(lines) + "\n")


# ---------- what the AI may see ----------

def entity_ids(entity) -> set[int]:
    ids = {entity.id}
    pid = peer_id(entity)
    if pid is not None:
        ids.add(pid)
    return ids


def entity_usernames(entity) -> set[str]:
    names = set()
    if getattr(entity, "username", None):
        names.add(entity.username.lower())
    for u in getattr(entity, "usernames", None) or []:
        names.add(u.username.lower())
    return names


def chat_kind(entity) -> str | None:
    """'channel' or 'group' for chats the AI may see; None for everything else.

    User covers private chats, bots and Saved Messages (is_self).
    ChatForbidden and ChannelForbidden are chats you have no access to.
    """
    if isinstance(entity, Channel):
        return "channel" if entity.broadcast else "group"
    if isinstance(entity, Chat):
        return "group"
    return None


def peer_id(p) -> int | None:
    try:
        return utils.get_peer_id(p)
    except Exception:
        return None


def folder_title(f) -> str:
    t = getattr(f, "title", "")
    return (getattr(t, "text", t) or "").strip()


def folder_matches(f, entity) -> bool:
    """Whether a group or channel belongs to a Telegram folder.

    Folder conditions "exclude read", "exclude archived" and "exclude muted"
    are ignored: such chats still count as members, so blocking errs on the
    safe side.
    """
    ids = entity_ids(entity)
    if any(peer_id(p) in ids for p in [*f.include_peers, *f.pinned_peers]):
        return True
    if isinstance(f, DialogFilterChatlist) or not isinstance(f, DialogFilter):
        return False
    if any(peer_id(p) in ids for p in f.exclude_peers):
        return False
    kind = chat_kind(entity)
    return (kind == "channel" and bool(f.broadcasts)) or (kind == "group" and bool(f.groups))


async def fetch_folders(client) -> list:
    from telethon.tl.functions.messages import GetDialogFiltersRequest

    res = await client(GetDialogFiltersRequest())
    return [f for f in getattr(res, "filters", res) if isinstance(f, (DialogFilter, DialogFilterChatlist))]


class Guard:
    """Decides whether the AI may see a chat. Re-reads the blacklist whenever the file changes."""

    FOLDER_TTL = 300

    def __init__(self, client=None, path: Path | None = None):
        self.client = client
        self.path = path or blacklist_file()
        self._mtime: float | None = None
        self.bl = Blacklist()
        self._folders: list = []
        self._folders_at = 0.0
        self.warnings: list[str] = []

    async def refresh(self):
        mtime = self.path.stat().st_mtime if self.path.exists() else None
        changed = mtime != self._mtime
        if changed:
            self._mtime = mtime
            self.bl = parse_blacklist(self.path.read_text(encoding="utf-8")) if mtime else Blacklist()
        if not self.bl.folders:
            self._folders, self.warnings = [], []
        elif self.client and (changed or time.time() - self._folders_at > self.FOLDER_TTL):
            self._folders = [f for f in await fetch_folders(self.client) if folder_title(f).lower() in self.bl.folders]
            self._folders_at = time.time()
            found = {folder_title(f).lower() for f in self._folders}
            self.warnings = [f"Blacklist names folder '{n}', but there is no such folder in Telegram"
                             for n in sorted(self.bl.folders - found)]

    def allowed(self, entity) -> bool:
        if entity is None or chat_kind(entity) is None:
            return False
        if entity_ids(entity) & self.bl.ids or entity_usernames(entity) & self.bl.usernames:
            return False
        return not any(folder_matches(f, entity) for f in self._folders)
