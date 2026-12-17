"""Command line: tg-readonly-mcp [setup|serve|status|login-phone|logout]."""

from __future__ import annotations

import argparse
import asyncio
import sys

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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tg-readonly-mcp", description="Read-only Telegram search for AI assistants (MCP).")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("setup", help="open the setup wizard in the browser (default)")
    s.add_argument("--no-browser", action="store_true")
    s.add_argument("--port", type=int)
    sub.add_parser("serve", help="run the MCP server over stdio (AI apps call this)")
    sub.add_parser("status", help="show what is configured")
    sub.add_parser("login-phone", help="sign in in the terminal with phone number instead of QR")
    sub.add_parser("logout", help="end the Telegram session and delete it")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        from .server import run
        run()
        return 0
    if args.cmd == "status":
        return asyncio.run(_status())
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
