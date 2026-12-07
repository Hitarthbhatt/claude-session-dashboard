# Claude Session Dashboard

Find, resume, rename and clean up your [Claude Code](https://claude.com/claude-code) sessions from one terminal screen.

![The dashboard showing a list of demo sessions with a preview pane](docs/screenshot.png)

- **See everything:** every session from every project, with a preview of its prompts
- **Open anywhere:** resume in a new cmux, tmux, Ghostty, iTerm, Terminal, WezTerm, kitty or Alacritty window, or in the current terminal if none is available
- **Stay tidy:** rename, pin, bulk delete, and find empty sessions
- **Live:** the list refreshes every 2 seconds and stops when you close it
- **Local:** plain Python, no packages to install, no network calls, no background service

## Install

You need Python 3.8+ and Claude Code, on macOS or Linux.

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
| Inside Claude Code | `/session` (opens in a new terminal, uses a very short Claude reply) |
| Scripts, or if you have a `claude` alias | `claude-sessions`, `claude-sessions --list` |

### Keys

| Key | Action |
|---|---|
| `Enter` | Resume in a new terminal |
| `o` / `f` / `n` | Resume here / fork / new session in the same folder |
| `r` | Rename, with a normal movable cursor |
| `d` | Delete the selected or marked sessions (`Enter` confirms, `Esc` cancels) |
| `Space` / `a` / `u` / `E` | Mark / mark all shown / unmark all / mark empty sessions |
| `*` | Pin to the top |
| `v` / `x` / `c` | Read transcript / export as Markdown / copy the resume command |
| `/` / `p` / `s` | Search / switch project / switch sort order |
| `?` / `R` / `Esc` | Help / re-read everything / quit |

### Settings

| Variable | Effect |
|---|---|
| `SESSIONS_TERMINAL` | Prefer one terminal, for example `ghostty`, `iterm`, `terminal`, `tmux`, or `here` for the current one |
| `SESSIONS_THEME` | `light` or `dark`. Detected from your terminal by default |
| `CLAUDE_CONFIG_DIR` | Used if you keep Claude Code's files somewhere other than `~/.claude` |

## What setup.sh changes

- Copies the dashboard to `~/.claude/session-dashboard/`
- Adds `~/.local/bin/claude-sessions`
- Adds the `/session` command in `~/.claude/commands/session.md`
- Adds a marked `claude` function to your zsh, bash or fish config. Everything except `--session` goes straight to the real `claude`, and an existing `claude` alias keeps working. If you already define your own `claude` function, setup leaves it alone and you use `claude-sessions` instead. The first change to a file saves a copy next to it as `<name>.claude-sessions.bak` (removed again on uninstall when the file is back to what it was)
- For bash, also makes login shells (every macOS terminal tab) load `~/.bashrc`, using your existing login file
- If `CLAUDE_CONFIG_DIR` is set when you run setup, the installed command remembers it
- Checks everything first. If something is wrong, for example a damaged marker block or a read-only config file, it explains and changes nothing

Run it again to update. To remove it all, run `./setup.sh --uninstall`. Your sessions are never touched,.

## Good to know

- **Deleting is permanent.** It removes the session's file and its own folder, never your project memory.
- Claude Code stores sessions in an undocumented format, so a future release could break parts of this.
- Claude Code also has a built-in `/session` for cloud sessions. In local sessions, this one is used.

## Development

```bash
python3 -m unittest discover tests
```

Tests use a temporary folder and never read your real sessions.

## License

[MIT](LICENSE). Unofficial project, not affiliated with or endorsed by Anthropic.
