#!/usr/bin/env bash
#
# uninstall.sh -- remove the commodities-news systemd user units.
#
# Disables and stops only this project's timers, removes only
# commodities-*.service / commodities-*.timer from the user unit directory, and
# reloads the user manager. It never uses sudo, never deletes data:
#   * ~/.config/commodities-news/env (secrets) is left untouched
#   * var/ (database, logs, outbox, backups) is left untouched
#   * config/ and deploy/ in the checkout are left untouched
#
# An in-flight oneshot service is NOT killed; it finishes on its own. Run
# `systemctl --user list-units 'commodities-*'` afterwards if you need to check.
#
# Usage: deploy/uninstall.sh [--dry-run]
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd -P)"
UNIT_DST="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"

dry_run=false

usage() {
    cat <<'EOF'
Remove the commodities-news systemd user units.

Usage: deploy/uninstall.sh [--dry-run]

  --dry-run   print exactly what would be done; remove nothing, call no systemctl
  -h, --help  show this help

Data, logs, backups and the 0600 env file are preserved. No sudo.
EOF
}

log() { printf '%s\n' "$*"; }
die() { printf 'uninstall.sh: error: %s\n' "$*" >&2; exit 1; }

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
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown argument: $1" ;;
    esac
    shift
done

user_manager_available() {
    command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1
}

shopt -s nullglob
timers=("${UNIT_DST}"/commodities-*.timer)
services=("${UNIT_DST}"/commodities-*.service)
shopt -u nullglob

log "unit directory: ${UNIT_DST}"
log "mode:           dry-run=$([[ ${dry_run} == true ]] && echo yes || echo no)"
log "found:          ${#timers[@]} timers, ${#services[@]} services"

if ((${#timers[@]} == 0 && ${#services[@]} == 0)); then
    log "nothing to remove (already uninstalled)"
    exit 0
fi

if ! user_manager_available; then
    if [[ "${dry_run}" == true ]]; then
        log "warning: systemd user manager not reachable; a real uninstall would only remove files"
    else
        log "warning: systemd user manager not reachable; removing files without disable/daemon-reload"
    fi
fi

# ---------------------------------------------------------------------------
# Disable/stop timers before removing their files
# ---------------------------------------------------------------------------

for timer in "${timers[@]}"; do
    timer_name="$(basename "${timer}")"
    if user_manager_available; then
        if ! run systemctl --user disable --now "${timer_name}"; then
            log "warning: could not disable ${timer_name} (it may not have been enabled)"
        fi
    else
        log "skipped disable: ${timer_name} (no reachable systemd user manager)"
    fi
done

for service in "${services[@]}"; do
    service_name="$(basename "${service}")"
    if user_manager_available && systemctl --user is-active --quiet "${service_name}"; then
        log "note: ${service_name} is still running; leaving it alone (it will finish on its own)"
    fi
done

# ---------------------------------------------------------------------------
# Remove files
# ---------------------------------------------------------------------------

for unit in "${timers[@]}" "${services[@]}"; do
    if [[ "${dry_run}" == true ]]; then
        log "would remove: ${unit}"
    else
        rm -f -- "${unit}"
        log "removed: ${unit}"
    fi
done

if user_manager_available; then
    if ! run systemctl --user daemon-reload; then
        log "warning: systemctl --user daemon-reload failed; run it manually"
    fi
else
    # Even without a live manager there is nothing else to do; the next login
    # picks up the directory state.
    log "skipped daemon-reload: no reachable systemd user manager"
fi

log ""
log "preserved:"
log "  ${HOME}/.config/commodities-news/env   (secrets, untouched)"
log "  ${REPO_ROOT}/var/                      (database, logs, outbox, backups)"
log "  ${REPO_ROOT}/config/                   (config.yaml)"
log ""
log "to also re-enable later: ${REPO_ROOT}/deploy/install.sh --enable"
