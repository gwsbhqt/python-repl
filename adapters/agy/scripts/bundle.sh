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

. "$PLUGIN_ROOT/scripts/start_mcp_common.sh"
agy_discover_uv "python-repl"

cp "$REPO_ROOT/LICENSE" "$DEST/LICENSE"
cp "$REPO_ROOT/README.md" "$DEST/README.md"
python3 - "$REPO_ROOT/packages/runtime/pyproject.toml" "$DEST/pyproject.toml" <<'PY'
import json
import re
import sys
from pathlib import Path

src_path, dst_path = Path(sys.argv[1]), Path(sys.argv[2])
text = src_path.read_text(encoding="utf-8")
try:
    import tomllib

    project = tomllib.loads(text)["project"]
    version = str(project["version"])
    requires_python = str(project["requires-python"])
    deps = list(project.get("dependencies", []))
except ImportError:
    m_ver = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    m_py = re.search(r'^requires-python\s*=\s*"([^"]+)"', text, re.M)
    m_deps = re.search(r"^dependencies\s*=\s*\[(.*?)\]", text, re.M | re.S)
    if not (m_ver and m_py and m_deps):
        raise SystemExit(f"Could not parse {src_path}")
    version = m_ver.group(1)
    requires_python = m_py.group(1)
    deps = re.findall(r'"([^"]+)"', m_deps.group(1))

filtered = [d for d in deps if not re.match(r"^python-repl-core(?:[\s<>=!~;\[]|$)", d.strip())]
lines = [
    "[project]",
    'name = "agy-python-repl-bundle"',
    f"version = {json.dumps(version)}",
    f"requires-python = {json.dumps(requires_python)}",
    "dependencies = [",
    *(f"    {json.dumps(dep)}," for dep in filtered),
    "]",
    "",
]
dst_path.write_text("\n".join(lines), encoding="utf-8")
PY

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
"$UV" lock --quiet --offline --project "$DEST" 2>/dev/null || "$UV" lock --quiet --project "$DEST"
find "$DEST" -depth -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete
find "$DEST" -depth -type d -name '__pycache__' -empty -delete

echo "Bundled self-contained AGY plugin to $DEST"
