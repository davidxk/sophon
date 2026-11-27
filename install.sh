#!/usr/bin/env bash
# Symlink sophon into ~/.local/bin (or $1) and print the shell-integration line.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
bin="${1:-$HOME/.local/bin}"
mkdir -p "$bin"
ln -sf "$here/bin/sophon" "$bin/sophon"
echo "installed: $bin/sophon -> $here/bin/sophon"
case ":$PATH:" in *":$bin:"*) ;; *) echo "note: $bin is not on your PATH";; esac
command -v claude >/dev/null || echo "note: 'claude' CLI not found - needed for the LLM steps (or use --no-llm)"
command -v wallfacer >/dev/null && echo "wallfacer found: will be used for session discovery" \
  || echo "wallfacer not found: scanning ~/.claude, ~/.codex, ~/.cursor directly"
echo
echo "Optional (recommended) - keep the cd after resuming; add to ~/.bashrc or ~/.zshrc:"
echo "  source \"$here/shell/sophon.bash\""
