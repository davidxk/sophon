# sophon shell integration (bash/zsh). Source from ~/.bashrc or ~/.zshrc:
#   source /path/to/sophon/shell/sophon.bash
# Makes the jump run in *this* shell, i.e. literally `cd <dir> && claude --resume <id>`,
# so you stay in that directory after the agent exits, and the command lands in history.
sophon() {
  local f rc cmd
  f=$(mktemp "${TMPDIR:-/tmp}/sophon.XXXXXX") || return 1
  SOPHON_CMD_FILE="$f" command sophon "$@"
  rc=$?
  if [ $rc -eq 0 ] && [ -s "$f" ]; then
    cmd=$(cat "$f"); rm -f "$f"
    if [ -n "$BASH_VERSION" ]; then history -s "$cmd"; elif [ -n "$ZSH_VERSION" ]; then print -s -- "$cmd"; fi
    eval "$cmd"
  else
    rm -f "$f"; return $rc
  fi
}
