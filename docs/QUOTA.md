# Quota guide

For internet plans that give you a fixed amount of data, that you renew yourself,
and that may be shared with phones, TVs and other people.

WiFi Tracker only sees the computer it runs on. It learns about everything else
from the remaining amount your provider shows, which you enter now and then.

## Set it up

The daemon must be running (`wifi-tracker daemon` or `install-service`).

```bash
# You just renewed
wifi-tracker renew HomeWiFi 140GB

# You renewed a few days ago
wifi-tracker renew HomeWiFi 140GB --date 2026-12-20
wifi-tracker renew HomeWiFi 140GB --date '2026-12-20 18:30'

# Your plan is not 30 days long
wifi-tracker renew HomeWiFi 140GB --days 28

# Then enter what your provider shows right now
wifi-tracker remaining HomeWiFi 85GB
```

`wifi-tracker networks` lists the network names it knows.

## Everyday use

| When | Run |
|------|-----|
| You renew your plan | `wifi-tracker renew HomeWiFi` (same size and length as last time) |
| Once or twice a week | `wifi-tracker remaining HomeWiFi 60GB` |
| You want to know where you stand | `wifi-tracker quota` |
| You want to compare past plans | `wifi-tracker quota --history` |

`wifi-tracker today` also shows what is left.

## Reading the output

```
HomeWiFi: about 85.0 GB of 140.0 GB left
  This laptop    6.3 GB/day
  Other devices  ~3.1 GB/day
  Runs out       Jan 02 – Jan 06
  Plan ends      Jan 19
  To last        3.5 GB/day for everyone
```

- **left**: your last reading, minus this computer's traffic since, minus the
  estimate for other devices. "about" means it includes that estimate.
- **This laptop**: the forecast for the coming week, not today's usage.
- **Other devices**: learned from your readings. "not known yet" until there is
  enough to go on; until then only this computer is counted.
- **Runs out**: a range, because usage varies. It narrows with more readings.
- **To last**: what is left divided by the days until the plan ends.

## Fixing a mistake

- **Wrong size, date or length:** run `renew` again within an hour. It corrects
  the cycle and keeps any readings you entered that still fit.
- **Wrong remaining amount:** enter the right one. The newest reading always wins,
  though a wrong one that was at least 6 hours after the previous reading still
  influences the learned rate, fading over a few weeks.

## Alerts

The daemon sends each of these once per cycle:

- **80% used** and **100% used**, based on the whole home's estimated usage.
- **May run out early**, from one day into the cycle, if the quota is expected to
  end more than a day before the plan does.

If a new reading shows a threshold was not really reached, that alert can fire
again. No alerts are sent after the plan's end date, since you have probably
renewed; run `renew` to start the next cycle.

### Auto-kill

When the quota is used up, the daemon also stops apps you listed with
`kill-app SSID APP --always`. This only trusts measurements: your last reading and
this computer's own traffic. The estimate for other devices never triggers it.
It is a force-kill, so unsaved work in that app is lost.

## How the forecast works

**This computer.** Three small models compete: an average weighted towards recent
days, a plain four-week average, and one that also knows weekday habits. Once a
week each is replayed against up to 180 days of your history. The current model is
replaced only if another's error is at least 10% lower. That needs about 8 weeks
of history; before then the weighted average is used.

**Other devices.** Between two readings, the whole home's use is the drop in the
remaining amount. Subtracting this computer's traffic leaves everyone else. Recent
readings count more (half as much every 14 days), and what was learned carries
over to the next cycle.

**What is ignored,** because it would mislead the forecast:

- Readings less than 6 hours after the previous one. They still update what is left.
- A reading entered right after a renewal. It is treated as the starting point.
- An increase in the remaining amount, such as a bonus from your provider.
- Days after you enter `remaining SSID 0`, until you renew.

## Limits to know about

- Traffic is missed while the daemon is stopped, while the computer sleeps, or if
  monitoring stalls for more than 5 seconds. A reading corrects the total, but the
  missed traffic is counted as other devices'.
- Sizes use 1 GB = 1024 MB. If your provider uses 1000, the small difference also
  ends up under other devices.
- One quota belongs to one network name. If your router has separate 2.4 GHz and
  5 GHz names, use the one this computer connects to.
- A reading cannot be larger than the quota. If data rolled over, renew with the
  full amount you have.

## Exporting

```bash
wifi-tracker export monthly                     # print as CSV
wifi-tracker export daily HomeWiFi -o daily.csv
wifi-tracker export cycles -o cycles.csv
```

An existing file is never overwritten. Columns are in bytes.
In `cycles`, `home_bytes` is empty when other devices' use was never learned, and
both usage columns are empty for the current cycle.
