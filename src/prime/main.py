"""Provide the Prime command-line interface for mining Git repositories.

Use :py:func:`~prime.main.cli` to parse command-line arguments without
running a command, or :py:func:`~prime.main.main` to parse and dispatch them.
"""

import sys
from argparse import ArgumentParser, Namespace
from pathlib import Path

from loguru import logger

from prime import get_version
from prime.commits import commits
from prime.diffs import diffs
from prime.init import init
from prime.mailmap import mailmap
from prime.notes import notes
from prime.reflogs import reflogs
from prime.refs import refs
from prime.trailers import trailers


def cli() -> Namespace:
    """Parse Prime's command-line arguments from ``sys.argv``.

    The ``init`` command takes a repository input path and a database output
    path. Its ``enable_optimizations`` flag defaults to ``False``. The
    ``commit`` command takes a Prime database input path. Paths are converted
    to :py:class:`pathlib.Path` objects but are not checked for existence here.
    The top-level ``--log-level`` option defaults to ``INFO``. When supplied,
    it must appear before the subcommand. This function parses the option
    but does not configure logging.

    :returns: The selected command, its arguments, and the requested log level.
    :raises SystemExit: If help or version information is requested, or if
        the command-line arguments are invalid.
    :raises importlib.metadata.PackageNotFoundError: If Prime's distribution
        metadata cannot be found while configuring the version option.

    >>> import sys
    >>> from pathlib import Path
    >>> from unittest.mock import patch
    >>> from prime.main import cli
    >>> with patch.object(sys, "argv", ["prime", "commits", "-i", "prime.db"]):
    ...     args = cli()
    >>> args.command, args.input == Path("prime.db")
    ('commits', True)
    >>> args.log_level
    'INFO'
    """
    # Top level parser
    parser: ArgumentParser = ArgumentParser(
        prog="prime",
        description="Process Internal MEtrics of git repositories",
        epilog="Created by Nicholas M. Synovic",
    )

    parser.add_argument(
        "--log-level",
        choices=("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"),
        default="INFO",
        help="Minimum level for messages logged to stderr (default: INFO)",
    )

    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=get_version(),
    )

    commands = parser.add_subparsers(
        dest="command",
        required=True,
    )

    # init subcommand
    init: ArgumentParser = commands.add_parser(
        name="init",
        help="Initialize prime for a git repo",
    )
    init.add_argument(
        "-i",
        "--input",
        type=Path,
        required=True,
        help="Path to a git repository",
    )
    init.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="Path to write prime output database",
    )
    init.add_argument(
        "--enable-optimizations",
        action="store_true",
        default=False,
        required=False,
        help="Enable git optimizations for the repository",
    )

    # commits subcommand
    commits: ArgumentParser = commands.add_parser(
        name="commits",
        help="Extract commit information from a repository",
    )
    commits.add_argument(
        "-i",
        "--input",
        type=Path,
        required=True,
        help="Path to prime database",
    )

    # trailers subcommand
    trailers: ArgumentParser = commands.add_parser(
        name="trailers",
        help="Backfill commit trailers from the database",
    )
    trailers.add_argument(
        "-i",
        "--input",
        type=Path,
        required=True,
        help="Path to prime database",
    )
    trailers.add_argument(
        "-b",
        "--batch-size",
        type=int,
        required=False,
        default=5000,
        help="Number of rows to read from the database at once",
    )

    # refs subcommand
    refs: ArgumentParser = commands.add_parser(
        name="refs",
        help="Import git refs into the database",
    )
    refs.add_argument(
        "-i",
        "--input",
        type=Path,
        required=True,
        help="Path to prime database",
    )

    # notes subcommand
    notes_parser: ArgumentParser = commands.add_parser(
        name="notes",
        help="Import Git notes from a captured refs snapshot",
    )
    notes_parser.add_argument(
        "-i",
        "--input",
        type=Path,
        required=True,
        help="Path to the Prime database",
    )
    notes_parser.add_argument(
        "--snapshot-id",
        type=int,
        required=True,
        help="ID of the existing refs snapshot whose notes refs to import",
    )

    reflogs_parser = commands.add_parser(
        name="reflogs",
        help="Capture local Git reflog entries in the database",
    )
    reflogs_parser.add_argument(
        "-i",
        "--input",
        type=Path,
        required=True,
        help="Path to prime database",
    )

    mailmap_parser = commands.add_parser(
        name="mailmap",
        help="Capture email mappings from the worktree's .mailmap",
    )
    mailmap_parser.add_argument(
        "-i",
        "--input",
        type=Path,
        required=True,
        help="Path to prime database",
    )

    diffs_parser = commands.add_parser(
        name="diffs", help="Populate commit comparison results"
    )
    diffs_parser.add_argument(
        "-i", "--input", type=Path, required=True, help="Path to Prime database"
    )

    return parser.parse_args()


def main() -> None:
    """Parse arguments, configure stderr logging, and run a Prime command.

    After successful parsing, configure Loguru at the requested log level
    and dispatch ``init`` or ``commit``. Help, version, and argument-error
    exits occur before logging is configured. Command-handler exceptions
    propagate to the caller.
    """
    args: Namespace = cli()

    logger.remove()
    logger.add(
        sys.stderr,
        level=args.log_level,
        format="{time:HH:mm:ss} | {level: <8} | {message}",
        diagnose=False,
    )

    logger.debug("Running Prime command: {}", args.command)

    match args.command:
        case "init":
            init(args=args)
        case "commits":
            commits(args=args)
        case "trailers":
            trailers(args=args)
        case "refs":
            refs(args=args)
        case "notes":
            notes(args=args)
        case "reflogs":
            reflogs(args=args)
        case "mailmap":
            mailmap(args=args)
        case "diffs":
            diffs(args=args)
        case _:
            print("Not implemented")


if __name__ == "__main__":
    main()
