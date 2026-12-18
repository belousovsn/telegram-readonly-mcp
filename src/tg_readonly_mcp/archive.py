"""Local archive of group and channel messages: text, a media label and the sender, no files.

Search uses SQLite FTS5 over stemmed words, so "квартира" also finds "квартиры" and "квартирой".
Media stays in Telegram: download_media fetches it by chat and message id when needed.
The archive keeps the last N days and drops older messages on every sync.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import snowballstemmer
from telethon import utils

from .core import data_dir

_STEMMERS = {"ru": snowballstemmer.stemmer("russian"), "en": snowballstemmer.stemmer("english")}
_WORD = re.compile(r"\w+")
_CYRILLIC = re.compile(r"[а-яё]")


def archive_file():
    return data_dir() / "archive.sqlite3"


def stem(word: str) -> str:
    w = word.lower().replace("ё", "е")
    if not w.isalpha():
        return w
    return _STEMMERS["ru" if _CYRILLIC.search(w) else "en"].stemWord(w)


def stems(text: str) -> str:
    return " ".join(stem(w) for w in _WORD.findall(text or ""))


def fts_query(query: str) -> str:
    """Words are joined with AND and match as stems with any ending; ' OR ' splits alternatives."""
    alternatives = []
    for part in query.split(" OR "):
        words = [s for s in stems(part).split() if s]
        if words:
            alternatives.append(" ".join(f'"{w}"*' for w in words))
    if not alternatives:
        raise ValueError("The query has no words to search for")
    return " OR ".join(f"({a})" for a in alternatives)


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS chats(
    id INTEGER PRIMARY KEY,   -- marked peer id, as utils.get_peer_id gives it
    title TEXT, username TEXT,
    max_id INTEGER,           -- newest message id seen
    min_id INTEGER,           -- every message from min_id to max_id newer than `since` is here
    since INTEGER,            -- unix time the archive covers this chat from
    synced_at INTEGER
);
CREATE TABLE IF NOT EXISTS messages(
    chat_id INTEGER, id INTEGER, date INTEGER, sender TEXT, text TEXT, media TEXT, reply_to INTEGER,
    UNIQUE(chat_id, id)
);
CREATE INDEX IF NOT EXISTS messages_date ON messages(chat_id, date);
-- comments under channel posts; chat_id is the channel, id is the comment in its discussion group
CREATE TABLE IF NOT EXISTS comments(
    chat_id INTEGER, post_id INTEGER, id INTEGER, date INTEGER, sender TEXT, text TEXT, reactions INTEGER,
    PRIMARY KEY(chat_id, post_id, id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(stems, content='', tokenize='unicode61 remove_diacritics 2');
"""


def connect(create: bool = False) -> sqlite3.Connection | None:
    path = archive_file()
    if not path.exists() and not create:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    cols = {r[1] for r in db.execute("PRAGMA table_info(messages)")}
    for col in ("views", "reactions", "replies"):  # counts added after the first version
        if col not in cols:
            db.execute(f"ALTER TABLE messages ADD COLUMN {col} INTEGER")
    return db


def get_days(db) -> int:
    row = db.execute("SELECT value FROM meta WHERE key='days'").fetchone()
    return int(row[0]) if row else 0


def set_days(db, days: int) -> None:
    db.execute("INSERT OR REPLACE INTO meta VALUES('days', ?)", (str(days),))
    db.commit()


def delete_archive() -> bool:
    removed = False
    for suffix in ("", "-wal", "-shm"):
        p = archive_file().with_name(archive_file().name + suffix)
        if p.exists():
            p.unlink()
            removed = True
    return removed


def _delete_rows(db, where: str, args: tuple) -> int:
    rows = db.execute(f"SELECT rowid, text, media FROM messages WHERE {where}", args).fetchall()
    # A contentless FTS table forgets a row only when given the same words it was indexed with.
    db.executemany("INSERT INTO words(words, rowid, stems) VALUES('delete', ?, ?)",
                   [(r[0], stems(f"{r[1]} {r[2]}")) for r in rows])
    db.execute(f"DELETE FROM messages WHERE {where}", args)
    return len(rows)


def _insert(db, chat_id: int, rows: list[tuple]) -> None:
    for (mid, date, sender, text, media, reply_to) in rows:
        cur = db.execute("INSERT OR IGNORE INTO messages(chat_id, id, date, sender, text, media, reply_to) "
                         "VALUES(?,?,?,?,?,?,?)",
                         (chat_id, mid, date, sender, text, media, reply_to))
        if cur.rowcount:
            db.execute("INSERT INTO words(rowid, stems) VALUES(?, ?)", (cur.lastrowid, stems(f"{text} {media}")))


@dataclass
class SyncResult:
    chats: int = 0
    added: int = 0
    pruned: int = 0
    unfinished: list[str] = field(default_factory=list)  # chats left for the next sync because time ran out


async def sync(client, dialogs: list, allowed, days: int, label, deadline: float | None = None,
               progress=None) -> SyncResult:
    """Brings the archive up to date for the given dialogs.

    dialogs: Telethon dialogs; d.message.id tells whether a chat has anything new, so unchanged
    chats cost no request. allowed(entity) is the blacklist check. label(message) names the attached media, e.g. "voice 0:27".
    """
    db = connect(create=True)
    res = SyncResult()
    now = int(time.time())
    since = now - days * 86400
    try:
        set_days(db, days)
        keep = {utils.get_peer_id(d.entity): d for d in dialogs if allowed(d.entity)}
        for (cid,) in db.execute("SELECT id FROM chats").fetchall():
            if cid not in keep:  # blacklisted or left since the last sync
                res.pruned += _delete_rows(db, "chat_id=?", (cid,))
                db.execute("DELETE FROM chats WHERE id=?", (cid,))
        res.pruned += _delete_rows(db, "date<?", (since,))
        db.execute("UPDATE chats SET since=? WHERE since<?", (since, since))
        db.commit()

        for cid, d in keep.items():
            top = d.message.id if d.message else 0
            rec = db.execute("SELECT * FROM chats WHERE id=?", (cid,)).fetchone()
            if rec and rec["max_id"] >= top and rec["since"] <= since:
                continue
            if deadline and time.time() > deadline:
                res.unfinished.append(d.name)
                continue
            if progress:
                progress(d.name)
            rows, newest = [], rec["max_id"] if rec else 0
            boundary = rec["min_id"] if rec else 0
            if rec and rec["max_id"] < top:  # newer messages
                async for m in client.iter_messages(d.entity, min_id=rec["max_id"]):
                    newest = max(newest, m.id)
                    if m.date.timestamp() < since:
                        break
                    rows.append(_row(m, d.entity, label))
            if (not rec or rec["since"] > since) and boundary != 1:  # older messages, down to `since`
                end = 1  # 1 means the whole history is here
                async for m in client.iter_messages(d.entity, offset_id=boundary):
                    newest = max(newest, m.id)
                    if m.date.timestamp() < since:
                        end = m.id + 1
                        break
                    rows.append(_row(m, d.entity, label))
                boundary = end
            rows = [r for r in rows if r is not None]
            _insert(db, cid, rows)
            db.execute("INSERT OR REPLACE INTO chats VALUES(?,?,?,?,?,?,?)",
                       (cid, d.name, getattr(d.entity, "username", None), max(newest, top), boundary, since, now))
            db.commit()
            res.chats += 1
            res.added += len(rows)
        db.execute("DELETE FROM comments WHERE chat_id NOT IN (SELECT id FROM chats)")
        db.commit()
        return res
    finally:
        db.close()


def _row(m, chat, label) -> tuple | None:
    if getattr(m, "action", None):
        return None  # service messages: joins, pins, title changes
    text = (m.message or "").strip()
    media = label(m) if m.media else ""
    if not text and not media:
        return None
    sender = None
    if m.sender is not None and utils.get_peer_id(m.sender) != utils.get_peer_id(chat):
        sender = utils.get_display_name(m.sender)
    elif getattr(m, "post_author", None):
        sender = m.post_author
    reply = getattr(m.reply_to, "reply_to_msg_id", None) if m.reply_to else None
    return (m.id, int(m.date.timestamp()), sender, text, media, reply)


def reaction_count(m) -> int:
    r = getattr(m, "reactions", None)
    return sum(x.count for x in r.results) if r and r.results else 0


def counts(m) -> tuple[int | None, int, int | None]:
    """Views, reactions and comments (replies) of a message, as Telegram shows them now."""
    replies = m.replies.replies if getattr(m, "replies", None) else None
    return getattr(m, "views", None), reaction_count(m), replies


def set_counts(db, chat_id: int, rows: list[tuple]) -> None:
    """rows: (message id, views, reactions, replies)"""
    db.executemany("UPDATE messages SET views = ?, reactions = ?, replies = ? WHERE chat_id = ? AND id = ?",
                   [(v, r, c, chat_id, mid) for mid, v, r, c in rows])
    db.commit()


def save_comments(db, chat_id: int, post_id: int, rows: list[tuple]) -> None:
    """rows: (comment id, date, sender, text, reactions)"""
    db.executemany("INSERT OR REPLACE INTO comments VALUES(?,?,?,?,?,?,?)",
                   [(chat_id, post_id, *r) for r in rows])
    db.commit()


def search(db, query: str, chat_ids: set[int] | None, since: int | None, limit: int) -> list[sqlite3.Row]:
    sql = ("SELECT m.*, c.title, c.username FROM words JOIN messages m ON m.rowid = words.rowid "
           "JOIN chats c ON c.id = m.chat_id WHERE words MATCH ?")
    args: list = [fts_query(query)]
    if chat_ids is not None:
        sql += f" AND m.chat_id IN ({','.join('?' * len(chat_ids))})"
        args += list(chat_ids)
    if since:
        sql += " AND m.date >= ?"
        args.append(since)
    sql += " ORDER BY m.date DESC LIMIT ?"
    args.append(limit)
    return db.execute(sql, args).fetchall()


def chat_ids(db) -> set[int]:
    return {r[0] for r in db.execute("SELECT id FROM chats")}


def coverage(db) -> tuple[int, int | None]:
    """Number of messages and the oldest date the archive covers."""
    n = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    since = db.execute("SELECT MAX(since) FROM chats").fetchone()[0]
    return n, since


def stats(db) -> dict:
    n, since = coverage(db)
    size = sum(p.stat().st_size for p in archive_file().parent.glob(archive_file().name + "*"))
    top = db.execute(
        "SELECT c.title, COUNT(*) n, SUM(LENGTH(m.text)) chars FROM messages m JOIN chats c ON c.id = m.chat_id "
        "GROUP BY m.chat_id ORDER BY n DESC").fetchall()
    media = db.execute("SELECT COUNT(*) FROM messages WHERE media != ''").fetchone()[0]
    return {
        "messages": n, "with_media": media, "chats": db.execute("SELECT COUNT(*) FROM chats").fetchone()[0],
        "since": datetime.fromtimestamp(since, timezone.utc).astimezone() if since else None,
        "days": get_days(db), "bytes": size,
        "text_chars": sum(r["chars"] or 0 for r in top), "top": [tuple(r) for r in top],
    }
