# Claude Session Dashboard

Find, resume, rename and clean up your [Claude Code](https://claude.com/claude-code) sessions from one terminal screen.

![The dashboard showing a list of demo sessions with a preview pane](docs/screenshot.png)

- **See everything:** every session from every project, with a preview of its prompts
- **Open in place:** a chat takes over the dashboard's own tab, so no dashboard is left behind
- **Works in your terminal:** `/session` opens the dashboard in a new cmux, tmux, Ghostty, iTerm, Terminal, WezTerm, kitty or Alacritty window
- **Stay tidy:** rename, pin, bulk delete, and find empty sessions
- **Live:** the list refreshes every 2 seconds and stops when you close it
- **Local:** plain Python, no packages to install, no network calls, no background service

## Install

You need Python 3.8+ and Claude Code, on macOS or Linux. On Windows, use WSL and run Claude Code inside it; native Windows is not supported yet.

One line, no clone needed:

```bash
curl -fsSL https://raw.githubusercontent.com/Hitarthbhatt/claude-session-dashboard/main/setup.sh | bash
```

Or from a clone, if you want to read the code first:

```bash
git clone https://github.com/Hitarthbhatt/claude-session-dashboard.git
cd claude-session-dashboard
./setup.sh
```

Open a new terminal and run:

```bash
claude --session
```

### Let your AI do it

Paste this into Claude Code or another coding agent:

```text
Install the Claude Session Dashboard for me from
https://github.com/Hitarthbhatt/claude-session-dashboard

1. Clone it into a folder I can keep, or pull if it is already there.
2. Read setup.sh and sessions_tui.py before running anything. Tell me briefly
   what they will change on my machine, and stop if something looks unsafe.
3. Run ./setup.sh. If it prints a warning or an error, explain it and fix the
   cause. Do not delete or overwrite my existing config to get past it.
4. Check it worked: run `~/.local/bin/claude-sessions --version`, and confirm that
   the `claude --session` function is in my shell config and that session.md is in
   the commands folder of my Claude config directory.
5. Do not open, rename or delete any of my sessions.
6. Finish by telling me how to open the dashboard and the five most useful keys.
```

## Use

| Where | Command |
|---|---|
| Any terminal | `claude --session` |
| Inside Claude Code | `/session` (opens in a new terminal at once, even while Claude is working; uses no tokens; goes to the open dashboard if there is one) |
| Scripts, or if you have a `claude` alias | `claude-sessions`, `claude-sessions --list` |

### Keys

| Key | Action |
|---|---|
| `Enter` or `o` | Resume in this tab; the chat replaces the dashboard |
| `f` / `n` | Fork / new session in the same folder, also in this tab |
| `r` | Rename, with a normal movable cursor |
| `d` | Delete the selected or marked sessions (`Enter` confirms, `Esc` or any other typed key cancels) |
| `Space` / `a` / `u` / `E` | Mark / mark all shown / unmark all / mark empty sessions (`d` only deletes marks you can see) |
| `*` | Pin to the top |
| `v` / `x` / `c` | Read transcript / export as Markdown / copy the resume command |
| `/` / `p` / `s` | Search / switch project / switch sort order |
| `?` / `R` / `Esc` | Help / re-read everything / quit (`Esc` clears a search first) |

### Settings

| Variable | Effect |
|---|---|
| `SESSIONS_TERMINAL` | The terminal `/session` opens the dashboard in, for example `ghostty`, `iterm`, `terminal` or `tmux` |
| `SESSIONS_THEME` | `light` or `dark`. Detected from your terminal by default |
| `CLAUDE_CONFIG_DIR` | Used if you keep Claude Code's files somewhere other than `~/.claude` |

## What setup.sh changes

- Copies the dashboard to `~/.claude/session-dashboard/` (or `$CLAUDE_CONFIG_DIR/session-dashboard/`; the installed command remembers that folder)
- Adds `~/.local/bin/claude-sessions`
- Adds `/session` as a small Claude Code plugin, so it runs at once even mid-reply. On Claude Code older than 2.1.275, or without network, it adds `~/.claude/commands/session.md` instead, which waits for the current reply to end and uses a very short Claude reply. To add only the plugin:

  ```
  /plugin install session-dashboard --marketplace Hitarthbhatt/claude-session-dashboard
  ```
- Adds a marked `claude` function to your zsh, bash or fish config, after saving the original once as `<file>.claude-sessions.bak`. Everything except `--session` goes straight to the real `claude`. If you already have a `claude` alias or function, yours is kept and only `claude-sessions` works. On macOS with bash, a small marked block is added to your login file so it reads `.bashrc`

Run it again to update (your pins are kept). It checks everything before changing anything, and refuses to touch a config file whose start and end markers are damaged. To remove it all, run `./setup.sh --uninstall` (without a clone: `curl -fsSL https://raw.githubusercontent.com/Hitarthbhatt/claude-session-dashboard/main/setup.sh | bash -s -- --uninstall`). Your sessions are never touched.

## Good to know

- Only one `/session` dashboard opens at a time. `/session` brings the open one to the front. In Terminal, iTerm, cmux, tmux, WezTerm and kitty (with remote control on) it also switches to the dashboard's tab; in other terminals it marks the tab with a bell and a notification.
- **Deleting is permanent.** It removes the session's file and its own folder, never your project memory. Pasting text into the dashboard never confirms a delete.
- Claude Code stores sessions in an undocumented format, so a future release could break parts of this.
- Claude Code also has a built-in `/session` for cloud sessions. In local sessions, this one is used.

## Development

```bash
python3 -m unittest discover tests
```

Tests use a temporary folder and never read your real sessions.

## License

[MIT](LICENSE). Unofficial project, not affiliated with or endorsed by Anthropic.
