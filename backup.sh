#!/usr/bin/env bash
# =============================================================================
# backup.sh — Backup con discovery automatica e destinazioni multiple
#
# Scopre i progetti da salvare leggendo il WorkingDirectory di ogni unit
# systemd attiva: nessuna lista statica da mantenere a mano.
#
# Le destinazioni sono definite in config.env come una lista di ID
# (DESTINATIONS=(...)) — ognuna con il proprio tipo (ssh / local / rclone)
# e i propri parametri (DEST_<id>_...). Puoi averne quante vuoi, anche
# più di una dello stesso tipo (es. due dischi locali diversi).
#
# Vedi config.env.example per il formato completo e commentato.
# Percorso di config alternativo: BACKUP_CONFIG=/percorso/config.env bash backup.sh
# Solo pulizia retention: bash backup.sh --prune-only  (oppure PRUNE_ONLY=1)
# =============================================================================
set -uo pipefail

PRUNE_ONLY="${PRUNE_ONLY:-0}"
for arg in "$@"; do
  case "$arg" in
    --prune-only) PRUNE_ONLY=1 ;;
    --force) FORCE=1 ;;
    -h|--help)
      sed -n '2,16p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_FILE="${BACKUP_CONFIG:-$SCRIPT_DIR/config.env}"

if [[ ! -f "$CONFIG_FILE" ]]; then
  echo "ERRORE: config.env non trovato in $SCRIPT_DIR"
  echo "Lancia setup-wizard.sh per generarlo, oppure copia config.env.example."
  exit 1
fi

# Inizializza array opzionali per evitare errori con set -u in bash 4.4+
DESTINATIONS=()
PROMOTE_TO_PARENT=()
EXCLUDE_PROJECT_PATHS=()
DOCUMENT_PATHS=()
DB_NAMES=()
RSYNC_EXCLUDES=()
ZIP_EXCLUDES=()
RCLONE_EXCLUDES=()

# shellcheck source=config.env.example
source "$CONFIG_FILE"
RSYNC_EXCLUDES+=("--exclude=._*" "--exclude=.DS_Store")

# prefisso delle cartelle di backup per le destinazioni di tipo "local"
BACKUP_PREFIX="${BACKUP_PREFIX:-backup}"
if [[ ! "$BACKUP_PREFIX" =~ ^[A-Za-z0-9._-]+$ ]]; then
  echo "ERRORE: BACKUP_PREFIX non valido ('$BACKUP_PREFIX'). Usa solo lettere, numeri, ., _, -"
  exit 1
fi

# sudo solo se non siamo già root
SUDO=""
[[ "$EUID" -ne 0 ]] && SUDO="sudo"

TIMESTAMP=$(date '+%Y-%m-%d_%H-%M')
RUN_START_EPOCH=$(date +%s)
RUN_START_ISO=$(date -Iseconds)
STATUS_OK=true
HAD_WARNINGS=false
SUMMARY=()
DEST_RESULTS=()
RUN_ERRORS=()
DB_DUMP_TMP_DIR=""
STATE_DIR="${STATE_DIR:-$SCRIPT_DIR}"
RUNS_FILE="$STATE_DIR/runs.jsonl"

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" | tee -a "${LOG_FILE:?LOG_FILE non impostato in config.env}"; }
record_error() { RUN_ERRORS+=("$*"); }
record_warn() { HAD_WARNINGS=true; }

# legge DEST_<id>_<suffisso> con un default se non impostata
get_var() {
  local id="$1" suffix="$2" default="${3:-}"
  local varname="DEST_${id}_${suffix}"
  if [[ -n "${!varname:-}" ]]; then
    printf '%s' "${!varname}"
  else
    printf '%s' "$default"
  fi
}

# determina l'utente proprietario di $HOME per salvare il crontab giusto anche sotto root
get_target_cron_user() {
  if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
    printf '%s' "$SUDO_USER"
    return
  fi
  if [[ "$EUID" -eq 0 && -n "${HOME:-}" && "$HOME" != "/root" && -d "$HOME" ]]; then
    local owner
    owner=$(stat -c %U "$HOME" 2>/dev/null || true)
    if [[ -n "$owner" && "$owner" != "UNKNOWN" ]]; then
      printf '%s' "$owner"
      return
    fi
  fi
  id -un
}

dump_crontab_for_user() {
  local user="$1" outfile="$2"
  if [[ "$EUID" -eq 0 && "$user" != "root" ]]; then
    crontab -u "$user" -l > "$outfile" 2>/dev/null || true
  else
    crontab -l > "$outfile" 2>/dev/null || true
  fi
}

is_safe_path() {
  local p="$1"
  [[ -n "$p" && "$p" != "/" && "$p" == /* && "$p" != *".."* ]]
}

# Verifica/esegue retention su cartella remota SSH ordinando per NOME (non mtime)
prune_ssh_snapshots() {
  local name="$1" host="$2" key="$3" base_path="$4" keep="$5"
  local ssh_opts=(-i "$key" -o BatchMode=yes -o ConnectTimeout=10)

  if ! is_safe_path "$base_path"; then
    log "  ERRORE [$name] BASE_PATH non sicuro per retention: '$base_path'"
    record_error "[$name] BASE_PATH non sicuro per retention"
    STATUS_OK=false
    return 1
  fi
  if [[ ! "$keep" =~ ^[0-9]+$ || "$keep" -lt 1 ]]; then
    log "  ATTENZIONE [$name] KEEP non valido ('$keep') — retention saltata."
    record_warn
    return 0
  fi

  local remote_path_q; printf -v remote_path_q '%q' "$base_path"
  local remote_cmd
  remote_cmd="base=$remote_path_q
if [ ! -d \"\$base\" ]; then
  echo \"MISSING_DIR\" >&2
  exit 2
fi
to_del=\$(find \"\$base\" -maxdepth 1 -mindepth 1 -type d -name '20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]_*' -printf '%f\n' | LC_ALL=C sort -r | tail -n +$((keep + 1)))
rc=0
if [ -n \"\$to_del\" ]; then
  while IFS= read -r d; do
    [ -n \"\$d\" ] || continue
    case \"\$d\" in
      */*|..|.) echo \"SKIP_UNSAFE:\$d\" >&2; continue ;;
    esac
    if err=\$(rm -rf -- \"\$base/\$d\" 2>&1); then
      echo \"DELETED:\$d\"
    else
      echo \"FAILED:\$d:\$err\" >&2
      rc=1
    fi
  done <<< \"\$to_del\"
fi
exit \$rc"

  local out rc
  out=$(ssh "${ssh_opts[@]}" "$host" "bash -c $(printf '%q' "$remote_cmd")" 2>&1)
  rc=$?
  if [[ $rc -ne 0 ]]; then
    log "  ERRORE [$name] pulizia retention fallita (rc=$rc): $out"
    record_error "[$name] pulizia retention fallita (rc=$rc)"
    STATUS_OK=false
    return $rc
  fi

  local count=0
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    if [[ "$line" == DELETED:* ]]; then
      ((count++))
      log "  [$name] retention: rimosso ${line#DELETED:}"
    else
      log "  [$name] retention: $line"
    fi
  done <<< "$out"
  if (( count > 0 )); then
    log "  [$name] retention: rimossi $count snapshot vecchi (mantenuti ultimi $keep)"
  fi
  return 0
}

# Verifica/esegue retention su cartella locale usando il timestamp nel nome (fallback mtime)
prune_local_snapshots() {
  local name="$1" path="$2" keep_days="$3"
  local backups_dir="$path/backups"
  [[ ! -d "$backups_dir" ]] && return 0
  if ! is_safe_path "$backups_dir"; then
    log "  ERRORE [$name] percorso backups non sicuro: '$backups_dir'"
    record_error "[$name] percorso backups non sicuro"
    STATUS_OK=false
    return 1
  fi
  if [[ ! "$keep_days" =~ ^[0-9]+$ || "$keep_days" -lt 1 ]]; then
    log "  ATTENZIONE [$name] KEEP_DAYS non valido ('$keep_days') — retention saltata."
    record_warn
    return 0
  fi

  local cutoff_epoch count=0 entry dname ts_part parsed_epoch
  cutoff_epoch=$(( $(date +%s) - keep_days * 86400 ))

  while IFS= read -r -d '' entry; do
    dname=$(basename "$entry")
    [[ -z "$dname" || "$dname" == "." || "$dname" == ".." ]] && continue
    local should_delete=false
    if [[ "$dname" == "${BACKUP_PREFIX}_"* ]]; then
      local suffix="${dname#${BACKUP_PREFIX}_}"
      if [[ "$suffix" =~ ^([0-9]{4}-[0-9]{2}-[0-9]{2})_([0-9]{2})-([0-9]{2})$ ]]; then
        ts_part="${BASH_REMATCH[1]} ${BASH_REMATCH[2]}:${BASH_REMATCH[3]}:00"
        parsed_epoch=$(date -d "$ts_part" +%s 2>/dev/null || echo "")
        if [[ -n "$parsed_epoch" && "$parsed_epoch" -lt "$cutoff_epoch" ]]; then
          should_delete=true
        fi
      else
        local mtime
        mtime=$(stat -c %Y "$entry" 2>/dev/null || echo "")
        if [[ -n "$mtime" && "$mtime" -lt "$cutoff_epoch" ]]; then
          should_delete=true
        fi
      fi
    fi

    if [[ "$should_delete" == true ]]; then
      if rm -rf -- "$entry"; then
        ((count++))
        log "  [$name] retention: rimosso $dname"
      else
        log "  ERRORE [$name] impossibile rimuovere snapshot vecchio $dname"
        record_error "[$name] rimozione fallita: $dname"
        STATUS_OK=false
      fi
    fi
  done < <(find "$backups_dir" -maxdepth 1 -mindepth 1 -type d -name "${BACKUP_PREFIX}_*" -print0 2>/dev/null)

  if (( count > 0 )); then
    log "  [$name] retention: rimossi $count snapshot più vecchi di ${keep_days}g"
  fi
  return 0
}

write_run_record() {
  local final_label="$1" mode="$2" skipped="${3:-false}" skip_reason="${4:-}"
  command -v python3 >/dev/null 2>&1 || return 0
  local end_epoch duration status
  end_epoch=$(date +%s)
  duration=$(( end_epoch - RUN_START_EPOCH ))
  if [[ "$skipped" == true ]]; then
    status="skipped"
  elif [[ "$STATUS_OK" == true && "$HAD_WARNINGS" == true ]]; then
    status="warn"
  elif [[ "$STATUS_OK" == true ]]; then
    status="ok"
  else
    status="error"
  fi

  local dest_json errors_json
  dest_json=$(printf '%s\n' "${DEST_RESULTS[@]:-}" | python3 -c 'import sys,json; print(json.dumps([l.strip() for l in sys.stdin if l.strip()]))' 2>/dev/null || echo "[]")
  errors_json=$(printf '%s\n' "${RUN_ERRORS[@]:-}" | python3 -c 'import sys,json; print(json.dumps([l.strip() for l in sys.stdin if l.strip()]))' 2>/dev/null || echo "[]")

  python3 - "$RUNS_FILE" "$TIMESTAMP" "$RUN_START_ISO" "$(date -Iseconds)" "$duration" "$status" "$mode" "$final_label" "$dest_json" "$errors_json" "$skip_reason" <<'PY' 2>/dev/null || true
import json, os, sys
path, ts, started, finished, dur, status, mode, label, dest_s, err_s, skip_reason = sys.argv[1:]
lines = []
if os.path.exists(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = [ln.rstrip("\n") for ln in f if ln.strip()]
    except OSError:
        lines = []

# Coalescenza degli skip consecutivi con lo stesso motivo (evita flood nello storico)
coalesced = False
if status == "skipped" and lines:
    try:
        prev = json.loads(lines[-1])
        if (
            prev.get("status") == "skipped"
            and prev.get("mode") == mode
            and (prev.get("skip_reason") or prev.get("message")) == (skip_reason or label)
        ):
            prev["skip_count"] = int(prev.get("skip_count", 1)) + 1
            prev.setdefault("first_seen", prev.get("started_at", started))
            prev["started_at"] = started
            prev["finished_at"] = finished
            prev["timestamp"] = ts
            prev["message"] = label
            prev["skip_reason"] = skip_reason or label
            lines[-1] = json.dumps(prev, ensure_ascii=False)
            coalesced = True
    except Exception:
        coalesced = False

if not coalesced:
    rec = {
        "timestamp": ts,
        "started_at": started,
        "finished_at": finished,
        "duration_sec": int(dur),
        "status": status,
        "mode": mode,
        "message": label,
        "destinations": json.loads(dest_s),
        "errors": json.loads(err_s),
    }
    if status == "skipped":
        rec["skip_count"] = 1
        rec["first_seen"] = started
        rec["skip_reason"] = skip_reason or label
    lines.append(json.dumps(rec, ensure_ascii=False))

lines = lines[-200:]
tmp = path + ".tmp"
with open(tmp, "w", encoding="utf-8") as f:
    f.write("\n".join(lines) + "\n")
os.chmod(tmp, 0o644)
os.replace(tmp, path)
PY
}

# Verifica se l'orologio di sistema è sincronizzato via NTP (graceful se non disponibile)
is_time_synced() {
  command -v timedatectl >/dev/null 2>&1 || return 0
  local synced
  synced=$(timedatectl show -p NTPSynchronized --value 2>/dev/null || echo "")
  [[ -z "$synced" || "$synced" == "yes" ]]
}

# Verifica se HH:MM corrente ricade nella finestra SCHEDULE_WINDOW (es. "02:45-03:55")
in_schedule_window() {
  local win="$1"
  [[ -z "$win" ]] && return 0
  if [[ ! "$win" =~ ^([0-1][0-9]|2[0-3]):([0-5][0-9])-([0-1][0-9]|2[0-3]):([0-5][0-9])$ ]]; then
    log "ATTENZIONE: SCHEDULE_WINDOW non valida ('$win') — controllo finestra ignorato."
    record_warn
    return 0
  fi
  local start_m=$(( 10#${BASH_REMATCH[1]} * 60 + 10#${BASH_REMATCH[2]} ))
  local end_m=$(( 10#${BASH_REMATCH[3]} * 60 + 10#${BASH_REMATCH[4]} ))
  local now_h now_min now_m
  now_h=$(date '+%H')
  now_min=$(date '+%M')
  now_m=$(( 10#$now_h * 60 + 10#$now_min ))
  if (( start_m <= end_m )); then
    (( now_m >= start_m && now_m <= end_m ))
  else
    # Finestra a cavallo di mezzanotte (es. 23:30-01:00)
    (( now_m >= start_m || now_m <= end_m ))
  fi
}

# =============================================================================
# 0. DUMP DATABASE (opzionale, condiviso da tutte le destinazioni)
# =============================================================================
dump_databases() {
  [[ "${ENABLE_DB_DUMP:-false}" != true ]] && return
  log "=== Dump database ==="
  DB_DUMP_TMP_DIR=$(mktemp -d)

  if ! command -v mysqldump > /dev/null 2>&1; then
    log "ATTENZIONE: mysqldump non trovato — dump database saltato."
    record_warn
    return
  fi

  if (( ${#DB_NAMES[@]} == 0 )); then
    log "ATTENZIONE: ENABLE_DB_DUMP=true ma DB_NAMES vuoto — dump saltato."
    record_warn
    return
  fi

  for db in "${DB_NAMES[@]}"; do
    [[ -z "$db" ]] && continue
    if mysqldump --defaults-extra-file="$DB_CREDENTIALS_FILE" "$db" \
        > "$DB_DUMP_TMP_DIR/${db}.sql" 2>>"$LOG_FILE"; then
      log "  Dump completato: $db"
    else
      log "  ERRORE dump database: $db"
      record_error "Dump database fallito: $db"
      STATUS_OK=false
    fi
  done
}

# =============================================================================
# 1. DISCOVERY — trova i progetti dai WorkingDirectory delle unit systemd
# =============================================================================
discover_projects() {
  log "=== Discovery progetti da systemd ==="

  local raw_dirs units=()
  mapfile -t units < <($SUDO systemctl list-units --type=service --all --no-legend --plain 2>/dev/null | awk 'NF{print $1}')
  if (( ${#units[@]} > 0 )); then
    raw_dirs=$($SUDO systemctl show -p WorkingDirectory --value -- "${units[@]}" 2>/dev/null | sed '/^$/d')
  else
    raw_dirs=""
  fi

  PROJECTS=()
  while IFS= read -r dir; do
    [[ -z "$dir" ]] && continue
    [[ "$dir" == "/" || "$dir" == "!"* ]] && continue

    if (( ${#PROMOTE_TO_PARENT[@]} > 0 )); then
      for suffix in "${PROMOTE_TO_PARENT[@]}"; do
        if [[ -n "$suffix" && "$dir" == *"/$suffix" ]]; then
          dir=$(dirname "$dir")
          break
        fi
      done
    fi

    [[ "${BACKUP_SELF:-false}" != true && "$dir" == "$SCRIPT_DIR" ]] && continue
    local skip=false
    if (( ${#EXCLUDE_PROJECT_PATHS[@]} > 0 )); then
      for excl in "${EXCLUDE_PROJECT_PATHS[@]}"; do
        [[ -n "$excl" && "$dir" == *"$excl"* ]] && skip=true && break
      done
    fi
    [[ "$skip" == true ]] && continue

    PROJECTS+=("$dir")
  done <<< "$raw_dirs"

  if (( ${#PROJECTS[@]} > 0 )); then
    mapfile -t PROJECTS < <(printf '%s\n' "${PROJECTS[@]}" | sed '/^$/d' | sort -u)
  fi

  # rimuove sottocartelle già incluse in un progetto padre della lista
  local deduped=()
  for candidate in "${PROJECTS[@]:-}"; do
    [[ -z "$candidate" ]] && continue
    local is_subpath=false
    for other in "${PROJECTS[@]:-}"; do
      [[ -z "$other" || "$candidate" == "$other" ]] && continue
      [[ "$candidate" == "$other/"* ]] && is_subpath=true && break
    done
    [[ "$is_subpath" == false ]] && deduped+=("$candidate")
  done
  PROJECTS=("${deduped[@]:-}")
  [[ -z "${PROJECTS[0]:-}" ]] && PROJECTS=()

  log "Progetti trovati (${#PROJECTS[@]}):"
  for p in "${PROJECTS[@]}"; do
    log "  - $p"
  done
}

# =============================================================================
# 2. DESTINAZIONE tipo: ssh (rsync su host remoto)
# =============================================================================
# rsync verso SSH: ignora i soli errori di chmod (destinazioni con filesystem
# FAT/exFAT che non supportano i permessi POSIX). Qualsiasi altro errore resta.
rsync_ssh() {
  local out rc filtered hard_errors
  out=$(rsync "$@" 2>&1); rc=$?
  filtered=$(grep -v -e 'failed to set permissions' \
                     -e 'some files/attrs were not transferred' <<<"$out" || true)
  [[ -n "$filtered" ]] && echo "$filtered" >> "$LOG_FILE"
  if [[ $rc -eq 23 ]]; then
    hard_errors=$(grep -v -e '^skipping non-regular file ' <<<"$filtered" || true)
    if [[ -n "$hard_errors" ]]; then
      return 23
    fi
    return 0
  fi
  return $rc
}

backup_ssh_destination() {
  local id="$1"
  local name; name=$(get_var "$id" NAME "$id")
  local host; host=$(get_var "$id" HOST)
  local key; key=$(get_var "$id" KEY)
  local base_path; base_path=$(get_var "$id" BASE_PATH)
  local keep; keep=$(get_var "$id" KEEP 4)
  local key_q; printf -v key_q '%q' "$key"
  local ssh_opts=(-i "$key" -o BatchMode=yes -o ConnectTimeout=10)
  local rsh_cmd="ssh -i $key_q -o BatchMode=yes -o ConnectTimeout=10"
  local dest_ok=true

  if [[ "$PRUNE_ONLY" == 1 ]]; then
    log "=== Retention su [$name] (SSH: $host) ==="
    if ! ssh "${ssh_opts[@]}" "$host" "echo ok" > /dev/null 2>&1; then
      log "ERRORE: [$name] non raggiungibile via SSH — saltata."
      record_error "[$name] non raggiungibile via SSH"
      STATUS_OK=false
      SUMMARY+=("❌ $name: irraggiungibile")
      DEST_RESULTS+=("$id|$name|ssh|error|irraggiungibile")
      return
    fi
    if prune_ssh_snapshots "$name" "$host" "$key" "$base_path" "$keep"; then
      SUMMARY+=("✅ $name: retention verificata")
      DEST_RESULTS+=("$id|$name|ssh|ok|retention verificata")
    else
      DEST_RESULTS+=("$id|$name|ssh|error|errore retention")
    fi
    return
  fi

  log "=== Backup verso [$name] (SSH: $host) ==="
  if ! ssh "${ssh_opts[@]}" "$host" "echo ok" > /dev/null 2>&1; then
    log "ERRORE: [$name] non raggiungibile via SSH — saltata."
    record_error "[$name] non raggiungibile via SSH"
    STATUS_OK=false
    SUMMARY+=("❌ $name: irraggiungibile")
    DEST_RESULTS+=("$id|$name|ssh|error|irraggiungibile")
    return
  fi

  local dest="$base_path/$TIMESTAMP"
  local dest_q; printf -v dest_q '%q' "$dest"
  if ! ssh "${ssh_opts[@]}" "$host" "mkdir -p -- $dest_q/projects $dest_q/documents $dest_q/systemd $dest_q/databases"; then
    log "ERRORE: [$name] impossibile creare directory remota $dest"
    record_error "[$name] mkdir fallito: $dest"
    STATUS_OK=false
    SUMMARY+=("❌ $name: mkdir fallito")
    DEST_RESULTS+=("$id|$name|ssh|error|mkdir fallito")
    return
  fi

  for src in "${PROJECTS[@]:-}"; do
    [[ -z "$src" ]] && continue
    if [[ -d "$src" ]]; then
      local pname; pname=$(basename "$src")
      rsync_ssh -rz --no-perms --no-owner --no-group "${RSYNC_EXCLUDES[@]}" --no-times --inplace \
        -e "$rsh_cmd" "$src" "$host:$dest/projects/" \
        --rsync-path="rsync --no-perms --no-owner --no-group --no-times --no-acls --no-xattrs" \
        && log "  [$name] -> $pname" \
        || { log "  ERRORE [$name] su $pname"; record_error "[$name] errore su $pname"; STATUS_OK=false; dest_ok=false; }
    fi
  done

  for f in "${DOCUMENT_PATHS[@]:-}"; do
    [[ -z "$f" ]] && continue
    if [[ -e "$f" ]]; then
      rsync_ssh -rz --no-perms --no-owner --no-group "${RSYNC_EXCLUDES[@]}" --no-times --inplace \
        -e "$rsh_cmd" "$f" "$host:$dest/documents/" \
        --rsync-path="rsync --no-perms --no-owner --no-group --no-times --no-acls --no-xattrs" \
        && log "  [$name] -> $(basename "$f") (documenti)" \
        || { log "  ERRORE [$name] su documento $(basename "$f")"; record_error "[$name] errore documento: $f"; STATUS_OK=false; dest_ok=false; }
    else
      log "  ATTENZIONE: [$name] documento non trovato (saltato): $f"
      record_warn
    fi
  done

  local tmp_systemd; tmp_systemd=$(mktemp -d)
  find /etc/systemd/system -maxdepth 1 \( -name "*.service" -o -name "*.timer" \) \
    ! -name "getty*" ! -name "serial*" -exec cp {} "$tmp_systemd/" \; 2>/dev/null
  rsync_ssh -rz --no-perms --no-owner --no-group -e "$rsh_cmd" --no-times --inplace \
        --rsync-path="rsync --no-perms --no-owner --no-group --no-times --no-acls --no-xattrs" \
    "$tmp_systemd"/ "$host:$dest/systemd/" \
    || { log "  ERRORE [$name] su unit systemd"; record_error "[$name] errore unit systemd"; STATUS_OK=false; dest_ok=false; }
  rm -rf "$tmp_systemd"

  if [[ -n "$DB_DUMP_TMP_DIR" && -d "$DB_DUMP_TMP_DIR" && -n "$(ls -A "$DB_DUMP_TMP_DIR" 2>/dev/null)" ]]; then
    rsync_ssh -rz --no-perms --no-owner --no-group -e "$rsh_cmd" --no-times --inplace \
        --rsync-path="rsync --no-perms --no-owner --no-group --no-times --no-acls --no-xattrs" \
      "$DB_DUMP_TMP_DIR"/ "$host:$dest/databases/" \
      || { log "  ERRORE [$name] su dump database"; record_error "[$name] errore dump database"; STATUS_OK=false; dest_ok=false; }
    log "  [$name] -> dump database"
  fi

  local cron_user; cron_user=$(get_target_cron_user)
  local tmp_cron; tmp_cron=$(mktemp)
  dump_crontab_for_user "$cron_user" "$tmp_cron"
  rsync_ssh -rz --no-perms --no-owner --no-group -e "$rsh_cmd" --no-times --inplace \
        --rsync-path="rsync --no-perms --no-owner --no-group --no-times --no-acls --no-xattrs" \
    "$tmp_cron" "$host:$dest/documents/crontab-backup.txt" \
    || { log "  ERRORE [$name] su crontab ($cron_user)"; record_error "[$name] errore crontab"; STATUS_OK=false; dest_ok=false; }
  if [[ "$EUID" -eq 0 && "$cron_user" != "root" ]]; then
    local tmp_rcron; tmp_rcron=$(mktemp)
    dump_crontab_for_user "root" "$tmp_rcron"
    if [[ -s "$tmp_rcron" ]]; then
      rsync_ssh -rz --no-perms --no-owner --no-group -e "$rsh_cmd" --no-times --inplace \
        --rsync-path="rsync --no-perms --no-owner --no-group --no-times --no-acls --no-xattrs" \
        "$tmp_rcron" "$host:$dest/documents/crontab-root-backup.txt" || true
    fi
    rm -f "$tmp_rcron"
  fi
  rm -f "$tmp_cron"

  prune_ssh_snapshots "$name" "$host" "$key" "$base_path" "$keep" || dest_ok=false

  if [[ "$dest_ok" == true ]]; then
    log "  → [$name] completata in $dest"
    SUMMARY+=("✅ $name: $dest")
    DEST_RESULTS+=("$id|$name|ssh|ok|$dest")
  else
    log "  → [$name] completata con errori in $dest"
    SUMMARY+=("⚠️ $name: errori in $dest")
    DEST_RESULTS+=("$id|$name|ssh|error|errori in $dest")
  fi
}

# =============================================================================
# 3. DESTINAZIONE tipo: local (cartella locale — USB, disco, o cartella
#    sincronizzata da un client esterno tipo Dropbox/Nextcloud/ecc.)
# =============================================================================
zip_project() {
  zip -r -q "$@"; local rc=$?
  if [[ $rc -eq 18 ]]; then
    log "  ATTENZIONE: file spariti durante lo zip (ignorato)"
    record_warn
    return 0
  fi
  return $rc
}

backup_local_destination() {
  local id="$1"
  local name; name=$(get_var "$id" NAME "$id")
  local path; path=$(get_var "$id" PATH)
  local keep_days; keep_days=$(get_var "$id" KEEP_DAYS 30)
  local require_mount; require_mount=$(get_var "$id" REQUIRE_MOUNT true)
  local dest_ok=true

  if [[ "$PRUNE_ONLY" == 1 ]]; then
    log "=== Retention su [$name] ($path) ==="
    if [[ "$require_mount" == true ]] && ! mountpoint -q "$path"; then
      log "ERRORE: [$name] non montata su $path — saltata."
      record_error "[$name] non montata"
      STATUS_OK=false
      SUMMARY+=("❌ $name: non montata")
      DEST_RESULTS+=("$id|$name|local|error|non montata")
      return
    fi
    if prune_local_snapshots "$name" "$path" "$keep_days"; then
      SUMMARY+=("✅ $name: retention verificata")
      DEST_RESULTS+=("$id|$name|local|ok|retention verificata")
    else
      DEST_RESULTS+=("$id|$name|local|error|errore retention")
    fi
    return
  fi

  log "=== Backup verso [$name] ($path) ==="

  if [[ "$require_mount" == true ]]; then
    if ! mountpoint -q "$path"; then
      log "ERRORE: [$name] non montata su $path — saltata."
      record_error "[$name] non montata"
      STATUS_OK=false
      SUMMARY+=("❌ $name: non montata")
      DEST_RESULTS+=("$id|$name|local|error|non montata")
      return
    fi
  else
    if ! mkdir -p "$path" 2>/dev/null; then
      log "ERRORE: [$name] impossibile creare/accedere a $path — saltata."
      record_error "[$name] percorso non accessibile"
      STATUS_OK=false
      SUMMARY+=("❌ $name: percorso non accessibile")
      DEST_RESULTS+=("$id|$name|local|error|percorso non accessibile")
      return
    fi
  fi

  local dest="$path/backups/${BACKUP_PREFIX}_$TIMESTAMP"
  if ! mkdir -p "$dest/projects" "$dest/documents" "$dest/systemd" "$dest/databases"; then
    log "ERRORE: [$name] impossibile creare directory $dest"
    record_error "[$name] mkdir fallito: $dest"
    STATUS_OK=false
    SUMMARY+=("❌ $name: mkdir fallito")
    DEST_RESULTS+=("$id|$name|local|error|mkdir fallito")
    return
  fi

  for src in "${PROJECTS[@]:-}"; do
    [[ -z "$src" ]] && continue
    if [[ -d "$src" ]]; then
      local pname; pname=$(basename "$src")
      zip_project "$dest/projects/${pname}.zip" "$src" "${ZIP_EXCLUDES[@]}" \
        && log "  [$name] -> ${pname}.zip" \
        || { log "  ERRORE [$name] su $pname"; record_error "[$name] errore su $pname"; STATUS_OK=false; dest_ok=false; }
    fi
  done

  for f in "${DOCUMENT_PATHS[@]:-}"; do
    [[ -z "$f" ]] && continue
    if [[ -e "$f" ]]; then
      if cp -rL "$f" "$dest/documents/" 2>>"$LOG_FILE"; then
        log "  [$name] -> $(basename "$f") (documenti)"
      else
        log "  ERRORE [$name] copia documento fallita: $f"
        record_error "[$name] errore documento: $f"
        STATUS_OK=false
        dest_ok=false
      fi
    else
      log "  ATTENZIONE: [$name] documento non trovato (saltato): $f"
      record_warn
    fi
  done

  find /etc/systemd/system -maxdepth 1 \( -name "*.service" -o -name "*.timer" \) \
    ! -name "getty*" ! -name "serial*" -exec cp {} "$dest/systemd/" \; 2>/dev/null

  if [[ -n "$DB_DUMP_TMP_DIR" && -d "$DB_DUMP_TMP_DIR" && -n "$(ls -A "$DB_DUMP_TMP_DIR" 2>/dev/null)" ]]; then
    cp -r "$DB_DUMP_TMP_DIR"/* "$dest/databases/" 2>/dev/null \
      || { log "  ERRORE [$name] copia dump database fallita"; record_error "[$name] errore dump db"; STATUS_OK=false; dest_ok=false; }
    log "  [$name] -> dump database"
  fi

  local cron_user; cron_user=$(get_target_cron_user)
  dump_crontab_for_user "$cron_user" "$dest/documents/crontab-backup.txt"
  if [[ "$EUID" -eq 0 && "$cron_user" != "root" ]]; then
    local tmp_rcron; tmp_rcron=$(mktemp)
    dump_crontab_for_user "root" "$tmp_rcron"
    if [[ -s "$tmp_rcron" ]]; then
      cp "$tmp_rcron" "$dest/documents/crontab-root-backup.txt" 2>/dev/null || true
    fi
    rm -f "$tmp_rcron"
  fi

  # Se la cartella non è un mount point (es. sync cloud come MegaSync),
  # allinea il proprietario degli snapshot a quello di $path per evitare cartelle root-only.
  if [[ "$require_mount" != true && "$EUID" -eq 0 ]]; then
    local p_uid p_gid
    p_uid=$(stat -c %u "$path" 2>/dev/null || echo 0)
    p_gid=$(stat -c %g "$path" 2>/dev/null || echo 0)
    if [[ "$p_uid" -ne 0 ]]; then
      chown -R "${p_uid}:${p_gid}" "$path/backups" "$dest" 2>/dev/null || true
    fi
  fi

  prune_local_snapshots "$name" "$path" "$keep_days" || dest_ok=false

  local total_size; total_size=$(du -sh "$dest" | cut -f1)
  if [[ "$dest_ok" == true ]]; then
    log "  → [$name] completata — $total_size in $dest"
    SUMMARY+=("✅ $name: $total_size in $dest")
    DEST_RESULTS+=("$id|$name|local|ok|$total_size in $dest")
  else
    log "  → [$name] completata con errori — $total_size in $dest"
    SUMMARY+=("⚠️ $name: errori ($total_size) in $dest")
    DEST_RESULTS+=("$id|$name|local|error|errori ($total_size)")
  fi
}

# =============================================================================
# 4. DESTINAZIONE tipo: rclone (cloud vero — Drive, S3, Backblaze, ecc.)
# =============================================================================
backup_rclone_destination() {
  local id="$1"
  local name; name=$(get_var "$id" NAME "$id")
  local remote; remote=$(get_var "$id" REMOTE)
  local dest_ok=true

  if [[ "$PRUNE_ONLY" == 1 ]]; then
    log "=== Retention su [$name] (rclone: $remote): nessuna rotazione automatica ==="
    DEST_RESULTS+=("$id|$name|rclone|ok|nessuna rotazione")
    return
  fi

  log "=== Backup verso [$name] (rclone: $remote) ==="
  if ! command -v rclone > /dev/null 2>&1; then
    log "ERRORE: rclone non installato — [$name] saltata."
    record_error "[$name] rclone non installato"
    STATUS_OK=false
    SUMMARY+=("❌ $name: rclone non installato")
    DEST_RESULTS+=("$id|$name|rclone|error|rclone non installato")
    return
  fi

  local dest="$remote/$TIMESTAMP"
  for src in "${PROJECTS[@]:-}"; do
    [[ -z "$src" ]] && continue
    if [[ -d "$src" ]]; then
      local pname; pname=$(basename "$src")
      rclone copy "$src" "$dest/projects/$pname" "${RCLONE_EXCLUDES[@]}" \
        && log "  [$name] -> $pname" \
        || { log "  ERRORE [$name] su $pname"; record_error "[$name] errore su $pname"; STATUS_OK=false; dest_ok=false; }
    fi
  done

  for f in "${DOCUMENT_PATHS[@]:-}"; do
    [[ -z "$f" ]] && continue
    if [[ -e "$f" ]]; then
      rclone copy "$f" "$dest/documents/$(basename "$f")" \
        && log "  [$name] -> $(basename "$f") (documenti)" \
        || { log "  ERRORE [$name] su documento $(basename "$f")"; record_error "[$name] errore documento: $f"; STATUS_OK=false; dest_ok=false; }
    else
      log "  ATTENZIONE: [$name] documento non trovato (saltato): $f"
      record_warn
    fi
  done

  if [[ "$dest_ok" == true ]]; then
    log "  → [$name] completata in $dest"
    SUMMARY+=("✅ $name: $dest")
    DEST_RESULTS+=("$id|$name|rclone|ok|$dest")
  else
    log "  → [$name] completata con errori in $dest"
    SUMMARY+=("⚠️ $name: errori in $dest")
    DEST_RESULTS+=("$id|$name|rclone|error|errori in $dest")
  fi
}

# =============================================================================
# 5. NOTIFICA
# =============================================================================
send_notification() {
  [[ "${ENABLE_NOTIFICATIONS:-false}" != true ]] && return
  if [[ -z "${NOTIFY_BOT_TOKEN:-}" || -z "${NOTIFY_CHAT_ID:-}" ]]; then
    log "ATTENZIONE: ENABLE_NOTIFICATIONS=true ma credenziali mancanti — notifica saltata."
    return
  fi
  local message="$FINAL_STATUS"$'\n'"$(printf '%s\n' "${SUMMARY[@]}")"
  curl -s -X POST "https://api.telegram.org/bot${NOTIFY_BOT_TOKEN}/sendMessage" \
    -d chat_id="${NOTIFY_CHAT_ID}" \
    --data-urlencode text="${message}" > /dev/null
}

# =============================================================================
# ESECUZIONE
# =============================================================================
# --- protezione: lock + intervallo minimo tra due backup ---
# Salta i run ravvicinati (riavvii, recuperi del timer, avvii doppi).
# Per forzare: sudo FORCE=1 bash backup.sh
LAST_RUN_FILE="$STATE_DIR/.last_run"
MIN_INTERVAL_HOURS="${MIN_INTERVAL_HOURS:-12}"
MIN_UPTIME_MINUTES="${MIN_UPTIME_MINUTES:-15}"
REQUIRE_TIME_SYNC="${REQUIRE_TIME_SYNC:-true}"
SCHEDULE_WINDOW="${SCHEDULE_WINDOW:-}"
MAX_AGE_HOURS="${MAX_AGE_HOURS:-0}"

RUN_MODE="backup"
[[ "$PRUNE_ONLY" == 1 ]] && RUN_MODE="prune"

# Guardie idempotenti (ordine: NTP sync -> uptime -> lock -> finestra/catch-up -> intervallo minimo)
if [[ "$PRUNE_ONLY" != 1 && "${FORCE:-0}" != 1 ]]; then
  if [[ "$REQUIRE_TIME_SYNC" == true ]] && ! is_time_synced; then
    log "Orologio non ancora sincronizzato via NTP — salto."
    write_run_record "Saltato: orologio non sincronizzato NTP" "$RUN_MODE" true "ntp_unsynced"
    exit 0
  fi

  if (( $(cut -d. -f1 /proc/uptime) < MIN_UPTIME_MINUTES * 60 )); then
    log "Sistema acceso da meno di ${MIN_UPTIME_MINUTES} min (avvio dopo reboot) — salto."
    write_run_record "Saltato: uptime < ${MIN_UPTIME_MINUTES} min" "$RUN_MODE" true "low_uptime"
    exit 0
  fi
fi

exec 9>"$STATE_DIR/.backup.lock"
if ! flock -n 9; then
  log "Backup già in esecuzione — salto."
  exit 0
fi

if [[ "$PRUNE_ONLY" != 1 && "${FORCE:-0}" != 1 ]]; then
  last_age=""
  if [[ -f "$LAST_RUN_FILE" ]]; then
    last_age=$(( $(date +%s) - $(stat -c %Y "$LAST_RUN_FILE") ))
  fi

  # Controllo finestra oraria con catch-up automatico se superato MAX_AGE_HOURS
  if [[ -n "$SCHEDULE_WINDOW" ]] && ! in_schedule_window "$SCHEDULE_WINDOW"; then
    if [[ "$MAX_AGE_HOURS" =~ ^[0-9]+$ && "$MAX_AGE_HOURS" -gt 0 ]]; then
      if [[ -z "$last_age" || "$last_age" -gt $(( MAX_AGE_HOURS * 3600 )) ]]; then
        log "Fuori finestra ($SCHEDULE_WINDOW), ma ultimo backup riuscito mancante o più vecchio di ${MAX_AGE_HOURS}h — eseguo catch-up."
      else
        log "Fuori finestra ($SCHEDULE_WINDOW) e ultimo backup riuscito $((last_age / 3600))h fa (max ${MAX_AGE_HOURS}h) — salto."
        write_run_record "Saltato: fuori finestra (${SCHEDULE_WINDOW})" "$RUN_MODE" true "outside_window"
        exit 0
      fi
    else
      log "Fuori finestra ($SCHEDULE_WINDOW) — salto."
      write_run_record "Saltato: fuori finestra (${SCHEDULE_WINDOW})" "$RUN_MODE" true "outside_window"
      exit 0
    fi
  fi

  if [[ -n "$last_age" ]] && (( last_age < MIN_INTERVAL_HOURS * 3600 )); then
    log "Ultimo backup riuscito $((last_age / 60)) min fa (minimo ${MIN_INTERVAL_HOURS}h) — salto."
    write_run_record "Saltato: intervallo < ${MIN_INTERVAL_HOURS}h" "$RUN_MODE" true "min_interval"
    exit 0
  fi
fi

if [[ "$PRUNE_ONLY" == 1 ]]; then
  log "=== Pulizia retention avviata — $TIMESTAMP ==="
else
  log "=== Backup avviato — $TIMESTAMP ==="
  dump_databases
  discover_projects
fi

if [[ "${#DESTINATIONS[@]}" -eq 0 ]]; then
  log "ATTENZIONE: nessuna destinazione configurata in DESTINATIONS — nulla da fare."
  record_warn
fi

for id in "${DESTINATIONS[@]:-}"; do
  [[ -z "$id" ]] && continue
  typevar="DEST_${id}_TYPE"
  type="${!typevar:-}"
  case "$type" in
    ssh)    backup_ssh_destination "$id" ;;
    local)  backup_local_destination "$id" ;;
    rclone) backup_rclone_destination "$id" ;;
    *)
      log "ATTENZIONE: destinazione '$id' ha TYPE mancante o sconosciuto ('$type') — saltata."
      record_error "Destinazione '$id' con TYPE sconosciuto ('$type')"
      STATUS_OK=false
      ;;
  esac
done

if [[ "$PRUNE_ONLY" == 1 ]]; then
  if [[ "$STATUS_OK" == true ]]; then
    FINAL_STATUS="✅ Retention completata ($TIMESTAMP)"
  else
    FINAL_STATUS="⚠️ Retention completata con errori ($TIMESTAMP) — controllare log"
  fi
else
  if [[ "$STATUS_OK" == true ]]; then
    FINAL_STATUS="✅ Backup completato ($TIMESTAMP)"
  else
    FINAL_STATUS="⚠️ Backup completato con errori ($TIMESTAMP) — controllare log"
  fi
fi
log "=== $FINAL_STATUS ==="

write_run_record "$FINAL_STATUS" "$RUN_MODE" false

if [[ "$PRUNE_ONLY" != 1 ]]; then
  send_notification
fi

[[ -n "$DB_DUMP_TMP_DIR" && -d "$DB_DUMP_TMP_DIR" ]] && rm -rf "$DB_DUMP_TMP_DIR"

if [[ "$STATUS_OK" == true ]]; then
  [[ "$PRUNE_ONLY" != 1 ]] && touch "$LAST_RUN_FILE"
  exit 0
fi
exit 1
