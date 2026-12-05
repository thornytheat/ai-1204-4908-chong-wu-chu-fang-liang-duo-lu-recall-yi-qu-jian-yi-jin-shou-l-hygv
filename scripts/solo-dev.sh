#!/usr/bin/env bash
set -euo pipefail

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$ROOT"

uv_install() {
  if [ -d /opt/wheelhouse ]; then
    uv pip install --python .venv/bin/python --no-index --find-links /opt/wheelhouse "$@" 2>/dev/null       || uv pip install --python .venv/bin/python --find-links /opt/wheelhouse "$@"
  else
    uv pip install --python .venv/bin/python "$@"
  fi
}

requires_py312_only() {
  [ -f pyproject.toml ] && grep -Eq "requires-python[[:space:]]*=[[:space:]]*['\"]>=3\.12" pyproject.toml
}

py311_reqs_ready() {
  .venv/bin/python - <<'PY' >/dev/null 2>&1
import pathlib, re
from importlib import metadata

req_file = pathlib.Path("requirements.txt")
if not req_file.is_file():
    raise SystemExit(0)
for raw in req_file.read_text(encoding="utf-8").splitlines():
    line = raw.split("#", 1)[0].strip()
    if not line or line.startswith("-"):
        continue
    m = re.match(r"^([A-Za-z0-9_.-]+)", line)
    if not m:
        raise SystemExit(1)
    try:
        metadata.version(m.group(1))
    except metadata.PackageNotFoundError:
        raise SystemExit(1)
PY
}

if [ -f requirements.txt ] || [ -f pyproject.toml ]; then
  if [ ! -x .venv/bin/python ] || ! .venv/bin/python -c 'import sys' >/dev/null 2>&1; then
    rm -rf .venv
    if [ -x /opt/py311/bin/python ] && ! requires_py312_only; then
      /opt/py311/bin/python -m venv --clear .venv
      PY311_SITE="$(/opt/py311/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
      VENV_SITE="$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
      printf '%s
' "$PY311_SITE" > "$VENV_SITE/_opt_py311.pth"
      if [ -f requirements.txt ] && ! py311_reqs_ready; then
        if command -v uv >/dev/null 2>&1; then
          uv_install -r requirements.txt
        else
          .venv/bin/python -m pip install -r requirements.txt
        fi
      fi
      if [ -f pyproject.toml ] && grep -q '^\[build-system\]' pyproject.toml; then
        if command -v uv >/dev/null 2>&1; then
          uv_install --no-deps -e . || true
        else
          .venv/bin/python -m pip install --no-deps -e . || true
        fi
      fi
    else
      if command -v uv >/dev/null 2>&1; then
        uv venv --clear --python 3.12 .venv 2>/dev/null || uv venv --clear .venv
      elif command -v python3.12 >/dev/null 2>&1; then
        python3.12 -m venv --clear .venv
      else
        curl -LsSf https://astral.sh/uv/install.sh | sh
        export PATH="$HOME/.local/bin:$PATH"
        uv venv --clear --python 3.12 .venv 2>/dev/null || uv venv --clear .venv
      fi
      if command -v uv >/dev/null 2>&1; then
        if [ -f requirements.txt ]; then
          uv_install -r requirements.txt
          if [ -f pyproject.toml ] && grep -q '^\[build-system\]' pyproject.toml; then
            uv_install --no-deps -e . || true
          fi
        elif [ -f pyproject.toml ] && grep -q '^\[build-system\]' pyproject.toml; then
          uv_install -e .
        fi
      else
        .venv/bin/python -m pip install --upgrade pip
        if [ -f requirements.txt ]; then
          .venv/bin/python -m pip install -r requirements.txt
          if [ -f pyproject.toml ] && grep -q '^\[build-system\]' pyproject.toml; then
            .venv/bin/python -m pip install --no-deps -e . || true
          fi
        elif [ -f pyproject.toml ] && grep -q '^\[build-system\]' pyproject.toml; then
          .venv/bin/python -m pip install -e .
        fi
      fi
    fi
  fi
  printf '本地 Python 环境已就绪：%s\n' "$ROOT/.venv"
fi

if [ -f package.json ] && [ ! -d node_modules ]; then
  if [ -f package-lock.json ]; then
    npm ci
  else
    npm install
  fi
fi
