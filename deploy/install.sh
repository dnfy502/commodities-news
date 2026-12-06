#!/usr/bin/env bash
#
# install.sh -- copy the commodities-news systemd user units into place.
#
# This script never uses sudo and never touches system-wide units. It:
#   1. validates that the units are pinned to *this* checkout,
#   2. copies deploy/systemd/*.{service,timer} to
#      ${XDG_CONFIG_HOME:-~/.config}/systemd/user,
#   3. runs `systemctl --user daemon-reload`,
#   4. only with --enable, enables and starts the timers.
#
# Idempotent: unchanged files are reported, not rewritten. --dry-run prints the
# exact operations and changes nothing (including no systemctl calls).
#
# Usage: deploy/install.sh [--dry-run] [--enable]
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd -P)"
UNIT_SRC="${REPO_ROOT}/deploy/systemd"
UNIT_DST="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
PYTHON_BIN="/usr/bin/python3"
FLOCK_BIN="/usr/bin/flock"

dry_run=false
enable=false

usage() {
    cat <<'EOF'
Install the commodities-news systemd user units.

Usage: deploy/install.sh [--dry-run] [--enable]

  --dry-run   print exactly what would be done; copy nothing, call no systemctl
  --enable    after installing, run `systemctl --user enable --now` on each timer
  -h, --help  show this help

The timers are installed but left disabled unless --enable is passed.
No sudo, no system-wide changes, no secrets are read or written.
EOF
}

log() { printf '%s\n' "$*"; }
die() { printf 'install.sh: error: %s\n' "$*" >&2; exit 1; }

run() {
    if [[ "${dry_run}" == true ]]; then
        log "would run: $*"
    else
        log "run: $*"
        "$@"
    fi
}

while (($# > 0)); do
    case "$1" in
        --dry-run) dry_run=true ;;
        --enable) enable=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown argument: $1" ;;
    esac
    shift
done

# ---------------------------------------------------------------------------
# Preconditions and repo-path validation
# ---------------------------------------------------------------------------

[[ -d "${UNIT_SRC}" ]] || die "unit source directory not found: ${UNIT_SRC}"
[[ -f "${REPO_ROOT}/src/commodities/__main__.py" ]] || \
    die "this does not look like the commodities-news checkout: ${REPO_ROOT}/src/commodities/__main__.py is missing"
[[ -x "${PYTHON_BIN}" ]] || die "${PYTHON_BIN} is missing or not executable"
[[ -x "${FLOCK_BIN}" ]] || die "${FLOCK_BIN} is missing or not executable (util-linux flock is required)"

shopt -s nullglob
services=("${UNIT_SRC}"/*.service)
timers=("${UNIT_SRC}"/*.timer)
shopt -u nullglob
((${#services[@]} > 0)) || die "no .service files in ${UNIT_SRC}"
((${#timers[@]} > 0)) || die "no .timer files in ${UNIT_SRC}"

expected_wd="WorkingDirectory=${REPO_ROOT}"
expected_pythonpath="Environment=\"PYTHONPATH=${REPO_ROOT}/src\""

for unit in "${services[@]}"; do
    name="$(basename "${unit}")"

    found_wd="$(grep -m1 '^WorkingDirectory=' "${unit}" || true)"
    if [[ "${found_wd}" != "${expected_wd}" ]]; then
        cat >&2 <<EOF
install.sh: error: ${name} is pinned to a different checkout.
  expected: ${expected_wd}
  found:    ${found_wd:-<none>}
Refusing to install: a unit that points at another directory would run the
wrong code against the wrong database. Edit deploy/systemd/*.service so that
WorkingDirectory= and PYTHONPATH= point at ${REPO_ROOT}, then rerun.
EOF
        exit 1
    fi

    found_pp="$(grep -m1 '^Environment="PYTHONPATH=' "${unit}" || true)"
    if [[ "${found_pp}" != "${expected_pythonpath}" ]]; then
        printf 'install.sh: error: %s has an unexpected PYTHONPATH line.\n  expected: %s\n  found:    %s\n' \
            "${name}" "${expected_pythonpath}" "${found_pp:-<none>}" >&2
        exit 1
    fi

    if ! grep -q '^ExecStart=.*flock -n' "${unit}"; then
        die "${name} has no 'flock -n' in ExecStart; overlapping runs are not allowed"
    fi
    if ! grep -Eq '^ExecStart=.*(commodities |scripts/auto_zerodha_login\.py)' "${unit}"; then
        die "${name} does not invoke a commodities command or the Kite auto-login script"
    fi
done

for timer in "${timers[@]}"; do
    base="$(basename "${timer}" .timer)"
    [[ -f "${UNIT_SRC}/${base}.service" ]] || die "timer ${base}.timer has no matching ${base}.service"
    grep -qx "Unit=${base}.service" "${timer}" || die "timer ${base}.timer must contain Unit=${base}.service"
done

if ! command -v systemctl >/dev/null 2>&1; then
    if [[ "${dry_run}" == true ]]; then
        log "warning: systemctl not found; a real install would fail here"
    else
        die "systemctl not found; systemd user units cannot be installed on this host"
    fi
fi

# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

log "checkout:    ${REPO_ROOT}"
log "unit source: ${UNIT_SRC}"
log "unit target: ${UNIT_DST}"
log "mode:        dry-run=$([[ ${dry_run} == true ]] && echo yes || echo no) enable=$([[ ${enable} == true ]] && echo yes || echo no)"
log "units:       ${#services[@]} services, ${#timers[@]} timers"

# ---------------------------------------------------------------------------
# Copy units
# ---------------------------------------------------------------------------

if [[ -d "${UNIT_DST}" ]]; then
    log "target directory exists: ${UNIT_DST}"
else
    if [[ "${dry_run}" == true ]]; then
        log "would create directory: ${UNIT_DST}"
    else
        install -d -m 0755 -- "${UNIT_DST}"
        log "created directory: ${UNIT_DST}"
    fi
fi

copy_unit() {
    local src="$1" dst="$2"
    if [[ -f "${dst}" ]] && cmp -s -- "${src}" "${dst}"; then
        log "unchanged: ${dst}"
        return 0
    fi
    if [[ "${dry_run}" == true ]]; then
        log "would copy: ${src} -> ${dst}"
    else
        install -m 0644 -- "${src}" "${dst}"
        log "copied: ${src} -> ${dst}"
    fi
}

for unit in "${services[@]}" "${timers[@]}"; do
    copy_unit "${unit}" "${UNIT_DST}/$(basename "${unit}")"
done

# ---------------------------------------------------------------------------
# daemon-reload, then optionally enable timers
# ---------------------------------------------------------------------------

if ! run systemctl --user daemon-reload; then
    die "systemctl --user daemon-reload failed. Is the systemd user manager running for ${USER:-this user}? (Try: systemctl --user status)"
fi

if [[ "${enable}" == true ]]; then
    for timer in "${timers[@]}"; do
        timer_name="$(basename "${timer}")"
        if ! run systemctl --user enable --now "${timer_name}"; then
            die "could not enable ${timer_name}"
        fi
    done
    log "enabled and started: ${#timers[@]} timers"
else
    log "timers installed but NOT enabled (pass --enable to enable and start them)"
fi

log ""
log "next:"
log "  systemctl --user list-timers 'commodities-*' --all"
log "  journalctl --user -u commodities-cycle.service -n 50 --no-pager"
log "  see ${REPO_ROOT}/docs/DEPLOYMENT.md"
