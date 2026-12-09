import type { Register } from 'claude-code'

// Finds claude-sessions on PATH, else where setup.sh puts it.
const LAUNCH =
  'bin="$(command -v claude-sessions 2>/dev/null || echo "$HOME/.local/bin/claude-sessions")"; exec "$bin" --launch'

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    try {
      await $.command.register({
        name: 'session',
        description: 'Open the session dashboard in a new terminal (runs at once, even mid-reply)',
        immediate: true,
      })
    } catch (err) {
      $.ui.toast(`session-dashboard: /session not registered: ${String(err)}`)
    }
    return started
  })

  // Answers on its own: nothing goes to the model and the running reply is untouched.
  on('command.run', { command: 'session' }, async $ => {
    try {
      const r = await $.process.run(['/bin/sh', '-c', LAUNCH], { timeoutMs: 20000 })
      const out = (r.stdout + r.stderr).trim()
      return {
        text: out || (r.exitCode === 0 ? 'Session dashboard opened.' : `claude-sessions exited with ${r.exitCode}`),
        isTextDisplayOnly: true,
      }
    } catch (err) {
      return { text: `Could not open the session dashboard: ${String(err)}`, isTextDisplayOnly: true }
    }
  })
}
