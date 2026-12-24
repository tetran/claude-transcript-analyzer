"""analyzer/builtin_commands.py — 利用状況として数えない Claude Code の組み込みコマンド (Issue #147)

出典 (2026-12-24 時点):
- https://code.claude.com/docs/en/commands の全行と、説明文にある別名
- 上の一覧に無い別名: /plugins と /marketplace は
  https://code.claude.com/docs/en/plugins/cli-reference に記載がある。
  別名は個別ページにだけ書かれることがあるので、更新時は
  https://code.claude.com/docs/llms.txt の全ページを "alias" で検索する

同梱の Skill / Workflow とその別名は、利用状況の対象なのでここに入れない。
次の 3 つは一覧に **Skill** の印が無いが、説明文から同梱 Skill と分かるので同じ扱いにする。
- /plugin-authoring: 組み込みプラグインの skill
- /ship:review, /ultrareview: /code-review の別名

削除済みのコマンドは、古い版では打てるので残す。
"""

_BUILTINS = frozenset([
    "/access", "/add-dir", "/advisor", "/agents", "/artifacts", "/auto-mode-setup",
    "/autocompact", "/autofix-pr", "/background", "/big-bets", "/branch", "/btw", "/buddy",
    "/bug", "/cd", "/changelog", "/chrome", "/clear", "/color", "/compact", "/config",
    "/context", "/copy", "/desktop", "/diff", "/effort", "/exit", "/export", "/fast",
    "/feedback", "/focus", "/fork", "/goal", "/heapdump", "/help", "/hooks", "/ide",
    "/import", "/init", "/insights", "/install-github-app", "/install-slack-app",
    "/keybindings", "/list-agents", "/login", "/logout", "/mcp", "/memory", "/mobile",
    "/model", "/notifications", "/output-style", "/passes", "/permissions", "/plan",
    "/plugin", "/powerup", "/privacy-settings", "/project", "/radio", "/rate-limit-options",
    "/recap", "/reload-plugins", "/reload-skills", "/remote-control", "/remote-env",
    "/rename", "/restart", "/resume", "/rewind", "/sandbox", "/schedule", "/scroll-speed",
    "/security-review", "/setup-bedrock", "/setup-vertex", "/skill-doctor", "/skills",
    "/status", "/statusline", "/stickers", "/stop", "/subtask", "/tags", "/tasks",
    "/team-onboarding", "/teleport", "/terminal-setup", "/theme", "/tui", "/upgrade",
    "/usage", "/usage-credits", "/voice", "/web-setup", "/workflows",
])

_ALIASES = frozenset([
    "/allowed-tools",         # /permissions
    "/android", "/ios",       # /mobile
    "/app",                   # /desktop
    "/bashes",                # /tasks
    "/bg",                    # /background
    "/checkpoint", "/undo",   # /rewind
    "/continue",              # /resume
    "/cost", "/stats",        # /usage
    "/extra-usage",           # /usage-credits の旧名
    "/marketplace", "/plugins",  # /plugin
    "/new", "/reset",         # /clear
    "/peers",                 # /list-agents
    "/quit",                  # /exit
    "/rc",                    # /remote-control
    "/release-notes",         # /changelog
    "/routines",              # /schedule
    "/settings",              # /config
    "/share",                 # /bug
    "/tp",                    # /teleport
    "/update",                # /restart
])

_REMOVED = frozenset(["/design-login", "/pr-comments", "/ultraplan", "/vim"])

BUILTIN_COMMANDS = _BUILTINS | _ALIASES | _REMOVED
