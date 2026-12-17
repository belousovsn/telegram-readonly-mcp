"""Registering the server in AI apps that speak MCP."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

SERVER_NAME = "telegram-readonly"
HOME = Path.home()
SYSTEM = platform.system()


def server_command() -> tuple[str, list[str]]:
    return sys.executable, ["-m", "tg_readonly_mcp", "serve"]


def manual_snippet() -> str:
    cmd, args = server_command()
    return json.dumps({"mcpServers": {SERVER_NAME: {"command": cmd, "args": args}}}, indent=2)


def _app_config_dir(app: str) -> Path:
    if SYSTEM == "Windows":
        return Path(os.environ.get("APPDATA", HOME / "AppData/Roaming")) / app
    if SYSTEM == "Darwin":
        return HOME / "Library/Application Support" / app
    return Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / app


def _claude_desktop_file() -> Path:
    regular = _app_config_dir("Claude") / "claude_desktop_config.json"
    if SYSTEM == "Windows" and not regular.parent.exists():
        # Microsoft Store build keeps its config inside the package folder
        packages = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData/Local")) / "Packages"
        for p in sorted(packages.glob("Claude_*")) if packages.exists() else []:
            candidate = p / "LocalCache/Roaming/Claude/claude_desktop_config.json"
            if candidate.parent.exists():
                return candidate
    return regular


def _backup(path: Path) -> None:
    bak = path.with_name(path.name + ".bak-tg-readonly")
    if path.exists() and not bak.exists():
        shutil.copy2(path, bak)


def _read_json(path: Path) -> dict:
    if not path.exists() or not path.read_text(encoding="utf-8").strip():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: dict) -> None:
    _backup(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


@dataclass
class Target:
    key: str
    name: str
    path: Callable[[], Path]
    detect: Callable[[], bool]
    section: str = "mcpServers"
    entry_type: str | None = None  # VS Code and Claude Code want "type": "stdio"

    def entry(self) -> dict:
        cmd, args = server_command()
        e = {"command": cmd, "args": args}
        if self.entry_type:
            e = {"type": self.entry_type, **e}
        return e

    def installed(self) -> bool:
        """True only if the app points at this very installation (an old path counts as not installed)."""
        try:
            e = _read_json(self.path()).get(self.section, {}).get(SERVER_NAME) or {}
        except (OSError, ValueError):
            return False
        cmd, args = server_command()
        return e.get("command") == cmd and e.get("args") == args

    def present(self) -> bool:
        try:
            return SERVER_NAME in _read_json(self.path()).get(self.section, {})
        except (OSError, ValueError):
            return False

    def install(self) -> None:
        data = _read_json(self.path())
        data.setdefault(self.section, {})[SERVER_NAME] = self.entry()
        _write_json(self.path(), data)

    def uninstall(self) -> None:
        data = _read_json(self.path())
        if data.get(self.section, {}).pop(SERVER_NAME, None) is not None:
            _write_json(self.path(), data)


class ClaudeCodeTarget(Target):
    """Uses the `claude` CLI when it is there: it edits ~/.claude.json safely while Claude Code runs."""

    def install(self) -> None:
        exe = shutil.which("claude")
        if not exe:
            return super().install()
        cmd, args = server_command()
        subprocess.run([exe, "mcp", "remove", "--scope", "user", SERVER_NAME], capture_output=True)
        subprocess.run([exe, "mcp", "add", "--scope", "user", SERVER_NAME, "--", cmd, *args],
                       check=True, capture_output=True)

    def uninstall(self) -> None:
        exe = shutil.which("claude")
        if not exe:
            return super().uninstall()
        subprocess.run([exe, "mcp", "remove", "--scope", "user", SERVER_NAME], capture_output=True)


class CodexTarget(Target):
    """~/.codex/config.toml, edited as text: one [mcp_servers.telegram-readonly] section."""

    _HEADER = re.compile(rf"^\[mcp_servers\.{re.escape(SERVER_NAME)}\]\s*$", re.M)

    def _text(self) -> str:
        p = self.path()
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def installed(self) -> bool:
        m = self._HEADER.search(self._text())
        return bool(m) and f"command = '{server_command()[0]}'" in self._text()[m.end():m.end() + 1000]

    def present(self) -> bool:
        return bool(self._HEADER.search(self._text()))

    def _without(self, text: str) -> str:
        m = self._HEADER.search(text)
        if not m:
            return text
        nxt = re.compile(r"^\[", re.M).search(text, m.end())
        return text[:m.start()] + (text[nxt.start():] if nxt else "")

    def install(self) -> None:
        cmd, args = server_command()
        quoted = ", ".join(f"'{a}'" for a in args)
        block = f"[mcp_servers.{SERVER_NAME}]\ncommand = '{cmd}'\nargs = [{quoted}]\n"
        text = self._without(self._text()).rstrip()
        p = self.path()
        _backup(p)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text((text + "\n\n" if text else "") + block, encoding="utf-8")

    def uninstall(self) -> None:
        text = self._text()
        if self._HEADER.search(text):
            _backup(self.path())
            self.path().write_text(self._without(text).rstrip() + "\n", encoding="utf-8")


TARGETS: list[Target] = [
    Target("claude_desktop", "Claude Desktop", _claude_desktop_file,
           lambda: _claude_desktop_file().parent.exists()),
    ClaudeCodeTarget("claude_code", "Claude Code", lambda: HOME / ".claude.json",
                     lambda: (HOME / ".claude.json").exists() or bool(shutil.which("claude")),
                     entry_type="stdio"),
    Target("cursor", "Cursor", lambda: HOME / ".cursor/mcp.json", lambda: (HOME / ".cursor").exists()),
    Target("vscode", "VS Code", lambda: _app_config_dir("Code") / "User/mcp.json",
           lambda: (_app_config_dir("Code") / "User").exists(), section="servers", entry_type="stdio"),
    Target("gemini", "Gemini CLI", lambda: HOME / ".gemini/settings.json", lambda: (HOME / ".gemini").exists()),
    CodexTarget("codex", "Codex", lambda: HOME / ".codex/config.toml", lambda: (HOME / ".codex").exists()),
]


def status() -> list[dict]:
    return [
        {"key": t.key, "name": t.name, "detected": t.detect(), "installed": t.installed(),
         "outdated": t.present() and not t.installed(), "path": str(t.path())}
        for t in TARGETS
    ]


def apply(selected: set[str]) -> list[dict]:
    """Adds the server to the selected apps and removes it from the others. Returns per-app errors."""
    errors = []
    for t in TARGETS:
        try:
            if t.key in selected:
                t.install()
            elif t.present():
                t.uninstall()
        except Exception as e:  # noqa: BLE001 - reported to the user as is
            errors.append({"key": t.key, "name": t.name, "error": str(e)})
    return errors
