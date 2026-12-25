#!/usr/bin/env bash
# Record the README demo with made-up data. Your real usage is never read.
#
# Usage: ./demo/record.sh [OUTPUT.gif]     (default: demo.gif)
# Needs: asciinema 3+, agg, and wifi-tracker installed

set -euo pipefail

if [[ "${1:-}" == "--session" ]]; then
    run() {
        printf '\e[1;32m❯\e[0m '
        local i
        for ((i = 0; i < ${#1}; i++)); do
            printf '%s' "${1:i:1}"
            sleep 0.04
        done
        sleep 0.4
        printf '\n'
        eval "${3:-$1}" || true
        sleep "$2"
    }
    clear
    # Don't show which app is really running on this computer.
    run "wifi-tracker today" 2.5 \
        "FORCE_COLOR=1 COLUMNS=110 wifi-tracker today | sed 's/Top: .*/Top: firefox/'"
    run "wifi-tracker quota" 5
    clear
    run "wifi-tracker graph --range 14d" 4
    clear
    # --quiet: no real desktop notifications while recording
    run "wifi-tracker watch" 1 "timeout -s INT 7 wifi-tracker --quiet watch"
    exit 0
fi

for tool in asciinema agg wifi-tracker; do
    command -v "$tool" >/dev/null || { echo "Missing: $tool" >&2; exit 1; }
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
output="$(realpath -m "${1:-$here/../demo.gif}")"
work="$(mktemp -d)"
daemon_pid=""
cleanup() {
    [[ -n "$daemon_pid" ]] && kill "$daemon_pid" 2>/dev/null
    rm -rf "$work"
}
trap cleanup EXIT

export XDG_DATA_HOME="$work/data" XDG_CACHE_HOME="$work/cache"
export XDG_CONFIG_HOME="$work/config" XDG_RUNTIME_DIR="$work/run"
export WIFI_TRACKER_PERAPP_FILE="$work/none" WIFI_TRACKER_PERAPP_HISTORY="$work/none"
mkdir -p "$work/bin" "$XDG_RUNTIME_DIR/wifi-tracker"

# Report a made-up network name instead of the real one.
printf '#!/bin/sh\necho HomeWiFi\n' >"$work/bin/iwgetid"
chmod +x "$work/bin/iwgetid"
export PATH="$work/bin:$PATH"

# Stand-in process so the demo doesn't warn that no daemon is running.
bash -c 'exec -a wifi-tracker-demo sleep 300' &
daemon_pid=$!
echo "$daemon_pid" >"$XDG_RUNTIME_DIR/wifi-tracker/daemon.pid"

# Use the Python that wifi-tracker itself is installed with.
python="$(head -1 "$(command -v wifi-tracker)" | sed 's/^#!//')"
"$python" - <<'PY'
import random
from datetime import datetime, timedelta

from wifi_tracker_modules.data_manager import DataManager

random.seed(7)
dm, now = DataManager(), datetime.now()
dm.update_usage("HomeWiFi", 0, 0, now)
home = dm.usage_data["HomeWiFi"]
for back in range(75):
    day = (now - timedelta(days=back)).strftime("%Y-%m-%d")
    rx, tx = (int(random.uniform(*r) * 1024**3) for r in ((2, 6), (0.3, 1)))
    home["daily"].setdefault(day, {"date": day}).update(rx=rx, tx=tx)
    home["total_rx"] += rx
    home["total_tx"] += tx
    dm._dirty_days.add(("HomeWiFi", day))
dm.save_data()
PY
wifi-tracker renew HomeWiFi 140GB --date "$(date -d '8 days ago' +%F)" >/dev/null
wifi-tracker remaining HomeWiFi 76GB >/dev/null

echo "Recording (about 30 seconds)..."
asciinema rec --quiet --headless --overwrite --window-size 110x30 \
    --command "bash '$here/record.sh' --session" "$work/demo.cast"
agg --quiet --theme monokai --font-size 18 --idle-time-limit 5 "$work/demo.cast" "$output"
echo "Saved: $output"
