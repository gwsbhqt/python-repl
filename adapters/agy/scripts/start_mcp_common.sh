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
  _mise_dir="${MISE_DATA_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mise}"
  _local_bin="${XDG_BIN_HOME:-$HOME/.local/bin}"
  for _tool_dir in /usr/local/bin /opt/homebrew/sbin /opt/homebrew/bin "$_mise_dir/shims" "$_local_bin"; do
    case ":$PATH:" in
      *":$_tool_dir:"*) ;;
      *) if [ -d "$_tool_dir" ]; then export PATH="$_tool_dir:$PATH"; fi ;;
    esac
  done
  if command -v mise >/dev/null 2>&1; then
    case ":$PATH:" in
      *":$_mise_dir/installs/"*) ;;
      *)
        _mise_env="$(mise env -s bash 2>/dev/null || true)"
        if [ -n "$_mise_env" ]; then
          eval "$_mise_env"
        fi
        ;;
    esac
  fi
  case ":$PATH:" in
    *":$_local_bin:"*) ;;
    *) if [ -d "$_local_bin" ]; then export PATH="$_local_bin:$PATH"; fi ;;
  esac
}
