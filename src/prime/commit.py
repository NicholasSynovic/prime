import logging
from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path

from git import Repo

from prime.db import DB, CommitRow

logger = logging.getLogger(__name__)


def _decode_text(data: bytes, encoding: str, *, oid: str, field: str) -> str:
    try:
        return data.decode(encoding)
    except (LookupError, UnicodeError):
        logger.warning(
            "%s: could not decode %s as %s; using UTF-8 with replacement",
            oid,
            field,
            encoding,
        )
        return data.decode("utf-8", errors="replace")


def _parse_identity(value: bytes, *, oid: str, field: str) -> tuple[str, str, int, str]:
    # Split from the right so names containing spaces remain intact.
    identity, epoch, offset = value.rsplit(b" ", 2)
    if not identity.endswith(b">"):
        raise ValueError(f"{oid}: malformed {field} identity")

    name, email = identity[:-1].rsplit(b" <", 1)
    return (
        _decode_text(name, "utf-8", oid=oid, field=f"{field} name"),
        _decode_text(email, "utf-8", oid=oid, field=f"{field} email"),
        int(epoch),
        offset.decode("ascii"),
    )


def parse_commit(oid: str, payload: bytes) -> CommitRow:
    header, separator, message = payload.partition(b"\n\n")
    if not separator:
        raise ValueError(f"{oid}: missing commit header/message separator")

    wanted = {b"tree", b"author", b"committer", b"encoding"}
    fields: dict[bytes, bytes] = {}

    for line in header.split(b"\n"):
        if line.startswith(b" "):
            continue  # Continuation of a multiline header, e.g. gpgsig.
        key, space, value = line.partition(b" ")
        if space and key in wanted:
            if key in fields:
                raise ValueError(f"{oid}: duplicate {key.decode('ascii')} header")
            fields[key] = value

    missing = {b"tree", b"author", b"committer"} - fields.keys()
    if missing:
        labels = ", ".join(key.decode("ascii") for key in sorted(missing))
        raise ValueError(f"{oid}: missing required headers: {labels}")

    author_name, author_email, author_epoch, author_offset = _parse_identity(
        fields[b"author"], oid=oid, field="author"
    )
    committer_name, committer_email, committer_epoch, committer_offset = (
        _parse_identity(fields[b"committer"], oid=oid, field="committer")
    )
    encoding = fields[b"encoding"].decode("ascii") if b"encoding" in fields else None

    return CommitRow(
        commit_oid=oid,
        tree_oid=fields[b"tree"].decode("ascii"),
        author_name=author_name,
        author_email=author_email,
        author_epoch=author_epoch,
        author_tz_offset=author_offset,
        committer_name=committer_name,
        committer_email=committer_email,
        committer_epoch=committer_epoch,
        committer_tz_offset=committer_offset,
        message_encoding=encoding,
        message_text=_decode_text(
            message, encoding or "utf-8", oid=oid, field="message"
        ),
        raw_commit=payload,
    )


def iter_commits(repo: Repo) -> Iterator[CommitRow]:
    """Yield one row per full commit OID, or per --all commit if omitted."""
    with repo.git.custom_environment(GIT_NO_REPLACE_OBJECTS="1"):
        commit_oids = (
            repo.git(c="core.commitGraph=true").rev_list("--all", "--").splitlines()
        )
        for requested_oid in commit_oids:
            oid, object_type, size, payload = repo.git.get_object_data(requested_oid)
            if object_type != b"commit":
                raise ValueError(f"{requested_oid}: expected commit, got {object_type}")

            oid_text = oid.decode("ascii")

            if len(payload) != size:
                raise ValueError(f"{oid_text}: incomplete commit payload")
            yield parse_commit(oid_text, payload)


def commit(args: Namespace) -> None:
    db = DB(db_path=Path(args.input))
    config = db.get_prime_config()

    with config.get_repo() as repo:
        processed = db.write_commits(iter_commits(repo=repo))

    logger.info(
        "Processed %d commits in %s (existing commits skipped)",
        processed,
        db.db_path,
    )


def write_commits(
    self,
    rows: Iterable[CommitRow],
    *,
    batch_size: int = 5_000,
) -> int:
    """Write commit batches and return the number of rows processed."""
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    if not self.db_path.is_file():
        raise FileNotFoundError(f"Database file not found: {self.db_path}")

    table = self.metadata.tables.get("commits")
    if table is None:
        table = Table("commits", MetaData(), autoload_with=self.engine)

    statement = sqlite_insert(table).on_conflict_do_nothing(
        index_elements=[table.c.commit_oid],
    )

    processed = 0
    for batch in batched(rows, batch_size):
        with self.engine.begin() as conn:
            conn.execute(statement, [asdict(row) for row in batch])
        processed += len(batch)

    return processed
