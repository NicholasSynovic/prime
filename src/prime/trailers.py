_TRAILER_PROFILE: str = "prime-strict-colon-text-v1"

from argparse import Namespace

from loguru import logger

from prime.db import TrailerRow
from prime.db.relational import RelationalDB
from prime.utils import parse_commit_trailers


def trailers(args: Namespace) -> None:
    """Backfill strict trailer rows from stored commit messages.

    Replace rows for the text parser profile in atomic batches, including
    clearing stale rows when a commit now yields no trailers. Leave other
    parser profiles unchanged. If a batch fails, earlier committed batches
    remain in the database.

    :param args: Command arguments with the database path in ``args.input``.
    :raises FileNotFoundError: If the input database file does not exist.
    :raises TypeError: If a selected commit OID or message is not a string.
    """
    db: RelationalDB = RelationalDB(db_path=args.input)
    db.load()

    processed: int = 0
    total: int = 0

    logger.debug("Extracting commit trailers with profile {}", _TRAILER_PROFILE)

    batch: list[dict[str, object]]
    commit: dict[str, object]
    ordinal: int
    key: str
    value: str

    # Create batches of commit object IDs and messages from the database
    for batch in db.get_commits_table_columns(
        ["commit_oid", "message_text"],
        batch_size=args.batch_size,
    ):
        # Lists for the current iteration
        commit_oids: list[str] = []
        rows: list[TrailerRow] = []

        # For each commit OID and message in the batch, parse out the specifc
        for commit in batch:
            oid: object = commit["commit_oid"]
            message: object = commit["message_text"]

            # Test to make sure OID and message are strings
            if not isinstance(oid, str):
                raise TypeError("Expected a text commit_oid")
            if not isinstance(message, str):
                raise TypeError(f"{oid}: expected a text message_text")

            # Append OID to the current iterations list
            commit_oids.append(oid)

            # For each identified trailer, create a TrailerRow object for it and
            # append the object to the rows
            for ordinal, (key, value) in enumerate(
                parse_commit_trailers(message),
            ):
                rows.append(
                    TrailerRow(
                        commit_oid=oid,
                        parser_profile=_TRAILER_PROFILE,
                        ordinal=ordinal,
                        trailer_key=key,
                        trailer_value=value,
                    )
                )

        # Write this iterations rows to the database
        db.replace_commit_trailers(
            commit_oids=commit_oids,
            parser_profile=_TRAILER_PROFILE,
            rows=rows,
        )

        # Count the number of current iteration and total trailers processed
        processed += len(batch)
        total += len(rows)

        logger.debug("Backfilled {} trailers from {} commits", len(rows), len(batch))

    logger.info(
        "Backfilled {} trailers from {} commits in {}",
        total,
        processed,
        db.db_path,
    )
