"""Offline checks of the morning paper: material, editions, the reading log."""

import time

import pytest
from telethon import utils

from tg_readonly_mcp import archive, paper


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_READONLY_MCP_HOME", str(tmp_path / "data"))


NEWS, GAMES, BOTS = -1001111111111, -1002222222222, -1003333333333


def fill(rows):
    """rows: (chat id, title, username, message id, hours ago, text)"""
    db = archive.connect(create=True)
    now = int(time.time())
    for cid, title, uname, mid, hours, text in rows:
        db.execute("INSERT OR IGNORE INTO chats VALUES(?,?,?,?,?,?,?)", (cid, title, uname, 0, 0, 0, now))
        archive._insert(db, cid, [(mid, now - hours * 3600, None, text, "", None)])
    db.commit()
    db.close()


REPOST = "Большая новость дня: в Ереване открылся новый клуб настольных игр, вход свободный для всех желающих"


def test_material_groups_dedupes_and_skips():
    fill([(NEWS, "News", "news", 1, 2, REPOST), (GAMES, "Games", None, 5, 3, REPOST),
          (GAMES, "Games", None, 6, 1, "Запись на DnD в понедельник"), (NEWS, "News", "news", 2, 40, "вчерашнее"),
          (BOTS, "Bot log", None, 9, 1, "служебное")])
    signals = {NEWS: {"unread": 3, "muted": False, "folders": ["новости"]},
               GAMES: {"unread": 900, "muted": True, "folders": []}, BOTS: {"unread": 0}}
    profile = {str(GAMES): {"topics": ["настолки"], "about": "чат игр"}, str(BOTS): {"topics": [], "about": "тест"}}
    text = paper.material(signals, profile, hours=24)
    assert text.count(REPOST[:40]) == 1 and "also in: News" in text  # a repost is shown once
    assert "Запись на DnD" in text and "вчерашнее" not in text      # only the last 24 hours
    assert "служебное" not in text                                   # chats saved without topics are left out
    assert "unread in Telegram: 900 · muted" in text and "about: чат игр" in text


def test_material_needs_the_archive():
    with pytest.raises(ValueError, match="archive is off"):
        paper.material({}, {})


def test_edition_resolves_sources_and_reports_missing():
    fill([(NEWS, "News", "news", 1, 2, "текст новости"), (GAMES, "Games", None, 5, 3, "игра")])
    eid, problems = paper.save_edition("Газета", [
        {"headline": " Заголовок ", "size": 7, "sources": [{"chat_id": NEWS, "ids": [1, 99]}]},
        {"headline": "Второй", "size": 2, "urgent": True, "until": "21.12", "sources": [{"chat_id": GAMES, "ids": [5]}]},
    ])
    assert problems == [f"story 1: message 99 in chat {NEWS} is not in the archive"]
    ed = paper.get_edition()
    first, second = ed["stories"]
    assert ed["id"] == eid and first["headline"] == "Заголовок" and first["size"] == 1
    assert first["sources"][0]["url"] == "https://t.me/news/1" and first["sources"][0]["excerpt"] == "текст новости"
    bare = utils.resolve_id(GAMES)[0]
    assert second["sources"][0]["url"] == f"https://t.me/c/{bare}/5" and second["urgent"]


def test_reading_log():
    fill([(NEWS, "News", "news", 1, 2, "текст")])
    eid, _ = paper.save_edition("", [{"headline": "A", "sources": [{"chat_id": NEWS, "ids": [1]}]}])
    n = paper.log_events([
        {"edition": eid, "story": "s1", "kind": "impression"}, {"edition": eid, "story": "s1", "kind": "open"},
        {"edition": eid, "story": "s1", "kind": "close", "value": 12000},
        {"edition": eid, "story": "s1", "kind": "source_click", "chat_id": NEWS},
        {"edition": eid, "story": "s1", "kind": "drop table"},  # unknown kinds are ignored
    ], "session1")
    assert n == 4
    assert paper.reading_stats(eid) == [{"story": "s1", "shown": 1, "opened": 1, "seconds": 12.0, "clicks": 1}]


def test_page_token_is_kept():
    assert paper.page_token() == paper.page_token()


def test_material_shows_how_people_responded():
    fill([(NEWS, "News", "news", 1, 2, "Пост с обсуждением")])
    db = archive.connect()
    archive.set_counts(db, NEWS, [(1, 12400, 85, 230)])
    db.close()
    text = paper.material({NEWS: {"unread": 0}}, {}, hours=24)
    assert "(12.4k views, 85 reactions, 230 comments)" in text


def test_old_archive_gets_count_columns(tmp_path):
    import sqlite3
    archive.archive_file().parent.mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(archive.archive_file())
    old.execute("CREATE TABLE messages(chat_id INTEGER, id INTEGER, date INTEGER, sender TEXT, text TEXT, "
                "media TEXT, reply_to INTEGER, UNIQUE(chat_id, id))")
    old.commit()
    old.close()
    fill([(NEWS, "News", "news", 1, 2, "текст")])
    db = archive.connect()
    assert db.execute("SELECT reactions FROM messages").fetchone()[0] is None


def test_edition_with_takes_and_quotes():
    fill([(NEWS, "News", "news", 1, 2, "новость"), (GAMES, "Games", None, 5, 3, "мнение")])
    db = archive.connect()
    archive.save_comments(db, NEWS, 1, [(501, int(time.time()), "Иван", "Согласен полностью", 42)])
    db.close()
    eid, problems = paper.save_edition("", [{
        "headline": "Новость", "sources": [{"chat_id": NEWS, "ids": [1]}],
        "takes": [{"chat_id": GAMES, "id": 5, "text": "Считают преувеличением"},
                  {"chat_id": GAMES, "id": 77, "text": "нет такого поста"}],
        "discussion": "Большинство согласно",
        "quotes": [{"chat_id": NEWS, "post_id": 1, "id": 501}, {"chat_id": NEWS, "post_id": 1, "id": 502}],
    }])
    assert len(problems) == 2 and "take from message 77" in problems[0] and "comment 502" in problems[1]
    s = paper.get_edition()["stories"][0]
    assert s["takes"] == [{"chat_id": GAMES, "chat": "Games", "date": s["takes"][0]["date"],
                           "text": "Считают преувеличением", "url": f"https://t.me/c/{utils.resolve_id(GAMES)[0]}/5"}]
    q = s["quotes"][0]
    assert q["sender"] == "Иван" and q["reactions"] == 42 and q["url"] == "https://t.me/news/1?comment=501"
    assert s["discussion"] == "Большинство согласно"


def test_edition_photos(monkeypatch):
    fill([(NEWS, "News", "news", 1, 2, "новость")])
    monkeypatch.setattr(paper, "KEPT_EDITIONS", 1)
    paper.photos_dir().mkdir(parents=True)
    paper.photo_file(NEWS, 1).write_bytes(b"jpeg")
    story = {"headline": "A", "size": 2, "sources": [{"chat_id": NEWS, "ids": [1]}]}
    eid, _ = paper.save_edition("", [{**story, "photo": {"chat_id": NEWS, "id": 1}},
                                     {**story, "photo": {"chat_id": NEWS, "id": 2}}, {**story, "photo": None}])
    assert [s["photo"] for s in paper.get_edition(eid)["stories"]] == [f"{NEWS}_1.jpg", "", ""]
    paper.save_edition("", [story])  # the first edition is no longer kept, so its photo goes
    assert not paper.photo_file(NEWS, 1).exists()
    assert paper.get_edition(eid)["stories"][0]["photo"] == ""


def test_photo_route_needs_the_token_and_a_photo_name():
    from starlette.testclient import TestClient
    paper.photos_dir().mkdir(parents=True)
    paper.photo_file(NEWS, 1).write_bytes(b"jpeg")
    web = TestClient(paper.app("secret", lambda: None), base_url="http://127.0.0.1")
    assert web.get(f"/api/photo/{NEWS}_1.jpg").status_code == 403
    r = web.get(f"/api/photo/{NEWS}_1.jpg?t=secret")
    assert r.status_code == 200 and r.content == b"jpeg" and r.headers["content-type"] == "image/jpeg"
    assert web.get(f"/api/photo/{NEWS}_2.jpg?t=secret").status_code == 404
    assert web.get("/api/photo/..%5Cpaper_token.txt?t=secret").status_code == 404
