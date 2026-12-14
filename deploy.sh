#!/usr/bin/env bash
# deploy.sh
# Deployment, GitHub synchronization, schema migration, and service management utility for Meswada.

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

PROJECT_DIR="$(pwd)"
VENV_PYTHON="./venv/bin/python"
VENV_PIP="./venv/bin/pip"
SERVICE_NAME="meswada.service"

log_info() {
    printf "[INFO] %s\n" "$1"
}

log_ok() {
    printf "[OK] %s\n" "$1"
}

log_warn() {
    printf "[WARN] %s\n" "$1"
}

log_error() {
    printf "[ERROR] %s\n" "$1" >&2
}

print_help() {
    cat <<EOF
Meswada Deployment & Schema Automation Utility
Usage:
  ./deploy.sh [deploy]              Pull fast-forward updates from GitHub, sync pip packages,
                                    verify offline assets, run DB upgrade with backup, and
                                    restart ${SERVICE_NAME}.
  ./deploy.sh push ["commit msg"]   Detect unmigrated app/models.py changes (auto-generating
                                    and applying migrations if needed), commit tracked changes
                                    and migrations/versions/, and push to GitHub.
  ./deploy.sh rollback              Roll back database schema one step (downgrade -1) with
                                    automatic atomic backup and restart ${SERVICE_NAME}.
  ./deploy.sh status                Display Git status, database schema status, and
                                    ${SERVICE_NAME} runtime status.
  ./deploy.sh --help | -h           Display this help message.
EOF
}

require_venv() {
    if [[ ! -x "${VENV_PYTHON}" ]]; then
        log_error "Virtual environment Python executable not found at '${VENV_PYTHON}'."
        log_error "Create it first with: python3 -m venv venv && ./venv/bin/pip install -r requirements.txt"
        exit 1
    fi
    if [[ ! -x "${VENV_PIP}" ]]; then
        log_error "Virtual environment pip executable not found at '${VENV_PIP}'."
        exit 1
    fi
}

detect_service_scope() {
    if ! command -v systemctl >/dev/null 2>&1; then
        echo "none"
        return 0
    fi

    if systemctl --user list-unit-files "${SERVICE_NAME}" 2>/dev/null | grep -Fq "${SERVICE_NAME}"; then
        echo "user"
        return 0
    fi

    if systemctl list-unit-files "${SERVICE_NAME}" 2>/dev/null | grep -Fq "${SERVICE_NAME}"; then
        echo "system"
        return 0
    fi

    if [[ -f "/etc/systemd/system/${SERVICE_NAME}" || -f "/lib/systemd/system/${SERVICE_NAME}" || -f "/usr/lib/systemd/system/${SERVICE_NAME}" ]]; then
        echo "system"
        return 0
    fi

    if [[ -f "${HOME:-/root}/.config/systemd/user/${SERVICE_NAME}" ]]; then
        echo "user"
        return 0
    fi

    echo "unregistered"
}

run_system_systemctl() {
    if [[ "$(id -u)" -eq 0 ]]; then
        systemctl "$@"
    elif command -v sudo >/dev/null 2>&1; then
        if sudo -n true 2>/dev/null; then
            sudo -n systemctl "$@"
        else
            sudo systemctl "$@"
        fi
    else
        systemctl "$@"
    fi
}

print_service_diagnostics() {
    local scope="$1"
    log_error "Service '${SERVICE_NAME}' failed to enter active state. Recent journal logs:"
    if ! command -v journalctl >/dev/null 2>&1; then
        log_warn "journalctl is not available on this host."
        return 0
    fi

    if [[ "${scope}" == "user" ]]; then
        journalctl --user -u "${SERVICE_NAME}" -n 25 --no-pager || true
    else
        if [[ "$(id -u)" -eq 0 ]]; then
            journalctl -u "${SERVICE_NAME}" -n 25 --no-pager || true
        elif command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
            sudo -n journalctl -u "${SERVICE_NAME}" -n 25 --no-pager || true
        elif command -v sudo >/dev/null 2>&1; then
            sudo journalctl -u "${SERVICE_NAME}" -n 25 --no-pager || true
        else
            journalctl -u "${SERVICE_NAME}" -n 25 --no-pager || true
        fi
    fi
}

restart_and_verify_service() {
    local scope
    scope="$(detect_service_scope)"

    if [[ "${scope}" == "none" ]]; then
        log_warn "systemctl is not available on this machine; skipping '${SERVICE_NAME}' restart."
        return 0
    fi

    if [[ "${scope}" == "unregistered" ]]; then
        log_warn "Service '${SERVICE_NAME}' is not registered in systemd (system or user); skipping service restart."
        return 0
    fi

    log_info "Restarting '${SERVICE_NAME}' (${scope} systemd scope)..."

    if [[ "${scope}" == "user" ]]; then
        if ! systemctl --user restart "${SERVICE_NAME}"; then
            print_service_diagnostics "user"
            exit 1
        fi
        sleep 1
        if systemctl --user is-active --quiet "${SERVICE_NAME}"; then
            log_ok "Service '${SERVICE_NAME}' (user) is active and running."
        else
            print_service_diagnostics "user"
            exit 1
        fi
    else
        if ! run_system_systemctl restart "${SERVICE_NAME}"; then
            print_service_diagnostics "system"
            exit 1
        fi
        sleep 1
        if systemctl is-active --quiet "${SERVICE_NAME}" 2>/dev/null || run_system_systemctl is-active --quiet "${SERVICE_NAME}"; then
            log_ok "Service '${SERVICE_NAME}' (system) is active and running."
        else
            print_service_diagnostics "system"
            exit 1
        fi
    fi
}

show_service_status() {
    local scope
    scope="$(detect_service_scope)"

    echo "===================================================================="
    echo "SYSTEMD SERVICE STATUS (${SERVICE_NAME})"
    echo "===================================================================="
    if [[ "${scope}" == "none" ]]; then
        log_warn "systemctl is not installed on this system."
    elif [[ "${scope}" == "unregistered" ]]; then
        log_warn "Service '${SERVICE_NAME}' is not registered under system or user systemd units."
    elif [[ "${scope}" == "user" ]]; then
        systemctl --user status "${SERVICE_NAME}" --no-pager || true
    else
        if systemctl status "${SERVICE_NAME}" --no-pager 2>/dev/null; then
            true
        else
            run_system_systemctl status "${SERVICE_NAME}" --no-pager || true
        fi
    fi
    echo "===================================================================="
}

pull_latest_from_github() {
    if ! command -v git >/dev/null 2>&1 || ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        log_warn "Current directory is not an active Git repository; skipping Git pull."
        return 0
    fi

    local branch
    branch="$(git symbolic-ref --quiet --short HEAD || true)"
    if [[ -z "${branch}" ]]; then
        log_warn "Git HEAD is detached; skipping automatic git pull."
        return 0
    fi

    if ! git remote get-url origin >/dev/null 2>&1; then
        log_warn "No 'origin' Git remote configured; skipping git fetch/pull."
        return 0
    fi

    log_info "Fetching latest commits from 'origin' (branch: ${branch})..."
    git fetch origin

    local upstream=""
    upstream="$(git rev-parse --abbrev-ref --symbolic-full-name "@{u}" 2>/dev/null || true)"

    if [[ -n "${upstream}" ]]; then
        log_info "Pulling fast-forward updates from '${upstream}'..."
        if ! git pull --ff-only; then
            log_error "Fast-forward pull failed due to diverged commits or local conflicts on branch '${branch}'."
            log_error "Resolve local changes or rebase manually before running './deploy.sh deploy'."
            exit 1
        fi
        log_ok "Git working tree synchronized with '${upstream}'."
    elif git show-ref --verify --quiet "refs/remotes/origin/${branch}"; then
        log_info "Pulling fast-forward updates from 'origin/${branch}'..."
        if ! git pull --ff-only origin "${branch}"; then
            log_error "Fast-forward pull from 'origin/${branch}' failed due to local divergence or conflicts."
            log_error "Resolve local changes manually before deploying."
            exit 1
        fi
        log_ok "Git working tree synchronized with 'origin/${branch}'."
    else
        log_warn "No remote tracking branch found for '${branch}' on 'origin'; skipping git pull."
    fi
}

mode_deploy() {
    log_info "Starting Meswada deployment workflow in '${PROJECT_DIR}'..."
    require_venv
    pull_latest_from_github

    log_info "Synchronizing Python packages from requirements.txt..."
    "${VENV_PIP}" install -r requirements.txt

    log_info "Verifying local offline fonts and Editor.js bundles..."
    "${VENV_PYTHON}" download_assets.py

    log_info "Running database schema upgrade (with automatic backup when pending)..."
    "${VENV_PYTHON}" update_db.py upgrade

    log_info "Inspecting post-upgrade database schema alignment..."
    local status_rc=0
    "${VENV_PYTHON}" update_db.py status --strict || status_rc=$?
    if [[ "${status_rc}" -eq 2 ]]; then
        log_warn "Unmigrated changes exist in app/models.py. Run './venv/bin/python update_db.py migrate --apply' on your development branch."
    elif [[ "${status_rc}" -ne 0 ]]; then
        log_error "Database schema strict verification failed (exit code: ${status_rc})."
        exit "${status_rc}"
    fi

    restart_and_verify_service
    log_ok "Deployment completed successfully."
}

mode_push() {
    local custom_msg="${1:-}"
    require_venv

    if ! command -v git >/dev/null 2>&1 || ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        log_error "Current directory is not a Git repository."
        exit 1
    fi

    local branch
    branch="$(git symbolic-ref --quiet --short HEAD || true)"
    if [[ -z "${branch}" ]]; then
        log_error "Cannot push from a detached HEAD state. Checkout a branch first."
        exit 1
    fi

    log_info "Ensuring local database is aligned with current migration head..."
    "${VENV_PYTHON}" update_db.py upgrade

    local status_rc=0
    "${VENV_PYTHON}" update_db.py status --strict >/dev/null || status_rc=$?
    if [[ "${status_rc}" -eq 2 ]]; then
        local mig_label="${custom_msg:-auto_schema_update}"
        log_info "Detected unmigrated changes in app/models.py. Generating and applying migration..."
        "${VENV_PYTHON}" update_db.py migrate -m "${mig_label}" --apply
    elif [[ "${status_rc}" -ne 0 ]]; then
        log_error "Database schema verification reported an unexpected error (exit code: ${status_rc})."
        "${VENV_PYTHON}" update_db.py status
        exit "${status_rc}"
    else
        log_ok "No unmigrated schema changes in app/models.py."
    fi

    log_info "Staging tracked modifications and core migration/deployment files..."
    git add -u
    [[ -d "migrations" ]] && git add migrations/
    [[ -f "update_db.py" ]] && git add update_db.py
    [[ -f "deploy.sh" ]] && git add deploy.sh
    [[ -f "requirements.txt" ]] && git add requirements.txt
    [[ -f ".gitignore" ]] && git add .gitignore

    echo "--------------------------------------------------------------------"
    git status --short
    echo "--------------------------------------------------------------------"

    if git diff --cached --quiet; then
        log_info "No staged changes to commit."
    else
        local commit_msg="${custom_msg}"
        if [[ -z "${commit_msg}" ]]; then
            commit_msg="Update Meswada project and schema ($(date '+%Y-%m-%d %H:%M:%S'))"
        fi
        log_info "Creating Git commit: ${commit_msg}"
        git commit -m "${commit_msg}"
    fi

    if ! git remote get-url origin >/dev/null 2>&1; then
        log_error "No 'origin' remote configured. Configure it with: git remote add origin <repo-url>"
        exit 1
    fi

    if git rev-parse --abbrev-ref --symbolic-full-name "@{u}" >/dev/null 2>&1; then
        log_info "Pushing commits to remote tracking branch..."
        git push
    else
        log_info "Pushing branch '${branch}' and setting upstream to 'origin/${branch}'..."
        git push -u origin "${branch}"
    fi

    log_ok "Repository changes pushed to GitHub successfully."
}

mode_rollback() {
    log_info "Starting emergency database schema rollback (-1 revision)..."
    require_venv

    "${VENV_PYTHON}" update_db.py downgrade -1
    restart_and_verify_service

    log_ok "Rollback completed and '${SERVICE_NAME}' verified."
}

mode_status() {
    require_venv

    echo "===================================================================="
    echo "GIT REPOSITORY STATUS"
    echo "===================================================================="
    if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        local branch
        branch="$(git symbolic-ref --quiet --short HEAD || echo '<detached>')"
        echo "Active Branch: ${branch}"
        git status --short --branch
    else
        log_warn "Not an active Git repository."
    fi

    echo ""
    "${VENV_PYTHON}" update_db.py status
    echo ""
    show_service_status
}

main() {
    local action="${1:-deploy}"
    case "${action}" in
        deploy)
            mode_deploy
            ;;
        push)
            shift || true
            mode_push "${1:-}"
            ;;
        rollback)
            mode_rollback
            ;;
        status)
            mode_status
            ;;
        -h|--help|help)
            print_help
            ;;
        *)
            log_error "Unknown command: '${action}'"
            print_help
            exit 1
            ;;
    esac
}

main "$@"