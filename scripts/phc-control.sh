#!/bin/bash
# Control a PHC installation that runs as a systemd service.
#
# Defaults follow docs/raspberry-pi-install.md. Override any of them with
# environment variables, e.g.:
#   sudo PHC_CONFIG=/opt/phc/house/house_system.yaml phc-control.sh restart

PHC_ROOT="${PHC_ROOT:-/opt/phc}"
PHC_USER="${PHC_USER:-phc}"
PHC_SERVICE="${PHC_SERVICE:-phc.service}"
PHC_CONFIG="${PHC_CONFIG:-$PHC_ROOT/system.yaml}"
PHC_LOG="${PHC_LOG:-}"

PHC_BIN="$PHC_ROOT/.venv/bin/phc"

as_phc() {
    # Run a command as the PHC user from the installation directory. Only
    # from root: a caller's own sudo rights must not be used silently.
    [[ $EUID -eq 0 ]] || { echo "as_phc: must run as root" >&2; exit 1; }
    (cd "$PHC_ROOT" && sudo -u "$PHC_USER" "$@")
}

follow_journal() {
    # Needs root or membership in the adm or systemd-journal group.
    echo "----- Following the journal of $PHC_SERVICE (Ctrl+C to stop) -----"
    journalctl -u "$PHC_SERVICE" -f
}

# Commands that change the system must be started with sudo, explicitly.
case "$1" in
  start|stop|restart|check|run|pull|pip|update)
    if [[ $EUID -ne 0 ]]; then
        echo "'$1' needs root: sudo $(basename "$0") $1"
        exit 1
    fi
    ;;
esac

usage() {
    cat <<EOF
Usage: $(basename "$0") COMMAND
       sudo $(basename "$0") COMMAND   for commands marked *

Service:
* start      start the service and follow its journal
* stop       stop the service
* restart    restart the service and follow its journal
  status     show the service status
  journal    follow the service journal
  log        follow the log file set in PHC_LOG

Configuration:
* check      validate the configuration without starting PHC
* run        run PHC in the foreground (the service must be stopped)

Installation:
* pull       fetch and pull the latest code
* pip        reinstall PHC into its virtual environment
* update     pull, pip, validate the configuration, then restart

Settings (environment variables, e.g. sudo PHC_CONFIG=... $(basename "$0") check):
  PHC_ROOT=$PHC_ROOT
  PHC_USER=$PHC_USER
  PHC_SERVICE=$PHC_SERVICE
  PHC_CONFIG=$PHC_CONFIG
  PHC_LOG=${PHC_LOG:-<not set>}
EOF
}

case "$1" in
  start)
    systemctl start "$PHC_SERVICE" && follow_journal
    ;;

  stop)
    systemctl stop "$PHC_SERVICE" && echo "$PHC_SERVICE stopped"
    ;;

  restart)
    systemctl restart "$PHC_SERVICE" && follow_journal
    ;;

  status)
    systemctl status "$PHC_SERVICE" --no-pager
    ;;

  journal)
    follow_journal
    ;;

  log)
    if [[ -z "$PHC_LOG" ]]; then
        echo "PHC_LOG is not set. PHC logs to the journal by default:"
        echo "use '$(basename "$0") journal', or set PHC_LOG to the file"
        echo "declared in your config's log: section."
        exit 1
    fi
    tail -f "$PHC_LOG"
    ;;

  check)
    as_phc "$PHC_BIN" validate --config "$PHC_CONFIG"
    ;;

  run)
    if systemctl is-active --quiet "$PHC_SERVICE"; then
        echo "$PHC_SERVICE is running; stop it first: $(basename "$0") stop"
        exit 1
    fi
    as_phc "$PHC_BIN" --config "$PHC_CONFIG"
    ;;

  pull)
    as_phc git fetch && as_phc git pull
    ;;

  pip)
    as_phc "$PHC_ROOT/.venv/bin/pip" install -e "$PHC_ROOT"
    ;;

  update)
    as_phc git pull \
      && as_phc "$PHC_ROOT/.venv/bin/pip" install -e "$PHC_ROOT" \
      && as_phc "$PHC_BIN" validate --config "$PHC_CONFIG" \
      || { echo "Update stopped; $PHC_SERVICE was not restarted."; exit 1; }
    systemctl restart "$PHC_SERVICE" && follow_journal
    ;;

  *)
    usage
    [[ -z "$1" || "$1" == "help" || "$1" == "-h" || "$1" == "--help" ]] || exit 1
    ;;
esac
