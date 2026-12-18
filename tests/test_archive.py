"""Offline checks of the local archive: stemming, search, sync windows, cleanup."""

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import utils
from telethon.tl.types import Channel, ChatPhotoEmpty

from tg_readonly_mcp import archive


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_READONLY_MCP_HOME", str(tmp_path / "data"))


def channel(id, title):
    return Channel(id=id, title=title, photo=ChatPhotoEmpty(), date=None, broadcast=True, access_hash=7)


DAY = 86400


def message(id, age_days, text):
    date = datetime.fromtimestamp(time.time() - age_days * DAY, timezone.utc)
    return SimpleNamespace(id=id, date=date, message=text, media=None, action=None, sender=None,
                           post_author=None, reply_to=None)


class FakeClient:
    """Serves one chat's history the way iter_messages does: newest first."""

    def __init__(self, history):
        self.history = sorted(history, key=lambda m: -m.id)
        self.calls = 0

    async def iter_messages(self, entity, min_id=0, offset_id=0):
        self.calls += 1
        for m in self.history:
            if m.id > min_id and (not offset_id or m.id < offset_id):
                yield m


def dialog(entity, history):
    return SimpleNamespace(entity=entity, name=entity.title, message=SimpleNamespace(id=max(m.id for m in history)))


def run_sync(client, dialogs, days, allowed=lambda e: True):
    return asyncio.run(archive.sync(client, dialogs, allowed, days, label=lambda m: ""))


def ids_in_archive():
    db = archive.connect()
    try:
        return sorted(r[0] for r in db.execute("SELECT id FROM messages"))
    finally:
        db.close()


def find(query, chat_ids=None):
    db = archive.connect()
    try:
        return [r["id"] for r in archive.search(db, query, chat_ids, None, 50)]
    finally:
        db.close()


def test_word_forms_match():
    assert archive.stems("Квартиры квартирой") == archive.stems("квартира квартиру")
    assert archive.fts_query("сдам квартиру OR аренда") == '("сдам"* "квартир"*) OR ("аренд"*)'


history = [message(1, 20, "старое объявление"), message(2, 10, "сдаю квартиру в центре"),
           message(3, 5, "Квартиры подорожали"), message(4, 1, "beginner running group")]
news = channel(1111111111, "News")


def test_sync_keeps_the_window_and_extends_it():
    client = FakeClient(history)
    run_sync(client, [dialog(news, history)], days=7)
    assert ids_in_archive() == [3, 4]
    assert find("квартира") == [3]
    assert find("runs") == [4]
    assert find("подорожание") == [] and find("подорожали") == [3]

    run_sync(client, [dialog(news, history)], days=14)  # a longer window fetches only older messages
    assert ids_in_archive() == [2, 3, 4]
    assert find("квартира") == [3, 2]

    calls = client.calls
    run_sync(client, [dialog(news, history)], days=14)  # nothing new: no request
    assert client.calls == calls

    newer = [*history, message(5, 0, "ещё квартира")]
    run_sync(FakeClient(newer), [dialog(news, newer)], days=14)
    assert ids_in_archive() == [2, 3, 4, 5]

    run_sync(FakeClient(newer), [dialog(news, newer)], days=3)  # a shorter window drops old messages
    assert ids_in_archive() == [4, 5]
    assert find("квартира") == [5]


def test_blacklisted_chat_is_removed():
    run_sync(FakeClient(history), [dialog(news, history)], days=30)
    assert ids_in_archive()
    run_sync(FakeClient(history), [dialog(news, history)], days=30, allowed=lambda e: False)
    assert ids_in_archive() == [] and find("квартира") == []


def test_search_limited_to_chats():
    run_sync(FakeClient(history), [dialog(news, history)], days=30)
    assert find("квартира", {utils.get_peer_id(news)}) == [3, 2]
    assert find("квартира", {-100999}) == []


class MultiClient:
    """iter_messages over several chats, keyed by entity id."""

    def __init__(self, histories):
        self.clients = {cid: FakeClient(h) for cid, h in histories.items()}

    def iter_messages(self, entity, **kw):
        return self.clients[entity.id].iter_messages(entity, **kw)


def test_follows_joins_leaves_and_rejoins():
    work = channel(2222222222, "Work")
    work_history = [message(10, 2, "квартальный отчёт")]
    client = MultiClient({news.id: history, work.id: work_history})
    run_sync(client, [dialog(news, history)], days=7)
    assert find("отчёт") == []

    run_sync(client, [dialog(news, history), dialog(work, work_history)], days=7)  # joined
    assert find("отчёт") == [10]
    db = archive.connect()
    assert archive.chat_ids(db) == {utils.get_peer_id(news), utils.get_peer_id(work)}
    db.close()

    run_sync(client, [dialog(news, history)], days=7)  # left
    assert find("отчёт") == []

    run_sync(client, [dialog(news, history), dialog(work, work_history)], days=7)  # rejoined
    assert find("отчёт") == [10]
