# Telegram read-only search for AI assistants

[Русская версия](README.ru.md)

tg-readonly-mcp lets an AI assistant search and read the Telegram groups and channels you are a member of. You can ask questions like "find the latest post about board game nights in my channels" or "what did the housing chat say about rent in December", and the assistant answers with quotes and links to the messages.

The tool is an MCP server. MCP (Model Context Protocol) is an open standard that AI apps use to call outside tools, so the same server works in Claude Desktop, Claude Code, Cursor, VS Code, Codex and Gemini CLI. The setup wizard adds it to any of these apps for you.

The tool only reads. It can't send, edit, delete, react, join or leave chats, and it never sees private chats, bots or Saved Messages.

## Install

You need a computer with Windows, macOS or Linux, and Telegram on your phone. You don't need Python, because the installer brings everything it needs.

First, run one command.

Windows, in PowerShell:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/belousovsn/telegram-readonly-mcp/main/install.ps1 | iex"
```

macOS or Linux, in Terminal:

```sh
curl -LsSf https://raw.githubusercontent.com/belousovsn/telegram-readonly-mcp/main/install.sh | sh
```

Second, follow the setup wizard, which opens in your browser. It has four steps:

1. Create a personal Telegram API key on my.telegram.org. The wizard shows what to type in each field of the form, and you paste two values back.
2. Sign in by scanning a QR code with Telegram on your phone, in Settings, Devices, Link Desktop Device. If your account has a cloud password, the wizard asks for it.
3. Tick the AI apps that should get the tool.
4. Optionally, tick folders, groups and channels that the AI should never see.

Third, restart the AI app.

You can open the wizard again at any time with `tg-readonly-mcp setup`, e.g., to hide more chats or connect another app.

## Folders, topics and the local archive

The assistant can search all chats at once or only some of them. It narrows a search in three ways:

- By your Telegram folders. If you keep chats in folders such as "Work" or "Yerevan", the assistant sees them and can search one folder.
- By topics. Ask the assistant to sort your chats by topic. It reads recent messages of each chat, suggests one to three topics and a one-line description for each chat, and saves the ones you agree with to `~/.tg-readonly-mcp/profile.json`. After that, a question about running goes only to the chats with the topic "running".
- By chats that you name.

The tool takes the list of chats from Telegram on the fly. A chat you join shows up within two minutes. A chat you leave disappears from search and from the archive. If you rejoin it, it comes back with its old topics, and the archive downloads its messages again. When you join chats that have no topic yet, the assistant offers to sort them.

The local archive is optional. Turn it on with `tg-readonly-mcp archive --days 30`, and the tool downloads the text of the last 30 days from all visible chats into `~/.tg-readonly-mcp/archive.sqlite3`. For a message with a photo, video or file, the archive keeps a label such as "voice 0:27" and the message id, but not the file. The assistant downloads the file from Telegram when you ask for it. With the archive on:

- Search finds other forms of a word: "apartment" also finds "apartments", and "квартира" also finds "квартиры".
- Before a search, at most once in 5 minutes, the tool adds new messages to the archive. It asks Telegram only about chats that have new messages.
- Messages older than the set number of days are deleted from the archive.
- For older messages the assistant can still search Telegram directly.

`tg-readonly-mcp archive` shows the size of the archive, and `tg-readonly-mcp archive --delete` deletes it and turns it off. Messages edited or deleted in Telegram after they reached the archive stay in the archive as they were.

## Morning paper

The morning paper is a page with the main stories of the last day from your chats, built from the local archive. Ask the assistant to make the paper. It reads the messages of the last 24 hours, groups them into 8 to 20 stories across chats and writes a headline, a short summary and key points for each. A story about the same news in three channels becomes one story. Each story lists the messages it is based on, with links to them in Telegram. Stories you need to act on soon, such as a sign-up with few places left, are listed at the top.

When several channels see the same news differently, the story says how each of them sees it. For a story the assistant can also read the comments under its main post and quote the 1 to 3 comments with the most reactions. The number of comments doesn't matter: a post with 10 comments and a post with 1000 are treated the same. Comments are read with the `read_comments` tool, which works even if you are not in the channel's discussion group.

For medium and large stories the assistant looks at the photos in their posts with the `paper_photos` tool and can choose one. The page then shows the headline on that photo. A story stays plain text when its photos show something else or have text, a logo or a chart on them. The chosen photos are saved in `~/.tg-readonly-mcp/paper_photos`, and a photo is deleted once none of the last 30 editions uses it.

Run `tg-readonly-mcp paper` to open the page in the browser. It works on 127.0.0.1, so only your computer can open it, and it closes after 30 minutes without reading.

The page records which stories you saw, which you opened, how long you read them and which sources you followed, in `~/.tg-readonly-mcp/paper.sqlite3`. This version doesn't learn from the record yet. `tg-readonly-mcp paper --stats` shows the record for the latest edition.

## How safe it is for the account owner

The tool connects to Telegram the same way Telegram Desktop does, as a separate device of your account. The device shows up in Telegram under Settings, Devices as "AI read-only search", and you can end it there at any time. After you end it, the tool has no access until you sign in again.

Read-only access is enforced in code, so it does not depend on the AI behaving well. The client has a fixed list of 18 Telegram API methods it is allowed to call, and each of them either reads data or keeps the connection working (see `ALLOWED_REQUESTS` in [core.py](src/tg_readonly_mcp/core.py)). Any other request, e.g., sending a message, marking a chat as read or changing your online status, is refused before it leaves your computer, and tests check that.

Private chats stay closed in two ways. Global search asks Telegram for results from groups only and from channels only, so it doesn't request private chats at all. On top of that, every result and every chat lookup goes through a filter that drops private chats, bots, Saved Messages and anything in your blacklist.

Your normal use of Telegram doesn't change. Messages aren't marked as read, unread counters stay as they were, channel view counters don't grow, and your online status isn't touched.

Some things stay your responsibility:

- The file `~/.tg-readonly-mcp/session.txt` gives full access to your account, the same as a signed-in device. Treat it like a password, and don't copy it, share it or commit it to Git. The API key in `config.json` next to it is also personal. If you turn on the archive, `archive.sqlite3` holds the text of your chats, so treat it like the chats themselves.
- The tool sends messages it finds only to the AI app that asked for them. The AI app then sends them to its model provider, e.g., Anthropic, OpenAI or Google, under that provider's privacy terms. If the AI app runs a local model, nothing leaves your computer.
- Telegram can restrict accounts that use unofficial clients. Telegram doesn't publish its rules, and restrictions mostly hit spam and mass actions such as bulk messaging or joining many chats. This tool only reads, keeps requests moderate and waits when Telegram asks it to slow down, so the risk is low but not zero. If you suspect a restriction, message @SpamBot in Telegram to check.

The setup wizard is a local web page at 127.0.0.1 that only your computer can open. The page needs a one-time token from its link, and it stops when you close the wizard.

## Limitations

- Without the archive, Telegram search matches whole words and word beginnings, with no stemming. A search for "apartment" may miss "apartments", so the assistant sometimes has to try several word forms. The archive finds word forms but not irregular ones such as "сдаю" and "сдам". Neither of them searches by meaning.
- The tool sees only chats in your chat list, archive included. It doesn't search public channels you haven't joined.
- It reads message text and captions. On request it downloads a photo, video, voice message or file from one message into the folder `Downloads/Telegram read-only`. The assistant can look at photos and at the preview frame of a video, but it can't listen to voice messages or watch videos.
- A search returns at most 100 messages, and one read returns at most 200.
- If a hidden folder uses the rules "exclude read", "exclude muted" or "exclude archived", the tool ignores those rules and hides every chat that would otherwise match the folder, so it hides more rather than less.

## Commands

| Command | What it does |
|---|---|
| `tg-readonly-mcp setup` | Opens the setup wizard. |
| `tg-readonly-mcp status` | Shows what is configured and which apps are connected. |
| `tg-readonly-mcp archive --days 30` | Turns on the local archive, or changes how many days it keeps, and downloads what is missing. |
| `tg-readonly-mcp archive` | Shows the size of the archive and the chats with the most messages. |
| `tg-readonly-mcp archive --delete` | Deletes the archive and turns it off. |
| `tg-readonly-mcp paper` | Opens the latest edition of the morning paper in the browser. |
| `tg-readonly-mcp paper --stats` | Shows which stories of the latest edition were shown, opened and read. |
| `tg-readonly-mcp logout` | Ends the Telegram session and deletes it from the computer. |
| `tg-readonly-mcp login-phone` | Signs in in the terminal with phone number and code, if QR login doesn't work for you. |
| `tg-readonly-mcp serve` | Runs the MCP server. AI apps call this command, and you don't need to run it yourself. |

## Uninstall

First, run `tg-readonly-mcp logout`. Second, open `tg-readonly-mcp setup` and untick all apps in step 3, then save. Third, run `uv tool uninstall tg-readonly-mcp` and delete the folder `~/.tg-readonly-mcp`.

## Development

```sh
uv sync
uv run pytest
uv run tg-readonly-mcp setup
```

Set `TG_READONLY_MCP_HOME` to a test folder to keep test settings apart from your real ones. `TG_READONLY_MCP_DOWNLOADS` changes the folder for downloaded files.

The tools the AI gets are in [server.py](src/tg_readonly_mcp/server.py), the filter and the list of allowed requests are in [core.py](src/tg_readonly_mcp/core.py), the wizard is in [setup_app.py](src/tg_readonly_mcp/setup_app.py) and [wizard.html](src/tg_readonly_mcp/wizard.html), and app registration is in [clients.py](src/tg_readonly_mcp/clients.py).

License: MIT.
