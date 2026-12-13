# Automation

Run Music Genre Updater automatically using macOS LaunchAgents.

## Overview

The recommended approach is a **daemon** that monitors your Music library and applies updates incrementally as tracks are added or modified.

## LaunchAgent Setup

!!! tip "Recommended: use the installer"
    From a clone of the repository, run `./launchctl/bin/install.sh`. It deploys the daemon to
    `~/.local/share/genreupdater/app` pinned to the latest release tag, keeps your config and
    secrets in `~/.config/genreupdater/`, and installs the LaunchAgent. Re-running it is safe
    and repairs paths in an existing config. See
    `launchctl/SERVICE_README.md` for details. The manual steps below are for custom setups.

### 1. Create the Daemon App

Copy the project to a stable location:

```bash {test="skip"}
cp -r /path/to/project ~/.local/share/genreupdater/app
```

Configuration files are accepted only from the working directory or from `~/.config/`. If you
keep your config outside the project, put it under `~/.config/` as a regular file (not a symlink)
and pass it with `--config`.

### 2. Create LaunchAgent Plist

Create `~/Library/LaunchAgents/com.music.genreautoupdater.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.music.genreautoupdater</string>

    <key>ProgramArguments</key>
    <array>
        <string>/usr/local/bin/uv</string>
        <string>run</string>
        <string>python</string>
        <string>main.py</string>
    </array>

    <key>WorkingDirectory</key>
    <string>/Users/YOUR_USERNAME/.local/share/genreupdater/app</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin</string>
    </dict>

    <key>StartInterval</key>
    <integer>900</integer>

    <key>RunAtLoad</key>
    <true/>

    <key>StandardOutPath</key>
    <string>/tmp/genreupdater.log</string>

    <key>StandardErrorPath</key>
    <string>/tmp/genreupdater.err</string>
</dict>
</plist>
```

### 3. Load the Agent

```bash
launchctl load ~/Library/LaunchAgents/com.music.genreautoupdater.plist
```

### 4. Verify It's Running

```bash
launchctl list | grep genreautoupdater
```

## Configuration for Automation

Optimize `my-config.yaml` for background operation:

```yaml
# Enable incremental updates (only process recent changes)
incremental_interval_minutes: 15

# Enable snapshot caching for fast startup
caching:
  library_snapshot:
    enabled: true
    delta_enabled: true
    max_age_hours: 24

# Reduce logging verbosity
logging:
  levels:
    console: WARNING
    main_file: INFO

# Disable analytics for daemon runs
analytics:
  enabled: false
```

### Years changed outside the tool

When a year changed in Music.app since the last run and the providers disagree with it, the daemon shows a dialog only when someone is at the Mac (the console is yours and the keyboard or mouse was used within `presence_idle_seconds`); otherwise, or after `drift_dialog_max_per_run` dialogs, it writes the providers' year and ends the run with a notification. See [Years](years.md#years-changed-outside-the-tool).

## Scheduling Options

### Fixed Interval

Run every N seconds:

```xml
<key>StartInterval</key>
<integer>900</integer>  <!-- 15 minutes -->
```

### Calendar-Based

Run at specific times:

```xml
<key>StartCalendarInterval</key>
<dict>
    <key>Hour</key>
    <integer>3</integer>
    <key>Minute</key>
    <integer>0</integer>
</dict>
```

### On File Change (Advanced)

Watch for Music library changes:

```xml
<key>WatchPaths</key>
<array>
    <string>/Users/YOUR_USERNAME/Music/Music/Music Library.musiclibrary</string>
</array>
```

## Managing the Daemon

### Stop

```bash
launchctl unload ~/Library/LaunchAgents/com.music.genreautoupdater.plist
```

### Restart

```bash
launchctl unload ~/Library/LaunchAgents/com.music.genreautoupdater.plist
launchctl load ~/Library/LaunchAgents/com.music.genreautoupdater.plist
```

### Check Logs

```bash
tail -f /tmp/genreupdater.log
tail -f /tmp/genreupdater.err
```

### Force Run Now

```bash
launchctl start com.music.genreautoupdater
```

## Troubleshooting

### Agent Not Starting

1. Check plist syntax:
   ```bash
   plutil -lint ~/Library/LaunchAgents/com.music.genreautoupdater.plist
   ```

2. Check permissions:
   ```bash
   ls -la ~/Library/LaunchAgents/com.music.genreautoupdater.plist
   ```

3. View system logs:
   ```bash
   log show --predicate 'subsystem == "com.apple.xpc.launchd"' --last 5m
   ```

### Music.app Not Running

The daemon requires Music.app to be running. Add a check script:

```bash
#!/bin/bash
if pgrep -x "Music" > /dev/null; then
    cd ~/.local/share/genreupdater/app || exit 1
    uv run --frozen --no-dev python main.py
fi
```

### Memory Usage

For large libraries, enable garbage collection tuning:

```yaml
caching:
  cleanup_interval_seconds: 300
```

## Alternative: Cron

For simpler scheduling, use cron instead:

```bash {test="skip"}
crontab -e
```

Add:
```
0 * * * * cd ~/.local/share/genreupdater/app && /usr/local/bin/uv run --frozen --no-dev python main.py >> /tmp/genreupdater.log 2>&1
```

This runs hourly.
