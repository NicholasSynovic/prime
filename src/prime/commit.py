import logging
from collections.abc import Iterable, Iterator
from pathlib import Path

from git import Repo

from db import DB, CommitRow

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


def commit(
    repo_path: Path,
    commit_oids: Iterable[str] | None = None,
) -> Iterator[CommitRow]:
    db: DB = DB()

    """Yield one row per full commit OID, or per --all commit if omitted."""
    with Repo(repo_path) as repo:
        # Keep this Repo local to the iterator so the batch process is opened
        # under this environment and isn't shared with another consumer.
        with repo.git.custom_environment(GIT_NO_REPLACE_OBJECTS="1"):
            if commit_oids is None:
                commit_oids = repo.git.rev_list(
                    "--all", "--", c="core.commitGraph=true"
                ).splitlines()

            for requested_oid in commit_oids:
                oid, object_type, size, payload = repo.git.get_object_data(
                    requested_oid
                )
                if object_type != "commit":
                    raise ValueError(
                        f"{requested_oid}: expected commit, got {object_type}"
                    )
                if len(payload) != size:
                    raise ValueError(f"{oid}: incomplete commit payload")
                yield parse_commit(oid, payload)
