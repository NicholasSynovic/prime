"""Import commit objects and ordered ancestry into a Prime database."""

import logging
from argparse import Namespace
from collections.abc import Iterator
from hashlib import new as new_hash
from pathlib import Path

from git import Repo

from prime.db import DB, CommitImport, CommitRow

logger = logging.getLogger(__name__)

_OID_LENGTHS = {"sha1": 40, "sha256": 64}
_HEX_DIGITS = frozenset("0123456789abcdef")


def _decode_text(data: bytes, encoding: str) -> str:
    try:
        return data.decode(encoding)
    except (LookupError, UnicodeError):
        return data.decode("utf-8", errors="replace")


def _validate_oid(value: str, *, length: int, field: str) -> str:
    if len(value) != length or any(char not in _HEX_DIGITS for char in value):
        raise ValueError(f"{field}: invalid full object ID {value!r}")
    return value


def _parse_identity(value: bytes, *, oid: str, field: str) -> tuple[str, str, int, str]:
    try:
        identity, epoch, offset = value.rsplit(b" ", 2)
        if not identity.endswith(b">"):
            raise ValueError("missing closing email delimiter")
        name, email = identity[:-1].rsplit(b" <", 1)
        return (
            _decode_text(name, "utf-8"),
            _decode_text(email, "utf-8"),
            int(epoch),
            offset.decode("ascii"),
        )
    except ValueError as exc:
        raise ValueError(f"{oid}: malformed {field} identity") from exc


def parse_commit(oid: str, payload: bytes, *, object_format: str) -> CommitImport:
    """Validate a commit object and extract its metadata and direct parents.

    :param oid: Full object ID of the commit.
    :param payload: Exact uncompressed commit payload, without object framing.
    :param object_format: Repository storage hash algorithm.
    :returns: The commit row and its parent OIDs in header order.
    :raises ValueError: If the object format, object ID, or required commit
        metadata is invalid, or the payload does not match the object ID.
    """
    oid_length = _OID_LENGTHS.get(object_format)
    if oid_length is None:
        raise ValueError(f"Unsupported Git object format: {object_format!r}")

    _validate_oid(oid, length=oid_length, field="commit")

    digest = new_hash(object_format)
    digest.update(f"commit {len(payload)}\0".encode("ascii"))
    digest.update(payload)
    if digest.hexdigest() != oid:
        raise ValueError(f"{oid}: commit payload does not match object ID")

    header, separator, message = payload.partition(b"\n\n")
    if not separator:
        raise ValueError(f"{oid}: missing commit header/message separator")

    wanted = {b"tree", b"author", b"committer", b"encoding"}
    fields: dict[bytes, bytes] = {}
    parent_oids: list[str] = []

    for line in header.split(b"\n"):
        if line.startswith(b" "):
            continue  # Continuation of a multiline header, such as gpgsig.

        key, space, value = line.partition(b" ")
        if not space:
            raise ValueError(f"{oid}: malformed commit header {line!r}")

        if key == b"parent":
            parent_oids.append(
                _validate_oid(
                    value.decode("ascii"),
                    length=oid_length,
                    field=f"{oid}: parent",
                )
            )
        elif key in wanted:
            if key in fields:
                raise ValueError(f"{oid}: duplicate {key.decode('ascii')} header")
            fields[key] = value

    missing = {b"tree", b"author", b"committer"} - fields.keys()
    if missing:
        labels = ", ".join(key.decode("ascii") for key in sorted(missing))
        raise ValueError(f"{oid}: missing required headers: {labels}")

    tree_oid = _validate_oid(
        fields[b"tree"].decode("ascii"),
        length=oid_length,
        field=f"{oid}: tree",
    )
    author_name, author_email, author_epoch, author_offset = _parse_identity(
        fields[b"author"], oid=oid, field="author"
    )
    committer_name, committer_email, committer_epoch, committer_offset = (
        _parse_identity(fields[b"committer"], oid=oid, field="committer")
    )
    encoding = fields[b"encoding"].decode("ascii") if b"encoding" in fields else None

    return CommitImport(
        row=CommitRow(
            commit_oid=oid,
            tree_oid=tree_oid,
            author_name=author_name,
            author_email=author_email,
            author_epoch=author_epoch,
            author_tz_offset=author_offset,
            committer_name=committer_name,
            committer_email=committer_email,
            committer_epoch=committer_epoch,
            committer_tz_offset=committer_offset,
            message_encoding=encoding,
            message_text=_decode_text(message, encoding or "utf-8"),
            raw_commit=payload,
        ),
        parent_oids=tuple(parent_oids),
    )


def iter_commits(repo: Repo, *, object_format: str) -> Iterator[CommitImport]:
    """Yield validated commit records from the repository's ``--all`` walk.

    Get parent IDs from the original commit object, not from traversal
    output. A shallow boundary can therefore retain its recorded parents
    even when their objects are unavailable.

    :param repo: Repository to read.
    :param object_format: Repository storage hash algorithm.
    :returns: An iterator over commit records and ordered parent OIDs.
    :raises ValueError: If Git returns an unexpected object or invalid data.
    """
    with repo.git.custom_environment(GIT_NO_REPLACE_OBJECTS="1"):
        for requested_oid in repo.git.rev_list("--all", "--").splitlines():
            oid, object_type, size, payload = repo.git.get_object_data(requested_oid)
            returned_oid = oid.decode("ascii")

            if returned_oid != requested_oid:
                raise ValueError(f"{requested_oid}: Git returned object {returned_oid}")
            if object_type != b"commit":
                raise ValueError(
                    f"{requested_oid}: expected a commit, got {object_type!r}"
                )
            if len(payload) != size:
                raise ValueError(f"{requested_oid}: incomplete commit payload")

            yield parse_commit(returned_oid, payload, object_format=object_format)


def commit(args: Namespace) -> None:
    """Import commit metadata and direct parents into an existing database.

    :param args: Parsed ``commit`` arguments. ``input`` is the path to the
        Prime database; its configuration identifies the source repository.
    """
    db = DB(db_path=Path(args.input))
    db.create_tables()
    config = db.get_prime_config()

    with config.get_repo() as repo:
        processed = db.write_commits(
            iter_commits(repo, object_format=config.object_format)
        )

    logger.info("Processed %d commits in %s", processed, db.db_path)
