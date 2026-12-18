"""Offline checks: chat filter, blacklist, read-only client, app registration."""

import asyncio
import json

import pytest
from telethon import utils
from telethon.tl.custom import Message
from telethon.tl.functions.account import UpdateStatusRequest
from telethon.tl.functions.upload import GetCdnFileRequest, GetFileRequest, ReuploadCdnFileRequest
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.functions.messages import (
    GetMessagesViewsRequest,
    ReadHistoryRequest,
    SearchGlobalRequest,
    SendMessageRequest,
)
from telethon.tl.types import (
    Channel,
    Chat,
    ChatPhotoEmpty,
    DialogFilter,
    Document,
    DocumentAttributeAudio,
    DocumentAttributeFilename,
    DocumentAttributeVideo,
    InputChannel,
    InputMessagesFilterEmpty,
    InputPeerChannel,
    InputPeerEmpty,
    InputPeerSelf,
    InputPhotoFileLocation,
    MessageMediaDocument,
    MessageMediaPhoto,
    PeerChannel,
    TextWithEntities,
    User,
)

from tg_readonly_mcp import clients, core, server
from tg_readonly_mcp.core import BlockedRequestError, Guard, make_client, parse_blacklist


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_READONLY_MCP_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("TG_API_ID", "1")
    monkeypatch.setenv("TG_API_HASH", "0" * 32)
    return tmp_path


def channel(id, title, username=None, broadcast=True):
    return Channel(id=id, title=title, photo=ChatPhotoEmpty(), date=None, broadcast=broadcast,
                   megagroup=not broadcast, username=username, access_hash=7)


saved = User(id=1, is_self=True, first_name="Me")
friend = User(id=2, first_name="Friend")
bot = User(id=3, bot=True, first_name="Bot")
news = channel(1111111111, "News", "news_ch")
work_ch = channel(2222222222, "Work channel")
mega = channel(3333333333, "Big group", broadcast=False)
small = Chat(id=4444, title="Small group", photo=ChatPhotoEmpty(), participants_count=3, date=None, version=1)
by_id = channel(5555555555, "By id")
by_link = channel(6666666666, "By c/ link")
by_url = channel(7777777777, "By t.me link", "linked")

work_folder = DialogFilter(
    id=2, title=TextWithEntities(text="Работа", entities=[]), pinned_peers=[],
    include_peers=[InputPeerChannel(work_ch.id, 7), InputPeerSelf()], exclude_peers=[],
)
groups_folder = DialogFilter(
    id=3, title=TextWithEntities(text="All groups", entities=[]), pinned_peers=[],
    include_peers=[], exclude_peers=[InputPeerChannel(mega.id, 7)], groups=True,
)


def guard(text, folders=()):
    core.blacklist_file().parent.mkdir(parents=True, exist_ok=True)
    core.blacklist_file().write_text(text, encoding="utf-8")
    g = Guard(None)
    asyncio.run(g.refresh())
    g._folders = list(folders)
    return g


@pytest.mark.parametrize("entity, allowed", [
    (saved, False), (friend, False), (bot, False), (news, True), (mega, True), (small, True), (None, False),
])
def test_only_groups_and_channels(entity, allowed):
    assert guard("").allowed(entity) is allowed


def test_blacklist_entries():
    g = guard(
        "@NEWS_CH  # case does not matter\n-1005555555555\nhttps://t.me/c/6666666666/12\n"
        "t.me/linked\n-4444\nпапка: Работа\n",
        folders=[work_folder],
    )
    for e in (news, by_id, by_link, by_url, small, work_ch):
        assert not g.allowed(e), e.title
    assert g.allowed(mega)


def test_rule_based_folder():
    g = guard("folder: all groups", folders=[groups_folder])
    assert not g.allowed(small)
    assert g.allowed(mega)   # listed in the folder's exclusions
    assert g.allowed(news)   # a channel, not a group


def test_blacklist_reloads_on_change():
    g = guard("")
    assert g.allowed(news)
    import os, time
    core.blacklist_file().write_text("@news_ch\n", encoding="utf-8")
    t = time.time() + 5
    os.utime(core.blacklist_file(), (t, t))
    asyncio.run(g.refresh())
    assert not g.allowed(news)


def test_write_blacklist_roundtrip():
    core.write_blacklist(["Работа"], [(-1005555555555, "By id # tricky")])
    bl = parse_blacklist(core.blacklist_file().read_text(encoding="utf-8"))
    assert bl.folders == {"работа"}
    assert 5555555555 in bl.ids


@pytest.mark.parametrize("request_", [
    SendMessageRequest(peer=InputPeerEmpty(), message="x"),
    ReadHistoryRequest(peer=InputPeerEmpty(), max_id=0),
    GetMessagesViewsRequest(peer=InputPeerEmpty(), id=[1], increment=True),
    JoinChannelRequest(InputChannel(1, 1)),
    UpdateStatusRequest(offline=False),
])
def test_writes_are_blocked_before_network(request_):
    with pytest.raises(BlockedRequestError):
        asyncio.run(make_client("")(request_))


def test_search_is_allowed():
    req = SearchGlobalRequest(q="a", filter=InputMessagesFilterEmpty(), min_date=None, max_date=None,
                              offset_rate=0, offset_peer=InputPeerEmpty(), offset_id=0, limit=1)
    with pytest.raises(Exception) as e:  # not connected, so it fails later, at the network layer
        asyncio.run(make_client("")(req))
    assert not isinstance(e.value, BlockedRequestError)


def test_file_download_is_allowed():
    req = GetFileRequest(InputPhotoFileLocation(id=1, access_hash=1, file_reference=b"", thumb_size="y"),
                         offset=0, limit=1024)
    with pytest.raises(Exception) as e:
        asyncio.run(make_client("")(req))
    assert not isinstance(e.value, BlockedRequestError)


@pytest.mark.parametrize("request_", [
    ReuploadCdnFileRequest(file_token=b"", request_token=b""),
    GetCdnFileRequest(file_token=b"", offset=0, limit=1024),
    SendMessageRequest(peer=InputPeerEmpty(), message="x"),
])
def test_internal_calls_are_checked_too(request_):
    # Telethon sends file downloads through _call, past client.__call__
    client = make_client("")
    with pytest.raises(BlockedRequestError):
        asyncio.run(client._call(client._sender, request_))


def msg(mime, attributes, size=1000):
    doc = Document(id=1, access_hash=1, file_reference=b"", date=None, mime_type=mime, size=size,
                   dc_id=1, attributes=attributes)
    return Message(id=1, peer_id=PeerChannel(1), date=None, message="", media=MessageMediaDocument(document=doc))


@pytest.mark.parametrize("m, label", [
    (msg("audio/ogg", [DocumentAttributeAudio(duration=42, voice=True)]), "[voice 0:42] "),
    (msg("video/mp4", [DocumentAttributeVideo(duration=75, w=1, h=1)], size=5 * 1024 * 1024), "[video 1:15, 5.0 MB] "),
    (msg("video/mp4", [DocumentAttributeVideo(duration=30, w=1, h=1, round_message=True)]), "[round video 0:30] "),
    (msg("application/pdf", [DocumentAttributeFilename("report.pdf")], size=2048), "[file report.pdf, 2 KB] "),
    (Message(id=1, peer_id=PeerChannel(1), date=None, message="", media=MessageMediaPhoto(photo=None)),
     "[photo (expired)] "),
])
def test_media_labels(m, label):
    assert server.media_label(m) == label


def test_credentials_saved_privately(monkeypatch):
    monkeypatch.delenv("TG_API_ID")
    monkeypatch.delenv("TG_API_HASH")
    assert core.load_credentials() is None
    core.save_credentials(123, "ab" * 16)
    assert core.load_credentials() == (123, "ab" * 16)


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setattr(clients, "HOME", h)
    monkeypatch.setenv("APPDATA", str(h / "AppData/Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(h / ".config"))
    monkeypatch.setattr(clients.shutil, "which", lambda _: None)
    return h


def test_json_targets_keep_other_settings(fake_home):
    cfg = fake_home / ".cursor/mcp.json"
    cfg.parent.mkdir()
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    assert clients.apply({"cursor", "claude_code"}) == []
    data = json.loads(cfg.read_text())
    assert data["keep"] == 1 and "other" in data["mcpServers"] and clients.SERVER_NAME in data["mcpServers"]
    assert json.loads((fake_home / ".claude.json").read_text())["mcpServers"][clients.SERVER_NAME]["type"] == "stdio"
    clients.apply(set())
    data = json.loads(cfg.read_text())
    assert clients.SERVER_NAME not in data["mcpServers"] and "other" in data["mcpServers"]
    assert (fake_home / ".cursor/mcp.json.bak-tg-readonly").exists()


def test_codex_toml(fake_home):
    cfg = fake_home / ".codex/config.toml"
    cfg.parent.mkdir()
    cfg.write_text('model = "x"\n\n[mcp_servers.other]\ncommand = "y"\n')
    clients.apply({"codex"})
    clients.apply({"codex"})  # twice: still one section
    text = cfg.read_text()
    assert text.count(f"[mcp_servers.{clients.SERVER_NAME}]") == 1 and "[mcp_servers.other]" in text
    clients.apply(set())
    text = cfg.read_text()
    assert clients.SERVER_NAME not in text and '[mcp_servers.other]\ncommand = "y"' in text and 'model = "x"' in text


def test_topics_follow_the_current_chats():
    from types import SimpleNamespace
    current = {utils.get_peer_id(news): SimpleNamespace(name="News", entity=news),
               utils.get_peer_id(mega): SimpleNamespace(name="Big group", entity=mega)}
    profile = {str(utils.get_peer_id(news)): {"topics": ["новости"]},
               str(utils.get_peer_id(work_ch)): {"topics": ["новости", "работа"]}}  # left chat
    assert server.topic_chat_ids("Новости", profile, current) == {utils.get_peer_id(news)}
    with pytest.raises(ValueError, match="Topics: новости$"):  # a left chat's topic is not offered
        server.topic_chat_ids("работа", profile, current)
    assert server.without_topic(profile, current) == ["Big group"]  # e.g. joined after profiling
