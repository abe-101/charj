#!/bin/bash
# Makes a cloud session ready to run pytest, ruff and mypy. The container starts with
# Postgres installed but stopped, no database, no libpq headers and no project
# dependencies. Safe to re-run.
set -euo pipefail

[ "${CLAUDE_CODE_REMOTE:-}" = "true" ] || exit 0
cd "${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel)}"

# psycopg[c] is compiled during uv sync and needs pg_config from the libpq headers.
command -v pg_config >/dev/null || sudo apt-get install -y -qq libpq-dev >/dev/null

pg_isready -q || service postgresql start
until pg_isready -q; do sleep 1; done

# The default DATABASE_URL is postgres:///charj, which connects as the current OS user.
user="$(whoami)"
sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$user'" | grep -q 1 \
  || sudo -u postgres psql -qc "CREATE ROLE \"$user\" SUPERUSER LOGIN"
sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='charj'" | grep -q 1 \
  || sudo -u postgres createdb charj -O "$user"

command -v uv >/dev/null || python3 -m pip install --quiet uv
uv sync --frozen --quiet

# Later Bash calls in the session pick up the virtualenv without activating it by hand.
if [ -n "${CLAUDE_ENV_FILE:-}" ]; then
  echo "source \"$PWD/.venv/bin/activate\"" >> "$CLAUDE_ENV_FILE"
fi

# Import the whole project, so a session never starts believing it can run the tests when
# something the suite imports is broken.
uv run python manage.py check --settings=config.settings.test >/dev/null

echo "Ready: Postgres up, charj database present, $(uv run python -V) and dependencies installed."
