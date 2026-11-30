#!/usr/bin/env bash
# Idempotent, atomic Proxmox LXC upgrade script for LocalOrchestra.
# Designed to run as the `orchestrator` user inside /opt/localorchestra.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/localorchestra}"
REMOTE="${REMOTE:-origin}"
BRANCH="${BRANCH:-main}"
SERVICE_NAME="${SERVICE_NAME:-localorchestra}"
SYSTEMD_UNIT_REL="deploy/lxc/localorchestra.service"
SYSTEMD_UNIT_DST="${SYSTEMD_UNIT_DST:-/etc/systemd/system/localorchestra.service}"
ENV_FILE="${ENV_FILE:-/etc/localorchestra/env}"
RUNNER_IMAGE="${RUNNER_IMAGE:-localorchestra-runner:latest}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8420/health}"
HEALTH_TIMEOUT_SECONDS="${HEALTH_TIMEOUT_SECONDS:-30}"
HEALTH_POLL_INTERVAL="${HEALTH_POLL_INTERVAL:-1}"
SUDO_CMD="${SUDO_CMD-sudo}"

run_sudo() {
  if [ -n "$SUDO_CMD" ]; then
    "$SUDO_CMD" "$@"
  else
    "$@"
  fi
}

log() {
  printf '[localorchestra-upgrade] %s\n' "$*"
}

read_env_var() {
  local key="$1"
  local file="$2"
  if [ ! -r "$file" ]; then
    return 0
  fi
  local line
  line="$(grep -E "^${key}=" "$file" | tail -n 1 || true)"
  if [ -z "$line" ]; then
    return 0
  fi
  local val="${line#*=}"
  val="${val%\"}"
  val="${val#\"}"
  val="${val%\'}"
  val="${val#\'}"
  printf '%s' "$val"
}

cd "$APP_DIR"

log "Fetching ${REMOTE}/${BRANCH} in ${APP_DIR}..."
git fetch --prune "$REMOTE" "$BRANCH"

PREV_SHA="$(git rev-parse HEAD)"
TARGET_SHA="$(git rev-parse "${REMOTE}/${BRANCH}")"

if [ "$PREV_SHA" = "$TARGET_SHA" ]; then
  log "Already up to date at ${PREV_SHA}; nothing to do."
  exit 0
fi

if ! git merge-base --is-ancestor "$PREV_SHA" "$TARGET_SHA"; then
  log "ERROR: ${TARGET_SHA} is not a fast-forward descendant of ${PREV_SHA}; aborting."
  exit 1
fi

CHANGED_FILES="$(git diff --name-only "$PREV_SHA" "$TARGET_SHA")"
DEPS_CHANGED=0
UNIT_CHANGED=0
RUNNER_CHANGED=0

if printf '%s\n' "$CHANGED_FILES" | grep -Eq '^(pyproject\.toml|uv\.lock)$'; then
  DEPS_CHANGED=1
fi
if printf '%s\n' "$CHANGED_FILES" | grep -Eq "^${SYSTEMD_UNIT_REL}$"; then
  UNIT_CHANGED=1
fi
if printf '%s\n' "$CHANGED_FILES" | grep -Eq '^deploy/runner/'; then
  RUNNER_CHANGED=1
fi

log "Upgrading ${PREV_SHA:0:12} -> ${TARGET_SHA:0:12} (deps=${DEPS_CHANGED}, unit=${UNIT_CHANGED}, runner=${RUNNER_CHANGED})"

# 1. Pre-stop Runner Docker image rebuild (zero downtime during build; abort before stop on failure)
if [ "$RUNNER_CHANGED" -eq 1 ]; then
  BUILD_TMPDIR="$(mktemp -d)"
  trap 'rm -rf "$BUILD_TMPDIR"' EXIT

  git archive "$TARGET_SHA" deploy/runner | tar -x -C "$BUILD_TMPDIR"
  TEMP_IMAGE="localorchestra-runner:upgrade-${TARGET_SHA:0:12}"

  BUILD_ARGS=()
  AGY_URL="$(read_env_var "AGY_INSTALL_URL" "$ENV_FILE")"
  if [ -n "$AGY_URL" ]; then
    BUILD_ARGS+=(--build-arg "AGY_INSTALL_URL=${AGY_URL}")
  fi

  log "Building updated Runner image ${TEMP_IMAGE} before stopping ${SERVICE_NAME}..."
  if ! docker build "${BUILD_ARGS[@]}" -t "$TEMP_IMAGE" -f "${BUILD_TMPDIR}/deploy/runner/Dockerfile" "$BUILD_TMPDIR"; then
    log "ERROR: Runner image build failed; aborting upgrade without stopping ${SERVICE_NAME}."
    exit 1
  fi

  docker tag "$TEMP_IMAGE" "$RUNNER_IMAGE"
  docker rmi "$TEMP_IMAGE" >/dev/null 2>&1 || true
  rm -rf "$BUILD_TMPDIR"
  trap - EXIT
  log "Promoted Runner image to ${RUNNER_IMAGE}."
fi

rollback() {
  local reason="$1"
  log "ERROR: ${reason}. Rolling back to ${PREV_SHA:0:12}..."
  git reset --hard "$PREV_SHA"
  if [ "$DEPS_CHANGED" -eq 1 ]; then
    uv sync --frozen --no-dev || true
  fi
  if [ "$UNIT_CHANGED" -eq 1 ]; then
    run_sudo install -m 0644 "${APP_DIR}/${SYSTEMD_UNIT_REL}" "$SYSTEMD_UNIT_DST" || true
    run_sudo systemctl daemon-reload || true
  fi
  run_sudo systemctl restart "$SERVICE_NAME" || true
  log "Rollback to ${PREV_SHA:0:12} complete."
  exit 1
}

# 2. Stop Orchestrator service (SIGTERM triggers graceful drain of active Runs)
log "Stopping ${SERVICE_NAME} to drain active Runs..."
run_sudo systemctl stop "$SERVICE_NAME"

# 3. Apply code, Python dependencies, and systemd unit changes
if ! git reset --hard "$TARGET_SHA"; then
  rollback "git reset --hard ${TARGET_SHA} failed"
fi

if [ "$DEPS_CHANGED" -eq 1 ]; then
  log "Syncing Python dependencies with uv..."
  if ! uv sync --frozen --no-dev; then
    rollback "uv sync failed"
  fi
fi

if [ "$UNIT_CHANGED" -eq 1 ]; then
  log "Updating systemd unit ${SYSTEMD_UNIT_DST}..."
  if ! run_sudo install -m 0644 "${APP_DIR}/${SYSTEMD_UNIT_REL}" "$SYSTEMD_UNIT_DST"; then
    rollback "installing systemd unit failed"
  fi
  if ! run_sudo systemctl daemon-reload; then
    rollback "systemctl daemon-reload failed"
  fi
fi

# 4. Start service and verify health
log "Starting ${SERVICE_NAME}..."
if ! run_sudo systemctl start "$SERVICE_NAME"; then
  rollback "systemctl start ${SERVICE_NAME} failed"
fi

log "Waiting up to ${HEALTH_TIMEOUT_SECONDS}s for ${SERVICE_NAME} health check (${HEALTH_URL})..."
DEADLINE=$((SECONDS + HEALTH_TIMEOUT_SECONDS))
HEALTHY=0
while [ "$SECONDS" -le "$DEADLINE" ]; do
  if run_sudo systemctl is-active --quiet "$SERVICE_NAME" \
     && curl -fsS --max-time 2 "$HEALTH_URL" >/dev/null 2>&1; then
    HEALTHY=1
    break
  fi
  sleep "$HEALTH_POLL_INTERVAL"
done

if [ "$HEALTHY" -ne 1 ]; then
  rollback "Health check failed after ${HEALTH_TIMEOUT_SECONDS}s"
fi

log "Upgrade to ${TARGET_SHA:0:12} succeeded and ${SERVICE_NAME} is healthy."
