#!/usr/bin/env bash
# End-to-end development check for the integrated build.
#
# Uses a temporary config/database/outbox so the working tree's var/ is never
# touched. No network, no keys and no email are required: feeds are disabled,
# prices come from CSV fixtures, the LLM is the stub and mail is null.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python3}"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/commodities-dev-check.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

cd "$ROOT"
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export COMMODITIES_CONFIG="$TMP/config/config.yaml"
unset COMMODITIES_DB || true

mkdir -p "$TMP/config"
"$PYTHON" - "$TMP/config/config.yaml" <<'PY'
import sys
from pathlib import Path
import yaml

source = Path("config/config.yaml")
data = yaml.safe_load(source.read_text(encoding="utf-8"))
# Fully offline: no feed polling, no poller network, CSV prices, stub LLM, null mail.
for feed in data["feeds"]:
    feed["enabled"] = False
data["llm"]["provider"] = "stub"
data["llm"]["base_url"] = "http://localhost"
data["llm"]["api_key_env"] = ""
data["mail"]["provider"] = "null"
data["prices"] = {
    "provider": "csv",
    "fixtures_dir": str(Path("fixtures/prices").resolve()),
    "initial_lookback_days": 30,
    "overlap_minutes": 60,
}
data["paths"] = {
    "db": "var/commodities.db",
    "log_dir": "var/log",
    "outbox_dir": "var/outbox",
    "fixtures_dir": str(Path("fixtures").resolve()),
}
target = Path(sys.argv[1])
target.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
PY

echo "== help =="
"$PYTHON" -m commodities --help >/dev/null

echo "== init-db =="
"$PYTHON" -m commodities init-db

echo "== unittest =="
"$PYTHON" -m unittest discover -s tests -v

echo "== cycle --dry-run (offline, closed market) =="
"$PYTHON" -m commodities cycle --dry-run --now 2026-11-18T03:19:00Z

echo "== run_log assertion =="
"$PYTHON" - "$TMP/var/commodities.db" <<'PY'
import sqlite3
import sys

connection = sqlite3.connect(sys.argv[1])
row = connection.execute(
    "SELECT component, ok, started_utc FROM run_log ORDER BY id DESC LIMIT 1"
).fetchone()
version = connection.execute(
    "SELECT value FROM schema_meta WHERE key = 'schema_version'"
).fetchone()[0]
connection.close()
assert row is not None, "no run_log row was written"
assert row[0] == "cycle", row
assert row[1] == 1, row
assert row[2] == "2026-11-18T03:19:00Z", row
assert str(version) == "5", version
print(f"run_log ok: component={row[0]} ok={row[1]} started={row[2]} schema=v{version}")
PY

echo "== doctor =="
"$PYTHON" -m commodities doctor --dry-run

echo "== demo (no keys, no network) =="
"$PYTHON" -m commodities demo \
  --db "$TMP/demo.db" \
  --outbox "$TMP/demo-outbox" \
  --now 2026-11-17T10:30:00+05:30

echo "== demo outbox assertion =="
"$PYTHON" - "$TMP/demo-outbox" <<'PY'
import sys
from pathlib import Path

outbox = Path(sys.argv[1])
paths = sorted(outbox.glob("*.eml"))
assert len(paths) >= 3, [path.name for path in paths]
kinds = set()
for path in paths:
    text = path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        if line.startswith("X-Commodities-Kind: "):
            kinds.add(line.split(": ", 1)[1].strip())
            break
    if "-alert-" in path.name:
        assert "MOVE" in text
        assert "LIKELY DRIVER" in text
        assert "Automated summary of public sources" in text
assert {"alert", "brief", "health"}.issubset(kinds), kinds
print(f"demo outbox ok: {len(paths)} .eml, kinds={','.join(sorted(kinds))}")
PY

echo "== replay =="
# The demo DB stores the demo's stub model names; the development config names
# the real models.  This is a deliberate model change, so the replay override
# is required (and is itself part of the check).
"$PYTHON" -m commodities replay 1 \
  --config "$TMP/config/config.yaml" \
  --db "$TMP/demo.db" \
  --allow-model-change \
  --dry-run

echo "== brief (dry-run) =="
"$PYTHON" -m commodities brief --kind morning \
  --config "$TMP/config/config.yaml" \
  --db "$TMP/demo.db" \
  --dry-run

echo "== heartbeat (dry-run) =="
"$PYTHON" -m commodities heartbeat \
  --config "$TMP/config/config.yaml" \
  --db "$TMP/demo.db" \
  --dry-run

echo "== backup =="
"$PYTHON" -m commodities backup \
  --config "$TMP/config/config.yaml" \
  --db "$TMP/demo.db" \
  --backup-dir "$TMP/backups"

echo "== backup assertion =="
"$PYTHON" - "$TMP/backups" <<'PY'
import sqlite3
import sys
from pathlib import Path

copies = sorted(Path(sys.argv[1]).glob("commodities-*.db"))
assert len(copies) == 1, copies
connection = sqlite3.connect(copies[0])
try:
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
finally:
    connection.close()
print(f"backup ok: {copies[0].name}")
PY

echo "== doctor on demo db =="
"$PYTHON" -m commodities doctor --dry-run \
  --config "$TMP/config/config.yaml" \
  --db "$TMP/demo.db"

echo "dev check passed"
