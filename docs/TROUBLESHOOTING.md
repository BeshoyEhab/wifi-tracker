# Troubleshooting and maintenance

## Check that it is running

```bash
systemctl --user status wifi-tracker     # if installed with install-service
wifi-tracker status                      # shows whether the daemon is running
wifi-tracker perapp status               # per-app collector
tail ~/.cache/wifi-tracker/error.log     # no such file means no errors yet
```

## Upgrading

```bash
wifi-tracker backup
uv tool upgrade wifi-usage-tracker   # or: pipx upgrade wifi-usage-tracker
systemctl --user restart wifi-tracker
```

From a git checkout, use `git pull && ./install.sh` instead of the upgrade line.

**From 0.3.0 or older,** the package was called `wifi-tracker`. `install.sh` replaces
it for you; otherwise uninstall `wifi-tracker` and install `wifi-usage-tracker`. If
the service then fails to start, run `wifi-tracker install-service` again.

The daemon keeps running the old version until it restarts. Without the systemd
service, `wifi-tracker daemon` replaces the running one.

The per-app collector is a separate system copy. Update it when the changelog says
so:

```bash
wifi-tracker perapp install
sudo systemctl restart wifi-tracker-perapp
```

## Restoring a backup

`wifi-tracker backup` writes `wifi_usage-<timestamp>.bak` next to the database.

```bash
systemctl --user stop wifi-tracker       # or: wifi-tracker stop
cd ~/.local/share/wifi-tracker
mkdir before-restore && mv wifi_usage.db* before-restore/
cp wifi_usage-<timestamp>.bak wifi_usage.db
systemctl --user start wifi-tracker      # or: wifi-tracker daemon
```

Move the `-wal` and `-shm` files along with the database, as above: left behind,
they belong to the old one. Delete `before-restore` once you are happy.

## Common questions

**The numbers are lower than my provider's.** The tracker only counts this
computer, and only while the daemon runs. See the [quota guide](QUOTA.md) for
shared connections.

**`top-apps` is low or nearly empty.** Its totals start when the collector starts.
Use `top-apps --days 7` for history. Connections that open and close between two
10-second samples can be missed.

**`top-apps` says the numbers are estimates.** The collector isn't running. Install
it with `wifi-tracker perapp install`.

**A long graph is mostly empty.** Daily totals are kept permanently from v0.3.0.
Older versions deleted them after 90 days, and those cannot be recovered. Hourly
and per-minute detail and per-app records still expire after 90 days.

**No notifications.** Install `notify-send` (package `libnotify` or
`libnotify-bin`) and check that the daemon was not started with `--quiet`.

**The wrong interface is monitored.** Pass it explicitly:
`wifi-tracker --interface wlan0 daemon`.

**The gateway prompt never appears again.** It is shown once per gateway for each
daemon run. Decide later with `trust-gateway` or `block-gateway`.

**`uv tool install` fails with permission errors.** Root-owned files may be left in
the tool's folder from running it under `sudo`. Run `wifi-tracker perapp install`
as your normal user; it asks for the password itself.

## Uninstalling

```bash
wifi-tracker perapp remove       # deletes the collector and its history
wifi-tracker remove-service
uv tool uninstall wifi-usage-tracker   # or: pipx uninstall wifi-usage-tracker
```

Your data stays in `~/.local/share/wifi-tracker/` until you delete it.
