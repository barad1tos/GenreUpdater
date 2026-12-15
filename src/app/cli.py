"""Command-line interface for Music Genre Updater."""

from __future__ import annotations

import argparse

from core.models.cache_types import is_lock_year


def _add_clean_artist_args(parser: argparse.ArgumentParser) -> None:
    """Add arguments for the clean_artist command."""
    parser.add_argument(
        "--artist",
        required=True,
        help="Artist name to process",
    )


def _add_update_years_args(parser: argparse.ArgumentParser) -> None:
    """Add update years arguments."""
    parser.add_argument(
        "--artist",
        help="Artist name (optional, processes all if not specified)",
    )


def _add_update_genres_args(parser: argparse.ArgumentParser) -> None:
    """Add update genres arguments."""
    parser.add_argument(
        "--artist",
        help="Update only specific artist's genres (optional, processes all if not specified)",
    )


def _add_revert_years_args(parser: argparse.ArgumentParser) -> None:
    """Add revert years arguments."""
    parser.add_argument(
        "--artist",
        required=True,
        help="Artist name to revert",
    )
    parser.add_argument(
        "--album",
        required=False,
        help="Album name to revert (if omitted, reverts all albums for the artist)",
    )
    parser.add_argument(
        "--backup-csv",
        required=False,
        help="Path to backup track_list.csv to use as the source of truth for years",
    )


def _parse_lock_year(value: str) -> str:
    """Return a validated four-digit year from the command line."""
    year = value.strip()
    if not is_lock_year(year):
        message = "expected a four-digit year"
        raise argparse.ArgumentTypeError(message)
    return year


def _add_lock_year_args(parser: argparse.ArgumentParser) -> None:
    """Add lock year arguments."""
    parser.add_argument("--artist", required=True, help="Album artist")
    parser.add_argument("--album", required=True, help="Album name")
    parser.add_argument("--year", required=True, type=_parse_lock_year, help="Year to write and keep (four digits)")


def _add_unlock_year_args(parser: argparse.ArgumentParser) -> None:
    """Add unlock year arguments."""
    parser.add_argument("--artist", required=True, help="Album artist")
    parser.add_argument("--album", required=True, help="Album name")


def _add_restore_release_years_args(parser: argparse.ArgumentParser) -> None:
    """Add restore release years arguments."""
    parser.add_argument(
        "--artist",
        required=False,
        help="Artist name to restore (if omitted, scans all artists)",
    )
    parser.add_argument(
        "--album",
        required=False,
        help="Album name to restore (requires --artist)",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=5,
        help="Year difference threshold to consider as 'wrong' (default: 5 years)",
    )


class CLI:
    """Command-line interface handler."""

    def __init__(self) -> None:
        self.parser = self._create_parser()

    @staticmethod
    def _create_parser() -> argparse.ArgumentParser:
        """Create the argument parser.

        Returns:
            Configured ArgumentParser

        """
        parser = argparse.ArgumentParser(
            prog="python main.py",
            description="Music Genre Updater - Automatically update genres and metadata in Music.app",
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="""
Examples:
    # Run the default update process
    %(prog)s

    # Clean metadata for a specific artist
    %(prog)s clean_artist --artist "Pink Floyd"

    # Update years for all albums
    %(prog)s update_years --force

    # Run in test mode
    %(prog)s --test-mode --dry-run

    # Verify the track database
    %(prog)s verify_database
            """,
        )

        # Global options
        parser.add_argument(
            "--fresh",
            action="store_true",
            help="Clear caches and fetch fresh data from Music.app. With --dry-run, use in-memory caches and write only the preview report.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Force run, bypassing incremental checks and cache",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Simulate changes without applying them",
        )
        parser.add_argument(
            "--test-mode",
            action="store_true",
            help="Run only on artists defined in development.test_artists",
        )
        parser.add_argument(
            "--verbose",
            "-v",
            action="store_true",
            help="Enable verbose logging",
        )
        parser.add_argument(
            "--quiet",
            "-q",
            action="store_true",
            help="Suppress non-critical output",
        )
        parser.add_argument(
            "--config",
            type=str,
            help="Path to configuration file. If not specified, tries 'my-config.yaml' first, then 'config.yaml' as fallback.",
        )

        # Subcommands
        subparsers = parser.add_subparsers(
            dest="command", title="Commands", description="Available commands", help="Use '%(prog)s COMMAND --help' for command-specific help"
        )

        # Clean artist command
        command_parser = subparsers.add_parser(
            "clean_artist",
            aliases=["clean"],
            help="Clean track and album names for a specific artist",
            description="Remove promotional text and clean metadata for all tracks by an artist",
        )
        _add_clean_artist_args(command_parser)

        # Update years command
        command_parser = subparsers.add_parser(
            "update_years",
            aliases=["years"],
            help="Update album years from external APIs",
            description="Fetch missing album years from MusicBrainz and Discogs",
        )
        _add_update_years_args(command_parser)

        # Update genres command
        command_parser = subparsers.add_parser(
            "update_genres",
            aliases=["genres"],
            help="Update genres for tracks",
            description="Fetch and update genres from external APIs",
        )
        _add_update_genres_args(command_parser)

        # Revert years command
        command_parser = subparsers.add_parser(
            "revert_years",
            aliases=["revert"],
            help="Revert year changes for an artist (optionally per album)",
            description=(
                "Revert previously applied year updates. By default uses the latest changes_report.csv; you can also provide a backup CSV path."
            ),
        )
        _add_revert_years_args(command_parser)

        # Restore release years command
        command_parser = subparsers.add_parser(
            "restore_release_years",
            aliases=["restore"],
            help="Restore year from Apple Music's release_year field",
            description=(
                "Find albums where 'year' differs dramatically from 'release_year' (Apple Music's read-only field) "
                "and restore year to match release_year. Useful for fixing albums that received wrong reissue years."
            ),
        )
        _add_restore_release_years_args(command_parser)

        # Year locks
        command_parser = subparsers.add_parser(
            "lock_year",
            help="Write a year to an album and keep it: the year step never changes it again",
            description=(
                "Writes the year to every track of the album in Music.app and records the lock in csv/year_locks.csv. "
                "Album artist or track artist; the lock is recorded under the album artist. unlock_year removes the lock."
            ),
        )
        _add_lock_year_args(command_parser)
        command_parser = subparsers.add_parser(
            "unlock_year",
            help="Remove an album's year lock; the year step may change its year again",
            description="Removes the album's row from csv/year_locks.csv. Music.app is not touched.",
        )
        _add_unlock_year_args(command_parser)

        # Verify database command
        subparsers.add_parser(
            "verify_database",
            aliases=["verify-db"],
            help="Verify track database against Music.app",
            description="Check that all tracks in the database still exist in Music.app",
        )

        # Verify pending command
        subparsers.add_parser(
            "verify_pending",
            aliases=["pending"],
            help="Re-verify albums pending year verification",
            description="Retry fetching years for albums that previously failed",
        )

        # Batch commands
        command_parser = subparsers.add_parser(
            "batch",
            help="Process multiple artists from a file",
            description="Read artist names from a file and process them",
        )
        CLI._add_batch_args(command_parser)

        # Rotate encryption keys command
        command_parser = subparsers.add_parser(
            "rotate_keys",
            aliases=["rotate-keys"],
            help="Rotate encryption keys and re-encrypt all tokens",
            description="Rotate the encryption key used for API tokens and re-encrypt all stored tokens",
        )
        CLI._add_rotate_keys_args(command_parser)

        return parser

    @staticmethod
    def _add_batch_args(parser: argparse.ArgumentParser) -> None:
        """Add batch processing arguments."""
        parser.add_argument(
            "--file",
            required=True,
            help="Path to file containing artist names (one per line)",
        )
        parser.add_argument(
            "--operation",
            choices=["clean", "years", "full"],
            default="full",
            help="Operation to perform on each artist",
        )

    @staticmethod
    def _add_rotate_keys_args(parser: argparse.ArgumentParser) -> None:
        """Add rotate encryption keys arguments."""
        parser.add_argument(
            "--new-password",
            help="New password for key derivation (optional, will generate if not provided)",
        )
        parser.add_argument(
            "--no-backup",
            action="store_true",
            help="Skip creating backup of old encryption key",
        )

    def parse_args(self, args: list[str] | None = None) -> argparse.Namespace:
        """Parse command-line arguments.

        Args:
            args: List of arguments (use sys.argv if None)

        Returns:
            Parsed arguments namespace

        """
        return self.parser.parse_args(args)

    def print_help(self) -> None:
        """Display CLI usage information."""
        self.parser.print_help()
