#!/usr/bin/env sh
set -eu

DEST="${1:?Usage: bundle.sh <output-dir>}"
PLUGIN_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO_ROOT="$(cd "$PLUGIN_ROOT/../.." && pwd)"

mkdir -p "$DEST"
DEST="$(cd "$DEST" && pwd -P)"
for existing in "$DEST"/* "$DEST"/.[!.]* "$DEST"/..?*; do
  if [ -e "$existing" ] || [ -L "$existing" ]; then
    echo "Choose an empty output directory: $DEST" >&2
    exit 1
  fi
done

cp "$REPO_ROOT/LICENSE" "$DEST/LICENSE"
cp "$REPO_ROOT/README.md" "$DEST/README.md"
cat > "$DEST/pyproject.toml" <<'EOF'
[project]
name = "agy-python-repl-bundle"
version = "0.3.0"
requires-python = ">=3.11,<3.15"
dependencies = [
    "mcp>=1.2.0,<2",
    "packaging>=24.2",
    "dill>=0.3.8",
    "ruamel.yaml>=0.18.6,<0.20",
]
EOF

for item in plugin.json mcp_config.json hooks.json rules hooks; do
  cp -R "$PLUGIN_ROOT/$item" "$DEST/$item"
done
mkdir -p "$DEST/scripts" "$DEST/src"
cp "$PLUGIN_ROOT/scripts/start_mcp.sh" "$DEST/scripts/"
cp "$PLUGIN_ROOT/scripts/start_mcp_common.sh" "$DEST/scripts/"
cp -R "$PLUGIN_ROOT/src/agy_adapter" "$DEST/src/"

mkdir -p "$DEST/_bundled/vendor"
cp -R "$REPO_ROOT/packages/runtime/src/python_repl" "$DEST/_bundled/python_repl"
cp -R "$REPO_ROOT/packages/core/src/python_repl_core" "$DEST/_bundled/python_repl_core"
cp -R "$REPO_ROOT/packages/core/vendor/prime" "$DEST/_bundled/vendor/prime"
cp "$REPO_ROOT/packages/core/vendor/PROVENANCE.md" "$DEST/_bundled/vendor/PROVENANCE.md"
find "$DEST" -depth -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete
find "$DEST" -depth -type d -name '__pycache__' -empty -delete

echo "Bundled self-contained AGY plugin to $DEST"
