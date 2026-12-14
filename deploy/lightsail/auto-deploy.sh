#!/usr/bin/env bash
set -Eeuo pipefail

export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

APP_DIR=/opt/lisa/app-lightsail
APP_USER=ubuntu
BRANCH=main
ENV_FILE="$APP_DIR/.env.lightsail"
COMPOSE_FILE="$APP_DIR/compose.lightsail.yaml"
BACKUP_DIR=/var/backups/lisa
STATE_DIR=/var/lib/lisa-auto-deploy
SUCCESS_FILE="$STATE_DIR/last-successful-commit"
FAILED_FILE="$STATE_DIR/failed-commit"
LOCK_FILE=/run/lock/lisa-auto-deploy.lock

log() {
    printf '%s %s\n' "$(date --iso-8601=seconds)" "$*"
}

fail() {
    log "ERROR: $*"
    return 1
}

git_as_app() {
    runuser -u "$APP_USER" -- git -C "$APP_DIR" "$@"
}

compose() {
    docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" "$@"
}

write_state() {
    local file="$1"
    local value="$2"
    local temporary="${file}.tmp.$$"

    printf '%s\n' "$value" > "$temporary"
    chmod 600 "$temporary"
    mv -f -- "$temporary" "$file"
}

prune_backups() {
    local backup
    local -a old_backups

    mapfile -t old_backups < <(
        find "$BACKUP_DIR" -maxdepth 1 -type f -name 'lisa-*.dump' \
            -printf '%T@ %p\n' |
            sort -rn |
            tail -n +8 |
            cut -d' ' -f2-
    )

    for backup in "${old_backups[@]}"; do
        rm -f -- "$backup"
    done
}

create_backup() {
    local target="$1"
    local name
    local temporary
    local destination

    install -d -o root -g root -m 0700 "$BACKUP_DIR"
    umask 077
    name="lisa-$(date -u +%Y%m%dT%H%M%SZ)-${target:0:12}.dump"
    temporary="$BACKUP_DIR/.${name}.tmp"
    destination="$BACKUP_DIR/$name"

    if ! compose exec -T db pg_dump -U lisa_app -d platform -Fc > "$temporary"; then
        rm -f -- "$temporary"
        return 1
    fi

    if [[ ! -s "$temporary" ]]; then
        rm -f -- "$temporary"
        return 1
    fi

    mv -- "$temporary" "$destination"
    prune_backups
    log "Created database backup: $destination"
}

if [[ "$EUID" -ne 0 ]]; then
    fail "Run this service as root."
    exit 1
fi

for command in curl docker flock git install runuser; do
    if ! command -v "$command" >/dev/null 2>&1; then
        fail "Required command is missing: $command"
        exit 1
    fi
done

if [[ ! -d "$APP_DIR/.git" || ! -r "$ENV_FILE" || ! -f "$COMPOSE_FILE" ]]; then
    fail "Deployment checkout or .env.lightsail is missing."
    exit 1
fi

install -d -o root -g root -m 0755 "$STATE_DIR"
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    log "Another deployment check is already running."
    exit 0
fi

if [[ "$(git_as_app rev-parse --abbrev-ref HEAD)" != "$BRANCH" ]]; then
    fail "The checkout is not on branch $BRANCH."
    exit 1
fi

if [[ -n "$(git_as_app status --porcelain)" ]]; then
    fail "The deployment checkout has local changes; refusing to overwrite them."
    exit 1
fi

git_as_app fetch --quiet origin "$BRANCH"
current_commit="$(git_as_app rev-parse HEAD)"
target_commit="$(git_as_app rev-parse "origin/$BRANCH")"

if ! git_as_app merge-base --is-ancestor "$current_commit" "$target_commit"; then
    fail "origin/$BRANCH is not a fast-forward from the current checkout."
    exit 1
fi

last_successful=""
last_failed=""
if [[ -r "$SUCCESS_FILE" ]]; then
    last_successful="$(<"$SUCCESS_FILE")"
fi
if [[ -r "$FAILED_FILE" ]]; then
    last_failed="$(<"$FAILED_FILE")"
fi

if [[ "$current_commit" == "$target_commit" && "$last_successful" == "$target_commit" ]]; then
    log "Already deployed $target_commit."
    exit 0
fi

if [[ "$last_failed" == "$target_commit" ]]; then
    log "Commit $target_commit previously failed; clear $FAILED_FILE to retry."
    exit 0
fi

comparison_commit="$current_commit"
if [[ -n "$last_successful" ]] &&
    git_as_app cat-file -e "${last_successful}^{commit}" 2>/dev/null &&
    git_as_app merge-base --is-ancestor "$last_successful" "$target_commit"; then
    comparison_commit="$last_successful"
fi

changed_files="$(git_as_app diff --name-only "$comparison_commit" "$target_commit")"
deploy_required=0
while IFS= read -r changed_file; do
    case "$changed_file" in
        application/*|compose.lightsail.yaml|deploy/lightsail/Caddyfile)
            deploy_required=1
            ;;
    esac
done <<< "$changed_files"

attempting_deploy=0
record_failure() {
    local result=$?
    trap - EXIT
    if [[ "$attempting_deploy" -eq 1 && "$result" -ne 0 ]]; then
        write_state "$FAILED_FILE" "$target_commit" || true
        log "Deployment failed for $target_commit; inspect journal before retrying."
    fi
    exit "$result"
}
trap record_failure EXIT

if [[ "$deploy_required" -eq 1 ]]; then
    attempting_deploy=1
    if ! create_backup "$target_commit"; then
        fail "Database backup failed; deployment was not started."
        exit 1
    fi
fi

git_as_app merge --ff-only "origin/$BRANCH"

if [[ "$deploy_required" -eq 0 ]]; then
    write_state "$SUCCESS_FILE" "$target_commit"
    rm -f -- "$FAILED_FILE"
    log "Synchronized $target_commit; no application files changed."
    exit 0
fi

compose config --quiet
compose build api
compose build marketing-worker
compose build web
compose up -d

healthy=0
for attempt in $(seq 1 30); do
    if curl --fail --silent --output /dev/null --max-time 5 http://127.0.0.1:8080/health/ready &&
        curl --fail --silent --output /dev/null --max-time 5 http://127.0.0.1:8080/; then
        healthy=1
        break
    fi
    sleep 10
done

if [[ "$healthy" -ne 1 ]]; then
    fail "Application health checks did not pass within five minutes."
    exit 1
fi

compose exec -T api alembic current

worker_container="$(compose ps -q marketing-worker)"
if [[ -z "$worker_container" ]] ||
    [[ "$(docker inspect --format '{{.State.Status}}' "$worker_container")" != "running" ]]; then
    fail "Marketing worker is not running."
    exit 1
fi

write_state "$SUCCESS_FILE" "$target_commit"
rm -f -- "$FAILED_FILE"
log "Successfully deployed $target_commit."
