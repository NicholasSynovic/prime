from argparse import ArgumentParser, Namespace
from pathlib import Path

from prime import get_version
from prime.commit import commit
from prime.init import init


def cli() -> Namespace:
    # Top level parser
    parser: ArgumentParser = ArgumentParser(
        prog="prime",
        description="Process Internal MEtrics of git repositories",
        epilog="Created by Nicholas M. Synovic",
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

    # commit subcommand
    commit: ArgumentParser = commands.add_parser(
        name="commit",
        help="Extract commit information from a repository",
    )
    commit.add_argument(
        "-i",
        "--input",
        type=Path,
        required=True,
        help="Path to prime database",
    )

    return parser.parse_args()


def main() -> None:
    args: Namespace = cli()

    match args.command:
        case "init":
            init(args=args)
        case "commit":
            commit(args=args)
        case _:
            print("Not implemented")


if __name__ == "__main__":
    main()
