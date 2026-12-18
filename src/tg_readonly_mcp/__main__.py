"""Command line: tg-readonly-mcp [setup|serve|status|archive|paper|login-phone|logout]."""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime

from . import __version__


async def _status() -> int:
    from . import clients
    from .core import blacklist_file, data_dir, load_credentials, load_session, make_client

    print(f"Data folder: {data_dir()}")
    print(f"API key:     {'saved' if load_credentials() else 'missing'}")
    signed = False
    if load_session() and load_credentials():
        client = make_client(load_session())
        await client.connect()
        signed = await client.is_user_authorized()
        await client.disconnect()
    print(f"Telegram:    {'signed in' if signed else 'not signed in'}")
    print(f"Blacklist:   {blacklist_file() if blacklist_file().exists() else 'empty'}")
    for a in clients.status():
        print(f"  {a['name']:<15} {'connected' if a['installed'] else '-'}")
    return 0 if signed else 1


async def _login_phone() -> int:
    """Fallback sign-in in the terminal: phone number, code and password."""
    from .core import make_client, save_session

    client = make_client(read_only=False)
    await client.start()
    save_session(client.session.save())
    await client.disconnect()
    print("Signed in. Session saved.")
    return 0


async def _logout() -> int:
    from .core import forget_session, load_session, make_client

    session = load_session()
    if session:
        client = make_client(session, read_only=False)
        await client.connect()
        await client.log_out()
    forget_session()
    print("Session ended in Telegram and deleted locally.")
    return 0


def _size(n: int) -> str:
    return f"{n / 1024:.0f} KB" if n < 1024 * 1024 else f"{n / 1024 / 1024:.1f} MB"


async def _archive(days: int | None, delete: bool) -> int:
    import time

    from . import archive

    if delete:
        print("Archive deleted." if archive.delete_archive() else "There is no archive.")
        return 0
    if days is not None:
        from .server import dialogs, media_kind, ready

        client, guard = await ready()
        started = time.time()
        res = await archive.sync(client, await dialogs(force=True), guard.allowed, days, media_kind,
                                 progress=lambda name: print(f"  {name}", flush=True))
        await client.disconnect()
        print(f"Synced {res.chats} chats, {res.added} new messages, {res.pruned} removed, "
              f"{time.time() - started:.0f} s.")
    db = archive.connect()
    if db is None:
        print("The archive is off. Turn it on with: tg-readonly-mcp archive --days 30")
        return 0
    try:
        st = archive.stats(db)
    finally:
        db.close()
    since = st["since"].strftime("%Y-%m-%d %H:%M") if st["since"] else "-"
    print(f"File:      {archive.archive_file()} ({_size(st['bytes'])})")
    print(f"Keeps:     {st['days']} days, since {since}")
    print(f"Messages:  {st['messages']} in {st['chats']} chats, {st['with_media']} with media, "
          f"{st['text_chars']} characters of text")
    for title, n, chars in st["top"][:15]:
        print(f"  {n:>6}  {title}")
    return 0


def _paper_stats() -> int:
    from . import paper

    ed = paper.get_edition()
    if ed is None:
        print("No editions yet.")
        return 0
    titles = {s["id"]: s["headline"] for s in ed["stories"]}
    print(f"Edition {ed['id']}, {datetime.fromtimestamp(ed['created']):%Y-%m-%d %H:%M}")
    print(f"{'shown':>6} {'opened':>6} {'sec':>5} {'links':>5}  story")
    stats = {r["story"]: r for r in paper.reading_stats(ed["id"])}
    for sid, headline in titles.items():
        r = stats.get(sid, {})
        print(f"{r.get('shown') or 0:>6} {r.get('opened') or 0:>6} {int(r.get('seconds') or 0):>5} "
              f"{r.get('clicks') or 0:>5}  {headline}")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tg-readonly-mcp", description="Read-only Telegram search for AI assistants (MCP).")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("setup", help="open the setup wizard in the browser (default)")
    s.add_argument("--no-browser", action="store_true")
    s.add_argument("--port", type=int)
    sub.add_parser("serve", help="run the MCP server over stdio (AI apps call this)")
    sub.add_parser("status", help="show what is configured")
    a = sub.add_parser("archive", help="local message archive: show it, fill it or delete it")
    a.add_argument("--days", type=int, help="keep the last N days; downloads what is missing")
    a.add_argument("--delete", action="store_true", help="delete the archive and turn it off")
    pp = sub.add_parser("paper", help="open the morning paper in the browser")
    pp.add_argument("--no-browser", action="store_true")
    pp.add_argument("--port", type=int)
    pp.add_argument("--stats", action="store_true", help="show what was opened in the latest edition")
    sub.add_parser("login-phone", help="sign in in the terminal with phone number instead of QR")
    sub.add_parser("logout", help="end the Telegram session and delete it")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        from .server import run
        run()
        return 0
    if args.cmd == "status":
        return asyncio.run(_status())
    if args.cmd == "archive":
        return asyncio.run(_archive(args.days, args.delete))
    if args.cmd == "paper":
        if args.stats:
            return _paper_stats()
        from .paper import serve as serve_paper
        try:
            asyncio.run(serve_paper(open_browser=not args.no_browser, port=args.port))
        except KeyboardInterrupt:
            pass
        return 0
    if args.cmd == "login-phone":
        return asyncio.run(_login_phone())
    if args.cmd == "logout":
        return asyncio.run(_logout())

    from .setup_app import serve
    try:
        asyncio.run(serve(open_browser=not getattr(args, "no_browser", False), port=getattr(args, "port", None)))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
