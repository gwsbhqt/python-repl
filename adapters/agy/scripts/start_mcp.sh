#!/usr/bin/env sh
set -eu

ROOT="${PLUGIN_ROOT:-$(cd "$(dirname "$0")/.." && pwd -P)}"
ROOT="$(cd "$ROOT" && pwd -P)"
DATA="${PLUGIN_DATA:-${AGY_PYTHON_REPL_DATA:-${PYTHON_REPL_DATA_DIR:-${HOME:?}/.gemini/antigravity/plugin_data/repl}}}"
VENV="$DATA/venv"

. "$ROOT/scripts/start_mcp_common.sh"
agy_discover_uv "python-repl"

if [ -d "$ROOT/_bundled" ]; then
  SYNC_PROJECT="$ROOT"
  RUNTIME_PYTHONPATH="$ROOT/src:$ROOT/_bundled"
  _is_bundled=1
else
  WORKSPACE_ROOT="$(cd "$ROOT/../.." && pwd -P)"
  SYNC_PROJECT="$WORKSPACE_ROOT"
  RUNTIME_PYTHONPATH="$ROOT/src:$WORKSPACE_ROOT/packages/runtime/src:$WORKSPACE_ROOT/packages/core/src"
  _is_bundled=0
fi

export PYTHON_REPL_PROJECT_ROOT="$SYNC_PROJECT"
export AGY_REPL_PROJECT_ROOT="$ROOT"
export PYTHON_REPL_DATA_DIR="$DATA"
export AGY_REPL_DATA_DIR="$DATA"
export PYTHON_REPL_VENV="$VENV"
export AGY_REPL_VENV="$VENV"
export PYTHON_REPL_UV="$UV"
export AGY_REPL_UV="$UV"
export PYTHON_REPL_PYTHON_VERSION="3.14"
export PYTHON_REPL_WORKER_MODULE="agy_adapter.server"

if [ "$_is_bundled" = "1" ]; then
  if [ -f "$SYNC_PROJECT/uv.lock" ]; then
    UV_PROJECT_ENVIRONMENT="$VENV" "$UV" sync --frozen --quiet --no-dev --inexact --no-install-project --python 3.14 --project "$SYNC_PROJECT" >&2 || _sync_failed=1
  else
    UV_PROJECT_ENVIRONMENT="$VENV" "$UV" sync --quiet --no-dev --inexact --no-install-project --python 3.14 --project "$SYNC_PROJECT" >&2 || _sync_failed=1
  fi
else
  if [ -f "$SYNC_PROJECT/uv.lock" ]; then
    UV_PROJECT_ENVIRONMENT="$VENV" "$UV" sync --frozen --quiet --no-dev --all-packages --inexact --no-install-project --python 3.14 --project "$SYNC_PROJECT" >&2 || _sync_failed=1
  else
    UV_PROJECT_ENVIRONMENT="$VENV" "$UV" sync --quiet --no-dev --all-packages --inexact --no-install-project --python 3.14 --project "$SYNC_PROJECT" >&2 || _sync_failed=1
  fi
fi

if [ "${_sync_failed:-0}" = "1" ]; then
  if [ ! -x "$VENV/bin/python" ]; then
    echo "python-repl: initial uv sync failed and $VENV/bin/python is missing." >&2
    exit 1
  fi
  echo "python-repl: initial uv sync failed; continuing with existing venv (proxy will retry on demand)." >&2
fi

if [ -f "$SYNC_PROJECT/uv.lock" ]; then
  PYTHON_REPL_CONSTRAINTS="$("$UV" export --frozen --quiet --no-dev --offline --project "$SYNC_PROJECT" --no-emit-workspace --no-hashes --no-header --no-annotate 2>/dev/null || true)"
else
  PYTHON_REPL_CONSTRAINTS="$("$UV" export --quiet --no-dev --offline --project "$SYNC_PROJECT" --no-emit-workspace --no-hashes --no-header --no-annotate 2>/dev/null || true)"
fi
export PYTHON_REPL_CONSTRAINTS
export AGY_PYTHON_REPL_CONSTRAINTS="$PYTHON_REPL_CONSTRAINTS"
export _AGY_CALLER_PYTHONPATH="${PYTHONPATH+:$PYTHONPATH}"
PLUGIN_DATA="$DATA" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$RUNTIME_PYTHONPATH" exec "$VENV/bin/python" -m python_repl.protocol.proxy "$@"
