#!/usr/bin/env sh
# Shared uv discovery helper for AGY plugin start_mcp.sh launchers.
# Usage: agy_discover_uv <plugin-display-name>

agy_discover_uv() {
  _plugin_name="${1:?plugin name required}"
  UV="$(command -v uv || true)"
  if [ -z "$UV" ]; then
    # Desktop clients can launch with the system PATH, even when uv is installed for the user.
    for _candidate in \
      "${XDG_BIN_HOME:-$HOME/.local/bin}/uv" \
      "${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}/shims/uv" \
      /opt/homebrew/bin/uv \
      /usr/local/bin/uv; do
      if [ -x "$_candidate" ]; then
        UV="$_candidate"
        export PATH="${_candidate%/*}:$PATH"
        break
      fi
    done
  fi
  if [ -z "$UV" ]; then
    echo "$_plugin_name requires uv. Install uv in your user bin directory, or add it to Antigravity's PATH." >&2
    exit 127
  fi
  for _tool_dir in "${XDG_BIN_HOME:-$HOME/.local/bin}" "${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}/shims"; do
    case ":$PATH:" in
      *":$_tool_dir:"*) ;;
      *) if [ -d "$_tool_dir" ]; then export PATH="$_tool_dir:$PATH"; fi ;;
    esac
  done
}
