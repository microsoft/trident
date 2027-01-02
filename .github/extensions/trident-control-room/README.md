# Trident Control Room

Trident Control Room is a Copilot app extension that shows the agent sessions working on
this repository: local sessions on this machine and Copilot cloud tasks. It opens as a
canvas in the Copilot app and as a full page in a browser. Its look is a port of the
Magrathea panel; Products is reserved for later.

## Pages

- **Overview**: what is working, what needs input, open sessions, active factories,
  cloud tasks and source health, with the sessions that need input first.
- **Agents**: every session with filters, grouping, state, agent, model and branch. A
  drawer shows details; the Session page shows the transcript after **Show transcript**.
- **Factories**: factory runs (a session whose top-level agent is a factory supervisor),
  with their stage from the factory's `status.md`, members and timeline.
- **Sources**: each source's condition, how to fix it, when it was last read, how often
  it is read and what it can do.
- **Settings**: theme, **Allow transcripts**, refresh interval and the version.
- **New session** (full view only): starts a Copilot CLI session in a new worktree.

## Sources

Sources are pluggable. Each declares its capabilities, and the UI shows controls from
those capabilities only, never from which source supplied a row.

| Source | Reads | Notes |
|---|---|---|
| Local sessions | `~/.copilot/session-state` | Sessions whose `origin` is this repository. |
| Agency | `agency hub list-local-sessions` | Optional; refines a session's origin, never adds sessions. |
| Copilot cloud | `gh api /agents/repos/<owner>/<repo>/tasks` | Uses the active `gh` account. |

GitHub limits the Copilot tasks API per account, and other tools on the same account
share that limit. The cloud source reads the task list about once a minute, right after
the limit resets, and fetches a task's details only when you open it. When it is rate
limited, it keeps the last rows and Sources shows when it will try again.

## Creating sessions

**New session** creates a worktree from the chosen base branch next to this checkout's
other worktrees and runs `agency copilot --session-id <id> -p <prompt>` there, after a
confirmation dialog. The session runs with file reads and writes, shell commands and web
access denied, and with every configured MCP server disabled. With the
app setting **Show Copilot CLI Session** on, it appears in the app sidebar because the
worktree is in a location the app already knows. The request is confirmed once the
session appears in local session state. **Stop** ends only the process it started, and
**Remove** runs `git worktree remove` without `--force`.

Prompts are never written to disk by the Control Room.

## Running it

In the Copilot app, reload extensions in a session for this repository and open the
`trident-control-room` canvas. The canvas shows the reduced view; use **Open full view
in browser** for the full view.

Outside the app:

```sh
node .github/extensions/trident-control-room/standalone.mjs      # full view, prints its URL
node .github/extensions/trident-control-room/test/ui/demo-server.mjs   # fixture data
```

Tests:

```sh
node --test ".github/extensions/trident-control-room/**/*.test.mjs"
```

## Security

The server listens on a loopback address only and serves two URLs, each with its own
random token:

- The **full view** shows titles and transcripts (when allowed) and can create, stop and
  remove sessions. State-changing requests need a per-server CSRF value and a JSON body.
- The **reduced view** blanks titles and refuses transcript and state-changing routes.

The canvas URL is visible to the model, so the canvas always gets the reduced view. Its
**Open full view in browser** button asks the server to open the full view in the system
browser; the full URL and token never reach the reduced page or the model. The canvas
agent actions (`get_sessions`, `get_session`, `refresh`) return keys, states, origins and
timestamps only.

**Allow transcripts** is off whenever the server starts. Closing the last canvas panel
stops the server. The page uses a strict content security policy; the app injects two
inline styles that the policy blocks, and the page still renders correctly.

## Third-party code

`ui/vendor/daisyui/` is a vendored, checksummed copy of daisyUI with its license. Files
derived from the Magrathea panel name their source in a header. `.gitattributes` keeps
the vendored files byte-for-byte across checkouts.