#!/usr/bin/env bash

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
REPORT_SCRIPT="$SCRIPT_DIR/report_parking.py"

STATE_DIR="${HOME_TRASH_STATE_DIR:-$SCRIPT_DIR/.home-trash-scheduler}"
PID_FILE="$STATE_DIR/runner.pid"
CHILD_PID_FILE="$STATE_DIR/child.pid"
LOG_FILE="$STATE_DIR/runner.log"
INTERVAL_SECONDS="${HOME_TRASH_INTERVAL_SECONDS:-86400}"

ACTIVE_CHILD_PID=""
SLEEP_PID=""

usage() {
  cat <<EOF
Usage: $(basename "$0") <start|status|cancel>

Run ./report_parking.py --preset home-trash immediately, then every 24 hours
until cancelled.

Commands:
  start   Start the scheduler in the background
  status  Show whether the scheduler is running
  cancel  Stop the scheduler and any in-progress report

State and output are stored in:
  $STATE_DIR
EOF
}

log_message() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$*"
}

read_pid() {
  local file="$1" pid=""
  [ -r "$file" ] || return 1
  IFS= read -r pid < "$file" || true
  case "$pid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$pid"
}

is_runner_pid() {
  local pid="${1:-}" command_line=""
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  if command_line="$(ps -p "$pid" -o command= 2>/dev/null)"; then
    case "$command_line" in
      *"$SCRIPT_PATH"*" _run"*) return 0 ;;
      *) return 1 ;;
    esac
  fi
  return 0
}

is_report_pid() {
  local pid="${1:-}" command_line=""
  [ -n "$pid" ] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  if command_line="$(ps -p "$pid" -o command= 2>/dev/null)"; then
    case "$command_line" in
      *"$REPORT_SCRIPT"*) return 0 ;;
      *) return 1 ;;
    esac
  fi
  return 0
}

current_runner_pid() {
  local pid=""
  pid="$(read_pid "$PID_FILE" 2>/dev/null || true)"
  if is_runner_pid "$pid"; then
    printf '%s\n' "$pid"
    return 0
  fi
  return 1
}

stop_process_group() {
  local group_id="${1:-}" signal_name="${2:-TERM}"
  [ -n "$group_id" ] || return 0

  if kill -0 -"$group_id" 2>/dev/null; then
    kill -"$signal_name" -"$group_id" 2>/dev/null || true
  else
    kill -"$signal_name" "$group_id" 2>/dev/null || true
  fi
}

cleanup_runner() {
  trap - EXIT INT TERM

  if [ -n "${SLEEP_PID:-}" ]; then
    kill -TERM "$SLEEP_PID" 2>/dev/null || true
    wait "$SLEEP_PID" 2>/dev/null || true
    SLEEP_PID=""
  fi

  if [ -n "${ACTIVE_CHILD_PID:-}" ]; then
    stop_process_group "$ACTIVE_CHILD_PID" TERM
    wait "$ACTIVE_CHILD_PID" 2>/dev/null || true
    ACTIVE_CHILD_PID=""
  fi

  rm -f "$CHILD_PID_FILE"

  local pid=""
  pid="$(read_pid "$PID_FILE" 2>/dev/null || true)"
  if [ "$pid" = "$$" ]; then
    rm -f "$PID_FILE"
  fi
}

validate_interval() {
  case "$INTERVAL_SECONDS" in
    ''|*[!0-9]*)
      printf 'Invalid interval: %s (expected a positive number of seconds).\n' "$INTERVAL_SECONDS" >&2
      return 2
      ;;
  esac
  if [ "$INTERVAL_SECONDS" -le 0 ]; then
    printf 'Invalid interval: %s (expected a positive number of seconds).\n' "$INTERVAL_SECONDS" >&2
    return 2
  fi
}

run_report_once() {
  local status=0

  if [ ! -x "$REPORT_SCRIPT" ]; then
    log_message "ERROR: $REPORT_SCRIPT is missing or not executable"
    return 1
  fi

  log_message "Starting ./report_parking.py --preset home-trash"
  set -m
  "$REPORT_SCRIPT" --preset home-trash &
  ACTIVE_CHILD_PID=$!
  set +m
  printf '%s\n' "$ACTIVE_CHILD_PID" > "$CHILD_PID_FILE"

  wait "$ACTIVE_CHILD_PID"
  status=$?
  ACTIVE_CHILD_PID=""
  rm -f "$CHILD_PID_FILE"

  if [ "$status" -eq 0 ]; then
    log_message "Report completed successfully"
  else
    log_message "Report exited with status $status; scheduler will keep running"
  fi
  return "$status"
}

run_loop() {
  local sleep_status=0

  validate_interval || return $?
  mkdir -p "$STATE_DIR" || return 1
  cd "$SCRIPT_DIR" || return 1

  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap cleanup_runner EXIT

  printf '%s\n' "$$" > "$PID_FILE"
  log_message "Scheduler started (PID $$); interval ${INTERVAL_SECONDS}s"

  while :; do
    run_report_once || true
    log_message "Next run in ${INTERVAL_SECONDS}s"

    sleep "$INTERVAL_SECONDS" &
    SLEEP_PID=$!
    wait "$SLEEP_PID"
    sleep_status=$?
    SLEEP_PID=""

    if [ "$sleep_status" -ne 0 ]; then
      sleep 1
    fi
  done
}

start_scheduler() {
  local pid=""

  validate_interval || return $?
  mkdir -p "$STATE_DIR" || {
    printf 'Could not create state directory: %s\n' "$STATE_DIR" >&2
    return 1
  }

  if [ ! -x "$REPORT_SCRIPT" ]; then
    printf 'Report script is missing or not executable: %s\n' "$REPORT_SCRIPT" >&2
    return 1
  fi

  pid="$(current_runner_pid 2>/dev/null || true)"
  if [ -n "$pid" ]; then
    printf 'Scheduler is already running (PID %s).\n' "$pid"
    return 0
  fi

  rm -f "$PID_FILE" "$CHILD_PID_FILE"
  : >> "$LOG_FILE"

  set -m
  nohup "$SCRIPT_PATH" _run >>"$LOG_FILE" 2>&1 </dev/null &
  pid=$!
  set +m
  printf '%s\n' "$pid" > "$PID_FILE"

  sleep 0.2
  if ! is_runner_pid "$pid"; then
    rm -f "$PID_FILE" "$CHILD_PID_FILE"
    printf 'Scheduler failed to start. Check %s\n' "$LOG_FILE" >&2
    return 1
  fi

  printf 'Started home-trash scheduler (PID %s).\n' "$pid"
  printf 'It runs now, then every 24 hours.\n'
  printf 'Log: %s\n' "$LOG_FILE"
  printf 'Cancel with: %s cancel\n' "$SCRIPT_PATH"
}

show_status() {
  local pid=""
  pid="$(current_runner_pid 2>/dev/null || true)"

  if [ -n "$pid" ]; then
    printf 'Home-trash scheduler is running (PID %s).\n' "$pid"
    printf 'Log: %s\n' "$LOG_FILE"
    return 0
  fi

  printf 'Home-trash scheduler is not running.\n'
  return 1
}

cancel_scheduler() {
  local pid="" child_pid="" attempt=0

  pid="$(current_runner_pid 2>/dev/null || true)"
  if [ -z "$pid" ]; then
    rm -f "$PID_FILE" "$CHILD_PID_FILE"
    printf 'Home-trash scheduler is not running.\n'
    return 0
  fi

  child_pid="$(read_pid "$CHILD_PID_FILE" 2>/dev/null || true)"
  stop_process_group "$pid" TERM
  if [ -n "$child_pid" ] && is_report_pid "$child_pid"; then
    stop_process_group "$child_pid" TERM
  fi

  while is_runner_pid "$pid" && [ "$attempt" -lt 50 ]; do
    sleep 0.2
    attempt=$((attempt + 1))
  done

  if is_runner_pid "$pid"; then
    stop_process_group "$pid" KILL
  fi
  if [ -n "$child_pid" ] && kill -0 -"$child_pid" 2>/dev/null; then
    stop_process_group "$child_pid" KILL
  fi

  rm -f "$PID_FILE" "$CHILD_PID_FILE"
  printf 'Cancelled home-trash scheduler (PID %s).\n' "$pid"
}

case "${1:-start}" in
  start)
    start_scheduler
    ;;
  status)
    show_status
    ;;
  cancel|stop)
    cancel_scheduler
    ;;
  _run)
    run_loop
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    usage >&2
    exit 2
    ;;
esac
