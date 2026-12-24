"""analyzer/builtin_commands.py — 利用状況として数えない Claude Code の組み込みコマンド"""

BUILTIN_COMMANDS = frozenset([
    "/exit", "/clear", "/help", "/compact", "/mcp", "/config",
    "/model", "/resume", "/context", "/skills", "/hooks", "/fast",
])
