#!/usr/bin/env bash
set -u -o pipefail

log() {
  /usr/bin/logger -t minti-tmp-retention -- "$*"
  printf '%s\n' "$*"
}

while IFS= read -r -d '' path; do
  if /usr/bin/lsof +D "$path" >/dev/null 2>&1; then
    log "SKIP open_handles path=$path"
    continue
  fi

  size=$(/usr/bin/du -shx "$path" 2>/dev/null | /usr/bin/awk '{print $1}')
  if /usr/bin/lsof +D "$path" >/dev/null 2>&1; then
    log "SKIP open_handles_recheck path=$path"
    continue
  fi
  if /usr/bin/rm -rf -- "$path"; then
    log "DELETED path=$path size=${size:-unknown}"
  else
    log "ERROR delete_failed path=$path size=${size:-unknown}"
  fi
done < <(/usr/bin/find /tmp -xdev -mindepth 1 -maxdepth 1 -type d -name 'minti-*' -mmin +2880 -print0)
