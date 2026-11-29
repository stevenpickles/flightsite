#!/usr/bin/env bash
# Install (or upgrade) the FlightSite SDR watchdog on a systemd host.
#
#   sudo deploy/sdr-watchdog/install.sh [--dry-run] [--no-start] [--force]
#
# Idempotent: re-running it upgrades the package in place and restarts the
# service. It never touches the decoder stack's compose file or .env, and never
# overwrites an existing /etc/flightsite/sdr-watchdog.env.
set -euo pipefail

readonly UNIT_NAME="flightsite-sdr-watchdog.service"
readonly PYTHON="/usr/bin/python3"
readonly INSTALL_ROOT="/opt/flightsite-sdr-watchdog"
readonly PACKAGE_NAME="sdr_watchdog"
readonly ENV_DIR="/etc/flightsite"
readonly ENV_FILE="${ENV_DIR}/sdr-watchdog.env"
readonly UNIT_DIR="/etc/systemd/system"
readonly DEFAULT_DOCKER="/usr/bin/docker"
readonly DEFAULT_STATS_URL="http://127.0.0.1:8080/data/stats.json"

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SCRIPT_DIR
readonly SRC_PACKAGE="${SCRIPT_DIR}/src/${PACKAGE_NAME}"
readonly SRC_ENV="${SCRIPT_DIR}/sdr-watchdog.env.example"
readonly SRC_UNIT="${SCRIPT_DIR}/systemd/${UNIT_NAME}"

DRY_RUN=0
NO_START=0
FORCE=0
STAGING=""

usage() {
    cat <<EOF
Usage: sudo $(basename -- "$0") [--dry-run] [--no-start] [--force] [--help]

Install or upgrade the FlightSite SDR watchdog:
  package  ${SRC_PACKAGE}
        -> ${INSTALL_ROOT}/${PACKAGE_NAME}/  (staged, then swapped in)
  config   ${SRC_ENV}
        -> ${ENV_FILE}  (only if absent; never overwritten)
  unit     ${SRC_UNIT}
        -> ${UNIT_DIR}/${UNIT_NAME}
then validate the configuration (--check-config), probe the decoder's stats
URL once (--once), enable the service and (re)start it, so an upgrade takes
effect. If the probe cannot read stats.json, the installer stops: the watchdog
would never arm (it restarts nothing until it has seen stats.json advance
at SDRWD_STATS_URL), so it would protect nothing.

Options:
  --dry-run   print every action and change nothing (does not need root)
  --no-start  install and enable, but do not start or restart the service
              (a running service keeps the previous version until restarted)
  --force     install even if the one-off stats probe fails
  --help      show this help

Requires root, ${PYTHON} >= 3.11, the docker CLI and systemd.
The decoder stack's compose file and .env are never read or modified.
EOF
}

log() { printf '%s\n' "$*"; }
die() { printf 'install.sh: error: %s\n' "$*" >&2; exit 1; }

# Print a command, then run it unless --dry-run.
run() {
    printf '+'
    printf ' %q' "$@"
    printf '\n'
    if [[ "${DRY_RUN}" -eq 0 ]]; then
        "$@"
    fi
}

cleanup() {
    if [[ -n "${STAGING}" && -d "${STAGING}" ]]; then
        rm -rf -- "${STAGING}"
    fi
}
trap cleanup EXIT

parse_args() {
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --dry-run) DRY_RUN=1 ;;
            --no-start) NO_START=1 ;;
            --force) FORCE=1 ;;
            -h | --help) usage; exit 0 ;;
            *) usage >&2; die "unknown argument: $1" ;;
        esac
        shift
    done
}

# Read a systemd EnvironmentFile into the array ENV_ASSIGNMENTS (KEY=VALUE
# strings) without sourcing it: comments (# or ;) and blank lines are skipped,
# one pair of matching surrounding quotes is stripped, nothing is expanded.
ENV_ASSIGNMENTS=()
load_env_file() {
    local file="$1" line key value
    ENV_ASSIGNMENTS=()
    while IFS= read -r line || [[ -n "${line}" ]]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -z "${line}" || "${line}" == \#* || "${line}" == \;* ]] && continue
        if [[ "${line}" != *=* ]]; then
            die "${file}: not a KEY=VALUE line: ${line}"
        fi
        key="${line%%=*}"
        value="${line#*=}"
        key="${key%"${key##*[![:space:]]}"}"
        if [[ ! "${key}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            die "${file}: invalid variable name: ${key}"
        fi
        value="${value#"${value%%[![:space:]]*}"}"
        value="${value%"${value##*[![:space:]]}"}"
        if [[ ${#value} -ge 2 ]]; then
            if [[ "${value:0:1}" == '"' && "${value: -1}" == '"' ]] ||
                [[ "${value:0:1}" == "'" && "${value: -1}" == "'" ]]; then
                value="${value:1:${#value}-2}"
            fi
        fi
        ENV_ASSIGNMENTS+=("${key}=${value}")
    done <"${file}"
}

# Value of KEY from ENV_ASSIGNMENTS (last one wins), or the given default.
env_value() {
    local key="$1" default="$2" pair result="$2"
    for pair in "${ENV_ASSIGNMENTS[@]+"${ENV_ASSIGNMENTS[@]}"}"; do
        if [[ "${pair%%=*}" == "${key}" ]]; then
            result="${pair#*=}"
        fi
    done
    [[ -n "${result}" ]] || result="${default}"
    printf '%s' "${result}"
}

preflight() {
    if [[ "${DRY_RUN}" -eq 0 && "$(id -u)" -ne 0 ]]; then
        die "must run as root (try: sudo $0, or --dry-run to preview)"
    fi
    [[ -d "${SRC_PACKAGE}" && -f "${SRC_PACKAGE}/__main__.py" ]] ||
        die "package source not found: ${SRC_PACKAGE} (run from a FlightSite checkout)"
    [[ -f "${SRC_ENV}" ]] || die "missing ${SRC_ENV}"
    [[ -f "${SRC_UNIT}" ]] || die "missing ${SRC_UNIT}"
    command -v systemctl >/dev/null 2>&1 || die "systemctl not found (systemd host required)"
    [[ -x "${PYTHON}" ]] || die "${PYTHON} not found (install the distribution's python3)"
    "${PYTHON}" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' ||
        die "${PYTHON} is $("${PYTHON}" -c 'import platform; print(platform.python_version())'); 3.11 or newer is required"
}

check_docker() {
    local docker
    docker="$(env_value SDRWD_DOCKER "${DEFAULT_DOCKER}")"
    [[ -x "${docker}" ]] ||
        die "docker CLI not found at ${docker} (install Docker, or set SDRWD_DOCKER in ${ENV_FILE})"
}

install_env_file() {
    if [[ -e "${ENV_FILE}" ]]; then
        log "Keeping existing ${ENV_FILE} (never overwritten)."
        return
    fi
    run install -m 0644 -o root -g root "${SRC_ENV}" "${ENV_FILE}"
}

# Create the directories, or normalise the owner and mode of existing ones
# (install -d on an existing directory just resets them).
install_dirs() {
    run install -d -m 0755 -o root -g root "${ENV_DIR}"
    run install -d -m 0755 -o root -g root "${INSTALL_ROOT}"
}

# Copy the package into a staging directory next to its final place (same
# filesystem, so the swap below is two renames), without __pycache__ or *.pyc.
stage_package() {
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        STAGING_PREVIEW="${INSTALL_ROOT}/.staging.XXXXXX"
        log "+ mktemp -d ${STAGING_PREVIEW}"
        log "+ cp -R ${SRC_PACKAGE} ${STAGING_PREVIEW}/${PACKAGE_NAME} (excluding __pycache__, *.pyc)"
        log "+ chown -R root:root, dirs 0755, files 0644"
        return
    fi
    STAGING="$(mktemp -d "${INSTALL_ROOT}/.staging.XXXXXX")"
    cp -R -- "${SRC_PACKAGE}" "${STAGING}/${PACKAGE_NAME}"
    find "${STAGING}" -depth \( -name __pycache__ -o -name '*.pyc' \) -exec rm -rf -- {} +
    chown -R root:root "${STAGING}"
    find "${STAGING}" -type d -exec chmod 0755 {} +
    find "${STAGING}" -type f -exec chmod 0644 {} +
    log "Staged ${PACKAGE_NAME} in ${STAGING}."
}

# Run --check-config against the staged package with the env file's variables
# (parsed, not sourced) in an otherwise empty environment.
check_config() {
    local env_source="${ENV_FILE}" pythonpath="${STAGING}"
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        [[ -f "${ENV_FILE}" ]] || env_source="${SRC_ENV}"
        pythonpath="${SCRIPT_DIR}/src"
    fi
    load_env_file "${env_source}"
    check_docker
    log "+ env -i PYTHONPATH=${pythonpath} <${env_source}> ${PYTHON} -B -P -s -m ${PACKAGE_NAME} --check-config"
    # Read-only, so it runs in --dry-run too (-B: never writes bytecode; -P: the
    # current directory is not put on sys.path, so nothing there can shadow a module).
    if ! env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin PYTHONPATH="${pythonpath}" \
        "${ENV_ASSIGNMENTS[@]+"${ENV_ASSIGNMENTS[@]}"}" \
        "${PYTHON}" -B -P -s -m "${PACKAGE_NAME}" --check-config; then
        die "configuration check failed for ${env_source}; fix it and re-run (nothing was enabled or restarted)"
    fi
}

# One read-only --once tick (same environment and invocation as check_config):
# a stats URL that cannot be read (wrong host port, a 404, a redirect) would make
# the watchdog treat a healthy decoder as dead and restart it again and again.
# Aborts unless --force; in --dry-run it only warns.
probe_stats() {
    local pythonpath="${STAGING}" url output error
    [[ "${DRY_RUN}" -eq 0 ]] || pythonpath="${SCRIPT_DIR}/src"
    url="$(env_value SDRWD_STATS_URL "${DEFAULT_STATS_URL}")"
    log "+ env -i PYTHONPATH=${pythonpath} <env> ${PYTHON} -B -P -s -m ${PACKAGE_NAME} --once"
    if output="$(env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin PYTHONPATH="${pythonpath}"         "${ENV_ASSIGNMENTS[@]+"${ENV_ASSIGNMENTS[@]}"}"         "${PYTHON}" -B -P -s -m "${PACKAGE_NAME}" --once 2>/dev/null)"; then
        error="$(printf '%s' "${output}" | "${PYTHON}" -I -c '
import json, sys
error = json.load(sys.stdin)["observation"]["stats"]["error"]
print("" if error is None else error)
')" || error="unparsable --once output"
    else
        error="--once failed"
    fi
    if [[ -z "${error}" ]]; then
        log "Stats probe OK: ${url}"
        return
    fi
    printf '
' >&2
    printf 'install.sh: WARNING: cannot read the decoder stats at %s (%s).
' "${url}" "${error}" >&2
    printf '  The watchdog would stay unarmed: it restarts nothing until it sees stats.json advance there.
' >&2
    printf '  If the decoder UI is not on host port 8080, set SDRWD_STATS_URL in %s.
' "${ENV_FILE}" >&2
    printf '
' >&2
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        return
    fi
    if [[ "${FORCE}" -eq 0 ]]; then
        die "stats probe failed; fix SDRWD_STATS_URL and re-run, or pass --force (nothing was enabled or restarted)"
    fi
    log "Continuing anyway (--force)."
}

# Two renames (old aside, new in), not one atomic swap: for a brief window there
# is no package at the final path. A failure there is recoverable by re-running
# the installer; the previous copy stays at .sdr_watchdog.old until then.
swap_package() {
    local final="${INSTALL_ROOT}/${PACKAGE_NAME}" old="${INSTALL_ROOT}/.${PACKAGE_NAME}.old"
    if [[ "${DRY_RUN}" -eq 1 ]]; then
        [[ -d "${final}" ]] && log "+ mv -T ${final} ${old}"
        log "+ mv -T ${STAGING_PREVIEW}/${PACKAGE_NAME} ${final}"
        [[ -d "${final}" ]] && log "+ rm -rf ${old}"
        return
    fi
    rm -rf -- "${old}"
    if [[ -d "${final}" ]]; then
        run mv -T -- "${final}" "${old}"
    fi
    run mv -T -- "${STAGING}/${PACKAGE_NAME}" "${final}"
    run rm -rf -- "${old}"
}

install_unit() {
    run install -m 0644 -o root -g root "${SRC_UNIT}" "${UNIT_DIR}/${UNIT_NAME}"
    run systemctl daemon-reload
}

# Enable, then an unconditional restart: it starts a stopped unit and restarts a
# running or still-activating one (an is-active check would miss "activating").
enable_and_start() {
    run systemctl enable "${UNIT_NAME}"
    if [[ "${NO_START}" -eq 1 ]]; then
        if systemctl is-active --quiet "${UNIT_NAME}"; then
            log "Note: ${UNIT_NAME} is running the previous version until: systemctl restart ${UNIT_NAME}"
        fi
        return
    fi
    run systemctl restart "${UNIT_NAME}"
}

main() {
    parse_args "$@"
    [[ "${DRY_RUN}" -eq 1 ]] && log "Dry run: printing actions, changing nothing."
    preflight
    install_dirs
    install_env_file
    stage_package
    check_config
    probe_stats
    swap_package
    install_unit
    enable_and_start
    local done_msg="installed"
    [[ "${DRY_RUN}" -eq 0 ]] || done_msg="dry run complete: nothing was changed"
    cat <<EOF

FlightSite SDR watchdog ${done_msg}.
  Status:   systemctl status ${UNIT_NAME}
  Journal:  journalctl -u ${UNIT_NAME} -f
  State:    cat /run/flightsite-sdr-watchdog/status.json  (armed: /var/lib/flightsite-sdr-watchdog/armed.json)
  Config:   ${ENV_FILE}  (then: systemctl restart ${UNIT_NAME})
  Pause:    systemctl stop ${UNIT_NAME}
EOF
}

STAGING_PREVIEW=""
main "$@"
