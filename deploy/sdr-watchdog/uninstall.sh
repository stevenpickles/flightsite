#!/usr/bin/env bash
# Remove the FlightSite SDR watchdog from a systemd host.
#
#   sudo deploy/sdr-watchdog/uninstall.sh [--dry-run] [--purge]
#
# Idempotent: anything already gone is skipped. Keeps the configuration
# (/etc/flightsite/sdr-watchdog.env) unless --purge. Never touches the decoder
# stack's compose file, its .env, or any container.
set -euo pipefail

readonly UNIT_NAME="flightsite-sdr-watchdog.service"
readonly UNIT_FILE="/etc/systemd/system/${UNIT_NAME}"
readonly DROPIN_DIR="/etc/systemd/system/${UNIT_NAME}.d"
readonly INSTALL_ROOT="/opt/flightsite-sdr-watchdog"
readonly ENV_DIR="/etc/flightsite"
readonly ENV_FILE="${ENV_DIR}/sdr-watchdog.env"
readonly STATE_DIR="/run/flightsite-sdr-watchdog"
readonly DATA_DIR="/var/lib/flightsite-sdr-watchdog"

DRY_RUN=0
PURGE=0

usage() {
    cat <<EOF
Usage: sudo $(basename -- "$0") [--dry-run] [--purge] [--help]

Stop and disable ${UNIT_NAME}, then remove:
  ${UNIT_FILE}
  ${DROPIN_DIR}/  (local drop-in overrides, if any)
  ${INSTALL_ROOT}/
  ${STATE_DIR}/  (runtime state: restart budget, status.json)
  ${DATA_DIR}/  (durable state: armed.json, the arming gate; the unit's
                StateDirectory=, so SDRWD_DATA_DIR overrides are not looked for)
and run systemctl daemon-reload.

Options:
  --purge     also remove ${ENV_FILE}
              (and ${ENV_DIR}/ if that leaves it empty)
  --dry-run   print every action and change nothing (does not need root)
  --help      show this help

Containers, the decoder stack's compose file and its .env are never touched.
EOF
}

log() { printf '%s\n' "$*"; }
die() { printf 'uninstall.sh: error: %s\n' "$*" >&2; exit 1; }

# Print a command, then run it unless --dry-run.
run() {
    printf '+'
    printf ' %q' "$@"
    printf '\n'
    if [[ "${DRY_RUN}" -eq 0 ]]; then
        "$@"
    fi
}

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --dry-run) DRY_RUN=1 ;;
            --purge) PURGE=1 ;;
            -h | --help) usage; exit 0 ;;
            *) usage >&2; die "unknown argument: $1" ;;
        esac
        shift
    done
}

unit_known() {
    [[ -e "${UNIT_FILE}" ]] ||
        systemctl list-unit-files --no-legend "${UNIT_NAME}" 2>/dev/null | grep -q .
}

main() {
    parse_args "$@"
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        log "Dry run: printing actions, changing nothing."
    elif [[ "$(id -u)" -ne 0 ]]; then
        die "must run as root (try: sudo $0, or --dry-run to preview)"
    fi
    command -v systemctl >/dev/null 2>&1 || die "systemctl not found (systemd host required)"

    if unit_known; then
        run systemctl disable --now "${UNIT_NAME}"
    else
        log "${UNIT_NAME} is not installed; nothing to stop."
    fi

    if [[ -e "${UNIT_FILE}" || -e "${DROPIN_DIR}" ]]; then
        if [[ -e "${UNIT_FILE}" ]]; then
            run rm -f -- "${UNIT_FILE}"
        fi
        if [[ -e "${DROPIN_DIR}" ]]; then
            run rm -rf -- "${DROPIN_DIR}"
        fi
        run systemctl daemon-reload
    fi
    if systemctl is-failed --quiet "${UNIT_NAME}" 2>/dev/null; then
        run systemctl reset-failed "${UNIT_NAME}"
    fi

    if [[ -e "${INSTALL_ROOT}" ]]; then
        run rm -rf -- "${INSTALL_ROOT}"
    fi
    if [[ -e "${STATE_DIR}" ]]; then
        run rm -rf -- "${STATE_DIR}"
    fi
    if [[ -e "${DATA_DIR}" ]]; then
        run rm -rf -- "${DATA_DIR}"
    fi

    if [[ "${PURGE}" -eq 1 ]]; then
        if [[ -e "${ENV_FILE}" ]]; then
            run rm -f -- "${ENV_FILE}"
        fi
        if [[ -d "${ENV_DIR}" ]] && [[ -z "$(ls -A -- "${ENV_DIR}")" || "${DRY_RUN}" -eq 1 ]]; then
            # In a dry run the env file is still there, so only preview the rmdir.
            if [[ "${DRY_RUN}" -eq 1 ]]; then
                log "+ rmdir ${ENV_DIR}  (only if empty)"
            else
                run rmdir -- "${ENV_DIR}"
            fi
        fi
    elif [[ -e "${ENV_FILE}" ]]; then
        log "Keeping ${ENV_FILE} (use --purge to remove it)."
    fi

    if [[ "${DRY_RUN}" -eq 1 ]]; then
        log "Dry run complete: nothing was changed."
    else
        log "FlightSite SDR watchdog removed."
    fi
}

main "$@"
