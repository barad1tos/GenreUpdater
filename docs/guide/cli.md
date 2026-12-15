# CLI Commands

Complete reference for all available command-line options.

## Global Options

These options work with any command:

| Option            | Description                                         |
|-------------------|-----------------------------------------------------|
| `--fresh`         | Clear all caches and snapshots before running       |
| `--force`         | Bypass incremental checks and cache                 |
| `--dry-run`       | Simulate changes and write only the preview report |
| `--test-mode`     | Run only on artists from `development.test_artists` |
| `--verbose`, `-v` | Enable verbose logging                              |
| `--quiet`, `-q`   | Suppress non-critical output                        |
| `--config PATH`   | Path to configuration file                          |

## Commands

### Default (no command)

Run the full library update process:

```bash {test="skip"}
uv run python main.py [options]
```

Examples:
```bash
# Standard run
uv run python main.py

# Preview changes without applying
uv run python main.py --dry-run

# Preview changes using fresh reads
uv run python main.py --dry-run --fresh

# Force full refresh
uv run python main.py --force --fresh
```

Dry runs send messages to the console and write only the configured preview report. They can read the working caches and snapshot. Add `--fresh` to bypass them and read Music.app directly. Key rotation requires a live run.

### update_years

Update album release years from external APIs (MusicBrainz, Discogs, iTunes).

```bash {test="skip"}
uv run python main.py update_years [--artist NAME] [--force]
```

| Option     | Description                         |
|------------|-------------------------------------|
| `--artist` | Process specific artist only        |
| `--force`  | Bypass cache and re-fetch all years |

Aliases: `years`

### update_genres

Update track genres from the dominant genre database.

```bash {test="skip"}
uv run python main.py update_genres [--artist NAME]
```

| Option     | Description                  |
|------------|------------------------------|
| `--artist` | Process specific artist only |

Aliases: `genres`

### clean_artist

Remove promotional text from track and album names.

```bash
uv run python main.py clean_artist --artist "Artist Name"
```

| Option     | Required | Description            |
|------------|----------|------------------------|
| `--artist` | Yes      | Artist name to process |

Aliases: `clean`

### revert_years

Revert previously applied year changes.

```bash {test="skip"}
uv run python main.py revert_years --artist "Artist Name" [--album "Album"] [--backup-csv PATH]
```

| Option         | Required | Description                            |
|----------------|----------|----------------------------------------|
| `--artist`     | Yes      | Artist name to revert                  |
| `--album`      | No       | Specific album (default: all albums)   |
| `--backup-csv` | No       | Path to backup CSV with original years |

Aliases: `revert`

### restore_release_years

Restore years from Apple Music's read-only `release_year` field.

```bash {test="skip"}
uv run python main.py restore_release_years [--artist NAME] [--album NAME] [--threshold N]
```

| Option        | Description                                  |
|---------------|----------------------------------------------|
| `--artist`    | Process specific artist only                 |
| `--album`     | Process specific album (requires `--artist`) |
| `--threshold` | Year difference threshold (default: 5)       |

Aliases: `restore`

!!! tip "When to use"
    Use this command when albums received incorrect reissue years from APIs.
    It compares the writable `year` field with Apple's immutable `release_year`.

### lock_year

Write a year to an album and keep it: the year step never changes it again.

```bash {test="skip"}
uv run python main.py lock_year --artist "Artist Name" --album "Album" --year 2019
```

| Option     | Required | Description                                                               |
|------------|----------|---------------------------------------------------------------------------|
| `--artist` | Yes      | Album artist or track artist; the lock is recorded under the album artist |
| `--album`  | Yes      | Album name (its cleaned name matches too)                                 |
| `--year`   | Yes      | Four-digit year to write and keep                                         |

The lock is a row in `csv/year_locks.csv`; the write is reported in `csv/changes_lock.csv`.

### unlock_year

Remove an album's year lock. Music.app is not touched.

```bash {test="skip"}
uv run python main.py unlock_year --artist "Artist Name" --album "Album"
```

The album name is tried as typed and cleaned. Locks are keyed by the album artist: when you type a track artist (for a collaboration album, say) and the lock sits under the album artist, the command names the locked key so you can retry with it.

### verify_database

Verify track database integrity against Music.app.

```bash
uv run python main.py verify_database
```

Aliases: `verify-db`

### verify_pending

Recheck pending albums whose scheduled recheck date has arrived. Use `--force` to recheck pending albums immediately. A completed recheck counts as an attempt if the album stays pending. Use `--dry-run` to preview the run without changing the pending queue.

```bash
uv run python main.py verify_pending
uv run python main.py --force verify_pending
```

Aliases: `pending`

### batch

Process multiple artists from a file.

```bash
uv run python main.py batch --file artists.txt
```

| Option   | Required | Description                                   |
|----------|----------|-----------------------------------------------|
| `--file` | Yes      | Path to file with artist names (one per line) |

### rotate_keys

Rotate encryption keys for API credentials.

```bash
uv run python main.py rotate_keys
```

!!! warning "Important"
    This command doesn't require Music.app to be running, unlike other commands.

## Exit Codes

| Code | Meaning           |
|------|-------------------|
| 0    | Success           |
| 1    | Error occurred    |
| 2    | Invalid arguments |

## Environment Variables

The application uses these environment variables:

| Variable        | Description                      |
|-----------------|----------------------------------|
| `DISCOGS_TOKEN` | Discogs API authentication token |
| `CONTACT_EMAIL` | Email for API user-agent headers |

Set them in a `.env` file or export directly:

```bash {test="skip"}
export DISCOGS_TOKEN="your_token_here"
export CONTACT_EMAIL="your@email.com"
```
