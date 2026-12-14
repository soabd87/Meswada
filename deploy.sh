#!/usr/bin/env bash
# deploy.sh
# Local schema migration, service restart, and GitHub publishing automation utility for Meswada.

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

PROJECT_DIR="$(pwd)"
VENV_PYTHON="./venv/bin/python"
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
Meswada Schema, Service & GitHub Publishing Utility
Usage:
  ./deploy.sh                       1) Check DB schema (generate & apply migration if changed, skip if not)
                                    2) Restart and verify ${SERVICE_NAME}
                                    3) Stage all non-ignored project files, commit, and push to GitHub
  ./deploy.sh -m "commit message"   Run the full workflow above with a custom Git commit message
  ./deploy.sh push ["commit msg"]   Alias for running the full workflow above
  ./deploy.sh rollback              Roll back database schema one step (downgrade -1) with
                                    automatic atomic backup and restart ${SERVICE_NAME}
  ./deploy.sh status                Display Git status, database schema status, and
                                    ${SERVICE_NAME} runtime status
  ./deploy.sh --help | -h           Display this help message
EOF
}

require_venv() {
    if [[ ! -x "${VENV_PYTHON}" ]]; then
        log_error "Virtual environment Python executable not found at '${VENV_PYTHON}'."
        log_error "Create it first with: python3 -m venv venv && ./venv/bin/pip install -r requirements.txt"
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

check_and_migrate_database() {
    local custom_msg="${1:-}"

    log_info "Checking database schema alignment in '${PROJECT_DIR}'..."
    "${VENV_PYTHON}" update_db.py upgrade

    local status_rc=0
    "${VENV_PYTHON}" update_db.py status --strict >/dev/null || status_rc=$?

    if [[ "${status_rc}" -eq 2 ]]; then
        local mig_label="${custom_msg:-auto_schema_update}"
        log_info "Detected schema updates in app/models.py. Generating version file and upgrading database..."
        "${VENV_PYTHON}" update_db.py migrate -m "${mig_label}" --apply
    elif [[ "${status_rc}" -eq 0 ]]; then
        log_ok "No database schema updates detected; skipping migration generation."
    else
        log_error "Database schema verification failed (exit code: ${status_rc})."
        "${VENV_PYTHON}" update_db.py status
        exit "${status_rc}"
    fi
}

verify_no_sensitive_staged_files() {
    local forbidden_staged=""
    forbidden_staged="$(git diff --cached --name-only | grep -E '^(database\.db|.*\.db|.*\.sqlite|.*\.sqlite3|Meswada\.md|backups/|app/static/uploads/|\.env$)' || true)"

    if [[ -n "${forbidden_staged}" ]]; then
        log_error "Aborted push: sensitive or local-only files were detected in the Git staging area:"
        printf "%s\n" "${forbidden_staged}" >&2
        log_error "Untrack them first using: git rm --cached <file>"
        exit 1
    fi
}

push_changes_to_github() {
    local custom_msg="${1:-}"

    if ! command -v git >/dev/null 2>&1 || ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        log_error "Current directory is not an active Git repository."
        exit 1
    fi

    local branch
    branch="$(git symbolic-ref --quiet --short HEAD || true)"
    if [[ -z "${branch}" ]]; then
        log_error "Cannot push from a detached HEAD state. Checkout a branch first."
        exit 1
    fi

    if ! git remote get-url origin >/dev/null 2>&1; then
        log_error "No 'origin' Git remote configured. Configure it with: git remote add origin <repo-url>"
        exit 1
    fi

    log_info "Staging all project files (respecting .gitignore)..."
    git add -A
    verify_no_sensitive_staged_files

    echo "--------------------------------------------------------------------"
    git status --short
    echo "--------------------------------------------------------------------"

    if git diff --cached --quiet; then
        log_info "No new file modifications to commit."
    else
        local commit_msg="${custom_msg}"
        if [[ -z "${commit_msg}" ]]; then
            commit_msg="Update Meswada project ($(date '+%Y-%m-%d %H:%M:%S'))"
        fi
        log_info "Creating Git commit: ${commit_msg}"
        git commit -m "${commit_msg}"
    fi

    if git rev-parse --abbrev-ref --symbolic-full-name "@{u}" >/dev/null 2>&1; then
        log_info "Pushing branch '${branch}' to GitHub..."
        git push
    else
        log_info "Pushing branch '${branch}' and setting upstream to 'origin/${branch}'..."
        git push -u origin "${branch}"
    fi

    log_ok "All project updates pushed to GitHub successfully."
}

mode_publish() {
    local custom_msg="${1:-}"
    require_venv

    # Step 1: Verify DB schema and auto-generate/apply migration if models changed
    check_and_migrate_database "${custom_msg}"

    # Step 2: Restart meswada.service and verify active state before pushing
    restart_and_verify_service

    # Step 3: Stage all non-ignored files, commit, and push to GitHub
    push_changes_to_github "${custom_msg}"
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
    if [[ $# -eq 0 ]]; then
        mode_publish ""
        return 0
    fi

    case "$1" in
        push|publish)
            shift || true
            if [[ "${1:-}" == "-m" || "${1:-}" == "--message" ]]; then
                shift || true
            fi
            mode_publish "${1:-}"
            ;;
        -m|--message)
            shift || true
            if [[ $# -eq 0 || -z "${1:-}" ]]; then
                log_error "Option '-m' requires a commit message."
                exit 1
            fi
            mode_publish "$1"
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
            log_error "Unknown command or option: '$1'"
            print_help
            exit 1
            ;;
    esac
}

main "$@"