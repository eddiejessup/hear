#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

export PATH="/opt/homebrew/bin:$HOME/.local/bin:$PATH"

if [[ -x ".venv/bin/ruff" && -x ".venv/bin/ty" && -x ".venv/bin/deptry" && -x ".venv/bin/pip-audit" ]]; then
  RUFF=(".venv/bin/ruff")
  TY=(".venv/bin/ty")
  DEPTRY=(".venv/bin/deptry")
  PIP_AUDIT=(".venv/bin/pip-audit")
else
  RUFF=(uv run ruff)
  TY=(uv run ty)
  DEPTRY=(uv run deptry)
  PIP_AUDIT=(uv run pip-audit)
fi

if [[ -x ".venv/bin/shellcheck" ]]; then
  SHELLCHECK=".venv/bin/shellcheck"
else
  SHELLCHECK="$(command -v shellcheck || true)"
fi

BIOME="$(command -v biome || true)"
ACTIONLINT="$(command -v actionlint || true)"
HADOLINT="$(command -v hadolint || true)"
GITLEAKS="$(command -v gitleaks || true)"

require_or_warn() {
  local name="$1"
  local hint="$2"
  if [[ "${CI:-}" == "true" ]]; then
    echo "✗ Error: $name is required in CI but not found on PATH" >&2
    exit 1
  fi
  echo "⚠ $name not found ($hint)"
}

if [[ "${1:-}" == "--fix" ]]; then
  echo "▸ Running ruff format..."
  "${RUFF[@]}" format .
  echo "▸ Running ruff check --fix..."
  "${RUFF[@]}" check --fix .
  if [[ -n "$BIOME" ]]; then
    echo "▸ Running biome check --write (JS/CSS)..."
    "$BIOME" check --write src/hear/static
  fi
else
  echo "▸ Checking formatting (ruff format --check)..."
  "${RUFF[@]}" format --check .
  echo "▸ Running linter (ruff check)..."
  "${RUFF[@]}" check .
  if [[ -n "$BIOME" ]]; then
    echo "▸ Running frontend checks (biome check --error-on-warnings)..."
    "$BIOME" check --error-on-warnings src/hear/static
  else
    require_or_warn "biome" "install via 'brew install biome' to lint/format JS & CSS"
  fi
fi

if [[ -n "$SHELLCHECK" ]]; then
  echo "▸ Running shell script checks (shellcheck)..."
  "$SHELLCHECK" -x deploy/*.sh .githooks/pre-commit
else
  require_or_warn "shellcheck" "run 'uv sync' or 'brew install shellcheck' to lint shell scripts"
fi

if [[ -n "$ACTIONLINT" ]]; then
  echo "▸ Running GitHub Actions checks (actionlint)..."
  "$ACTIONLINT"
else
  require_or_warn "actionlint" "install via 'brew install actionlint' to lint GitHub Actions"
fi

if [[ -n "$HADOLINT" ]]; then
  echo "▸ Running Dockerfile checks (hadolint)..."
  "$HADOLINT" Dockerfile
else
  require_or_warn "hadolint" "install via 'brew install hadolint' to lint Dockerfile"
fi

if [[ -n "$GITLEAKS" ]]; then
  echo "▸ Running secret scan (gitleaks)..."
  "$GITLEAKS" git --no-banner --redact
  "$GITLEAKS" git --staged --no-banner --redact
else
  require_or_warn "gitleaks" "install via 'brew install gitleaks' to scan for secrets"
fi

echo "▸ Running dependency checks (deptry)..."
"${DEPTRY[@]}" .

echo "▸ Running Python vulnerability audit (pip-audit)..."
if [[ "${CI:-}" == "true" ]]; then
  "${PIP_AUDIT[@]}" --local --skip-editable
else
  if ! PIP_AUDIT_OUT="$("${PIP_AUDIT[@]}" --local --skip-editable 2>&1)"; then
    if grep -qiE "ConnectionError|NewConnectionError|NameResolutionError|Failed to establish|SSLError|MaxRetryError|Temporary failure" <<<"$PIP_AUDIT_OUT"; then
      echo "⚠ pip-audit skipped (offline / network unreachable)"
    else
      echo "$PIP_AUDIT_OUT" >&2
      exit 1
    fi
  else
    echo "$PIP_AUDIT_OUT"
  fi
fi

echo "▸ Running type checker (ty check)..."
"${TY[@]}" check

if [[ -x ".venv/bin/pytest" ]] && .venv/bin/pytest --version >/dev/null 2>&1; then
  echo "▸ Running unit tests..."
  .venv/bin/pytest -v
elif command -v uv >/dev/null 2>&1 && uv run pytest --version >/dev/null 2>&1; then
  echo "▸ Running unit tests..."
  uv run pytest -v
fi

ANDROID_CHANGED=0
if [[ "${1:-}" == "--android" ]]; then
  ANDROID_CHANGED=1
elif [[ -d "android" ]] && command -v git >/dev/null 2>&1; then
  if grep -q '^android/' < <(git diff --cached --name-only 2>/dev/null) ||
    grep -q '^android/' < <(git diff --name-only 2>/dev/null); then
    ANDROID_CHANGED=1
  fi
fi

if [[ "$ANDROID_CHANGED" -eq 1 && -x "android/gradlew" ]]; then
  if [[ -z "${JAVA_HOME:-}" && -d "/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home" ]]; then
    export JAVA_HOME="/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home"
  fi
  if [[ -f "android/local.properties" || -n "${ANDROID_HOME:-}" || -d "$HOME/Library/Android/sdk" ]]; then
    echo "▸ Running Android checks (ktlintCheck, lintDebug)..."
    (cd android && ./gradlew --quiet ktlintCheck lintDebug)
  else
    echo "⚠ Android SDK not found — skipping android/ checks"
  fi
fi

echo "✓ All static analysis checks passed."
