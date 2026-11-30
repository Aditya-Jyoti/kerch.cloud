#!/usr/bin/env bash
# Nightly restic backup of the primary node's stateful data to OneDrive.
# Installed by bootstrap.sh as /usr/local/sbin/kerch-backup and run as root by
# kerch-backup.timer, so it can read files owned by any container UID.
#
# Settings live in /etc/kerch/backup.env (see bootstrap.sh). restic talks to
# OneDrive through rclone, using the [onedrive] remote in RCLONE_CONFIG.
set -uo pipefail

ENV_FILE=/etc/kerch/backup.env
# shellcheck source=/dev/null
. "$ENV_FILE"

: "${RESTIC_REPOSITORY:?set in $ENV_FILE}"
: "${RESTIC_PASSWORD_FILE:?set in $ENV_FILE}"
: "${RCLONE_CONFIG:?set in $ENV_FILE}"
: "${BACKUP_PATHS:?set in $ENV_FILE}"
export RESTIC_REPOSITORY RESTIC_PASSWORD_FILE RCLONE_CONFIG
HOST=$(hostname)

notify() { # priority tags title message
  [ -n "${NTFY_URL:-}" ] || return 0
  curl -fsS -m 10 -H "Title: $3" -H "Priority: $1" -H "Tags: $2" -d "$4" "$NTFY_URL" >/dev/null 2>&1 || true
}

fail() {
  echo "backup FAILED: $1" >&2
  notify urgent "x,rotating_light" "$HOST backup FAILED" "$1"
  exit 1
}

# First run: create the repository.
if ! restic cat config >/dev/null 2>&1; then
  echo "initialising restic repository $RESTIC_REPOSITORY"
  restic init || fail "restic init failed for $RESTIC_REPOSITORY"
fi

read -r -a paths <<<"$BACKUP_PATHS"
excludes=()
for pattern in ${BACKUP_EXCLUDES:-}; do excludes+=(--exclude "$pattern"); done

start=$(date +%s)
out=$(restic backup "${paths[@]}" "${excludes[@]}" --tag nightly --one-file-system 2>&1)
rc=$?
echo "$out"
# restic exits 3 when some files could not be read; the snapshot still exists.
if [ $rc -ne 0 ] && [ $rc -ne 3 ]; then
  fail "restic backup exited $rc
$(echo "$out" | tail -8)"
fi

restic forget --prune --tag nightly \
  --keep-daily "${KEEP_DAILY:-7}" --keep-weekly "${KEEP_WEEKLY:-4}" --keep-monthly "${KEEP_MONTHLY:-6}" \
  || fail "restic forget/prune failed"

summary=$(echo "$out" | grep -E "^(Added to the repository|processed)" | tr '\n' ' ')
took=$(( $(date +%s) - start ))
if [ $rc -eq 3 ]; then
  notify high "warning" "$HOST backup finished with warnings" "Some files could not be read. ${summary}(${took}s)"
else
  notify default "white_check_mark" "$HOST backup completed" "${summary}(${took}s)"
fi
