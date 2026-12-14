"""Backfill commit trailers from payloads stored in a Prime database."""

import os
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from git import Git
from git.exc import GitCommandError
from loguru import logger
from sqlalchemy import MetaData, Table, delete

from prime.db import DB


def _decode(data: bytes, encoding: str | None) -> str:
    try:
        return data.decode(encoding or "utf-8")
    except (LookupError, UnicodeError):
        return data.decode("utf-8", errors="replace")


def backfill(args: Namespace) -> None:
    """Populate commit trailers without opening the source repository.

    :param args: Parsed arguments with ``input`` pointing to the Prime
        database and an optional ``batch_size`` (default: 5000).
    """
    db = DB(db_path=Path(args.input))
    batch_size = getattr(args, "batch_size", 5_000)
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if not db.db_path.is_file():
        raise FileNotFoundError(f"Database file not found: {db.db_path}")

    with db.engine.connect() as conn:
        trailers = Table("commit_trailers", MetaData(), autoload_with=conn)

    processed = total = 0
    with TemporaryDirectory(prefix="prime-trailers-") as directory:
        git = Git(directory)
        # GitPython merges this mapping with the inherited environment.
        # Point Git explicitly at a nonexistent repository and disable config.
        env = {
            "GIT_DIR": str(Path(directory) / "no-repository"),
            "GIT_COMMON_DIR": str(Path(directory) / "no-repository"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "0",
            "GIT_CONFIG_PARAMETERS": "",
            "LC_ALL": "C",
        }
        version = git.version(env=env)
        profile = f"prime-trailers-v1 | {version} | parse,no-divider | declared-or-utf8"
        for batch in db.get_commits(batch_size=batch_size):
            rows = []
            for commit in batch:
                if commit.raw_commit is None:
                    raise ValueError(f"{commit.commit_oid}: missing raw commit payload")
                _, separator, message = commit.raw_commit.partition(b"\n\n")
                if not separator:
                    raise ValueError(
                        f"{commit.commit_oid}: missing commit message separator"
                    )
                try:
                    with TemporaryFile(mode="w+b") as stream:
                        stream.write(message)
                        stream.seek(0)
                        output = git.execute(
                            [
                                Git.GIT_PYTHON_GIT_EXECUTABLE,
                                "-c",
                                "trailer.separators=:",
                                "interpret-trailers",
                                "--parse",
                                "--no-divider",
                            ],
                            istream=stream,
                            stdout_as_string=False,
                            env=env,
                        )
                except GitCommandError as exc:
                    raise RuntimeError(
                        f"{commit.commit_oid}: trailer parser failed"
                    ) from exc
                lines = output.removesuffix(b"\n").split(b"\n") if output else []
                for ordinal, line in enumerate(lines, 1):
                    key, delimiter, value = line.partition(b":")
                    if not delimiter or not key:
                        raise ValueError(f"{commit.commit_oid}: invalid trailer output")
                    rows.append(
                        {
                            "commit_oid": commit.commit_oid,
                            "parser_profile": profile,
                            "ordinal": ordinal,
                            "trailer_key": _decode(key, commit.message_encoding),
                            "trailer_value": _decode(
                                value.removeprefix(b" "), commit.message_encoding
                            ),
                        }
                    )

            with db.engine.begin() as conn:
                for commit in batch:
                    conn.execute(
                        delete(trailers).where(
                            trailers.c.commit_oid == commit.commit_oid,
                            trailers.c.parser_profile == profile,
                        )
                    )
                if rows:
                    conn.execute(trailers.insert(), rows)
            processed += len(batch)
            total += len(rows)
            logger.debug(
                "Backfilled {} trailers from {} commits", len(rows), len(batch)
            )

    logger.info(
        "Backfilled {} trailers from {} commits in {}", total, processed, db.db_path
    )
