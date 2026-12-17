"""Import Git commit metadata and ordered parent IDs into a PRIME database.

Use :py:func:`~prime.commit.parse_commit` to verify and parse a raw commit
payload without opening a repository. Use :py:func:`~prime.commit.iter_commits`
to read commit records from an open repository.

The :py:func:`~prime.commit.commits` command reads the object IDs (OIDs)
already stored in the selected database and skips them before reading Git
object payloads. An empty commits table excludes nothing from the revision
walk.
"""

import re
from argparse import Namespace
from collections.abc import Iterator
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import new as new_hash
from pathlib import Path

from git import Repo
from loguru import logger

from prime.db import CommitRow, CommitRowImport, PrimeConfigTable
from prime.db.relational import RelationalDB
from prime.utils import decode_text

_OID_LENGTHS = {"sha1": 40, "sha256": 64}
_HEX_DIGITS = frozenset("0123456789abcdef")


@dataclass
class Identity:
    """Represent the author or committer recorded in a Git commit.

    The offset token is preserved as parsed. Access :attr:`recorded_at` to
    validate the token and convert the epoch to a timezone-aware datetime.

    :param name: Recorded author or committer name.
    :param email: Recorded author or committer email address.
    :param epoch: Recorded Unix timestamp in seconds.
    :param offset: Original timezone offset token, such as ``-0330``.
    """

    name: str
    email: str
    epoch: int
    offset: str

    @property
    def recorded_at(self) -> datetime:
        """Return the recorded instant in the identity's fixed UTC offset.

        Both ``-0000`` and ``+0000`` produce a zero UTC offset. The original
        :attr:`offset` token is not modified.

        :returns: A timezone-aware datetime representing :attr:`epoch`.
        :raises ValueError: If :attr:`offset` is not a ``±HHMM`` token with
            hours from 00 to 23 and minutes from 00 to 59.
        :raises OverflowError: If the timestamp is outside the supported
            conversion range.
        :raises OSError: If the platform cannot convert the timestamp.

        >>> from prime.commit import Identity
        >>> identity = Identity("Example Author", "author@example.com", 0, "-0330")
        >>> identity.recorded_at.isoformat()
        '1969-12-31T20:30:00-03:30'
        >>> identity.recorded_at.timestamp() == identity.epoch
        True
        """
        if re.fullmatch(r"[+-][0-9]{4}", self.offset) is None:
            raise ValueError(f"Invalid Git timezone offset: {self.offset!r}")

        hours: int = int(self.offset[1:3])
        minutes: int = int(self.offset[3:5])

        # Check for valid hours and minutes
        if hours > 23 or minutes > 59:
            raise ValueError(f"Invalid Git timezone offset: {self.offset!r}")

        # Set the sign based on the offset value
        sign: int = -1 if self.offset[0] == "-" else 1

        # Create the timezone object
        tz: timezone = timezone(timedelta(minutes=sign * (hours * 60 + minutes)))

        # Compute the datetime
        return datetime.fromtimestamp(self.epoch, tz=tz)


def _validate_oid(value: str, *, length: int, field: str) -> str:
    """Check that an object ID has the expected lowercase hexadecimal form.

    Check only the string's form, not whether the object exists or matches
    a payload.

    :param value: Object ID to check.
    :param length: Required number of hexadecimal characters.
    :param field: Label identifying the field in error messages.
    :returns: The original object ID, unchanged.
    :raises ValueError: If the length differs or a character is not a
        lowercase hexadecimal digit.

    >>> from prime.commit import _validate_oid
    >>> oid = "a1" * 20
    >>> _validate_oid(oid, length=40, field="tree") == oid
    True
    >>> try:
    ...     _validate_oid(oid.upper(), length=40, field="tree")
    ... except ValueError:
    ...     print("Uppercase object ID rejected")
    Uppercase object ID rejected
    """
    if len(value) != length or any(char not in _HEX_DIGITS for char in value):
        raise ValueError(f"{field}: invalid full object ID {value!r}")
    return value


def _parse_identity(
    value: bytes,
    *,
    oid: str,
    field: str,
) -> Identity:
    """Parse the value of a Git author or committer header.

    Preserve spaces in the name. Decode the name and email as UTF-8
    with replacement for invalid bytes. Return the timezone offset
    token as ASCII text without normalizing it or validating its range.

    :param value: Header value containing the name, angle-bracketed email,
        epoch timestamp, and timezone offset token.
    :param oid: Commit object ID to include in error messages.
    :param field: Header name to include in error messages.
    :returns: The parsed :class:`Identity`, with the original offset token.
    :raises ValueError: If the identity fields cannot be split as expected
        or the epoch cannot be parsed as an integer.
    :raises UnicodeDecodeError: If the offset token is not ASCII.

    >>> from prime.commit import _parse_identity
    >>> value = b"Example Author <author@example.com> 1700000000 -0000"
    >>> identity = _parse_identity(value, oid="a" * 40, field="author")
    >>> identity.name, identity.email, identity.epoch, identity.offset
    ('Example Author', 'author@example.com', 1700000000, '-0000')
    """
    identity: bytes
    epoch: bytes
    offset: bytes
    name: bytes
    email: bytes
    try:
        # Split from right to left, seperating out the identity (name + email),
        # epoch, and offset
        identity, epoch, offset = value.rsplit(b" ", 2)

        # Check to make sure that the email delimitter closes properly. Raises
        # ValueError if there are any errors
        if not identity.endswith(b">"):
            raise ValueError("missing closing email delimiter")

        # Split again from the right to extract the name and email. Names can
        # have more than one space, so splitting on the first deliminater
        # garuntees that names are kept in check.
        name, email = identity[:-1].rsplit(b" <", 1)

    except ValueError as exc:
        raise ValueError(f"{oid}: malformed {field} identity") from exc

    # Return decoded data
    return Identity(
        name=decode_text(name, "utf-8"),
        email=decode_text(email, "utf-8"),
        epoch=int(epoch),
        offset=offset.decode("ascii"),
    )


def parse_commit(oid: str, payload: bytes, *, object_format: str) -> CommitRowImport:
    r"""Verify a commit's object ID and extract its metadata and direct parents.

    Preserve the original payload and the author and committer timezone
    offset tokens. Decode identity names and emails as UTF-8. Decode the
    message using its declared encoding, or UTF-8 if none is declared.
    When decoding fails, fall back to UTF-8 with replacement characters.

    Parent OIDs retain their header order. This function does not look up
    the tree or parent objects.

    :param oid: Full lowercase hexadecimal object ID of the commit.
    :param payload: Exact uncompressed commit payload, excluding the Git
        object type and length prefix.
    :param object_format: Repository storage hash algorithm, ``sha1`` or
        ``sha256``.
    :returns: A :class:`~prime.db.CommitRowImport` containing the parsed
    commit row and its direct parent OIDs in header order.
    :raises ValueError: If the object format is unsupported, an object ID
        is invalid, the payload does not hash to ``oid``, the header/message
        separator is missing, a required header is missing, a singleton
        metadata header is repeated, or an identity is malformed.
    :raises UnicodeDecodeError: If a tree or parent OID, an identity offset,
        or the encoding header value is not ASCII.

    >>> from hashlib import sha1
    >>> from prime.commit import parse_commit
    >>> first, second = "2" * 40, "1" * 40
    >>> identity = b"Example Author <author@example.com> 0 +0000"
    >>> payload = b"\n".join([
    ...     b"tree " + b"a" * 40,
    ...     b"parent " + first.encode("ascii"),
    ...     b"parent " + second.encode("ascii"),
    ...     b"author " + identity,
    ...     b"committer " + identity,
    ...     b"",
    ...     b"Merge example\n",
    ... ])
    >>> oid = sha1(f"commit {len(payload)}\0".encode("ascii") + payload).hexdigest()
    >>> record = parse_commit(oid, payload, object_format="sha1")
    >>> record.parent_oids == (first, second)
    True
    >>> record.row.raw_commit == payload
    True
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
    author_identity: Identity = _parse_identity(
        fields[b"author"],
        oid=oid,
        field="author",
    )
    committer_identity: Identity = _parse_identity(
        fields[b"committer"],
        oid=oid,
        field="committer",
    )

    encoding = fields[b"encoding"].decode("ascii") if b"encoding" in fields else None

    return CommitRowImport(
        row=CommitRow(
            commit_oid=oid,
            tree_oid=tree_oid,
            author_name=author_identity.name,
            author_email=author_identity.email,
            author_epoch=author_identity.epoch,
            author_tz_offset=author_identity.offset,
            committer_name=committer_identity.name,
            committer_email=committer_identity.email,
            committer_epoch=committer_identity.epoch,
            committer_tz_offset=committer_identity.offset,
            message_encoding=encoding,
            message_text=decode_text(message, encoding or "utf-8"),
            raw_commit=payload,
        ),
        parent_oids=tuple(parent_oids),
    )


def iter_commits(
    repo: Repo,
    *,
    object_format: str,
    exclude_oids: AbstractSet[str] = frozenset(),
) -> Iterator[CommitRowImport]:
    """Yield validated commit records from Git's ``rev-list --all`` walk.

    Load the revision list before yielding records. Skip OIDs in
    ``exclude_oids`` before requesting their payloads, then read and validate
    the remaining commits one at a time in revision-list order. By default,
    the exclusion set is empty.

    Set ``GIT_NO_REPLACE_OBJECTS=1`` in the Git command environment during
    iteration. Read parent OIDs from the commit headers, preserving their
    order even when the parent objects are unavailable in a shallow clone.

    :param repo: Open repository to read. Keep it open until iteration ends.
    :param object_format: Repository storage hash algorithm, ``sha1`` or
        ``sha256``.
    :param exclude_oids: Full commit OIDs to skip before reading or validating
        their payloads.
    :yields: A :class:`~prime.db.CommitRowImport` for each non-excluded
        commit, including its ordered direct parent OIDs.
    :raises git.exc.GitCommandError: If Git fails to enumerate the history
        or read an object.
    :raises ValueError: If an object has an unexpected ID, type, or payload
        length, or its payload fails parsing or validation.
    """
    with repo.git.custom_environment(GIT_NO_REPLACE_OBJECTS="1"):
        logger.debug("Enumerating commits with git rev-list --all")
        commit_oids = repo.git.rev_list("--all", "--").splitlines()
        logger.debug("Git revision walk found {} commit IDs", len(commit_oids))

        for requested_oid in commit_oids:
            if requested_oid in exclude_oids:
                continue

            oid: str | bytes
            object_type: str
            size: int
            payload: bytes
            oid, object_type, size, payload = repo.git.get_object_data(
                requested_oid,
            )

            returned_oid: str
            if isinstance(oid, bytes):
                returned_oid = oid.decode("ascii")
            else:
                returned_oid = oid

            if returned_oid != requested_oid:
                raise ValueError(
                    f"{requested_oid}: Git returned object {returned_oid}",
                )
            if object_type != b"commit":
                raise ValueError(
                    f"{requested_oid}: expected a commit, got {object_type!r}"
                )
            if len(payload) != size:
                raise ValueError(f"{requested_oid}: incomplete commit payload")

            yield parse_commit(
                returned_oid,
                payload,
                object_format=object_format,
            )


def commits(args: Namespace) -> None:
    """Import previously unseen commits and their direct parent edges.

    Load the existing PRIME database and its saved repository configuration.
    Take a snapshot of the stored commit OIDs, enumerate the repository with
    ``git rev-list --all``, and skip matching OIDs before reading their
    payloads. An empty commits table imports every commit in the walk; a
    rerun with no new OIDs reads no commit payloads.

    Write commit rows and parent edges in batches. If a batch fails, earlier
    committed batches remain in the database. On success, log the number of
    commits processed that were absent from the initial OID snapshot. This
    count does not guarantee how many rows this invocation inserted if
    another importer was running concurrently.

    Existing commits are not revalidated, and their parent edges are not
    backfilled by this command.

    :param args: Parsed command arguments. ``args.input`` is the path to the
        PRIME database whose saved configuration identifies the repository.
    :raises FileNotFoundError: If the database file does not exist.
    :raises LookupError: If the configuration lookup finds no saved row.
    :raises RuntimeError: If the configuration schema requires migration or
        stored commit data conflicts with a commit or parent edge being written.
    :raises ValueError: If the configuration lookup returns ``None``, the
        repository's storage hash algorithm is unsupported or differs from
        the saved value, or a commit being imported fails validation.
    :raises git.exc.GitCommandError: If Git fails to enumerate the history
        or read a commit object.
    """
    db: RelationalDB = RelationalDB(db_path=Path(args.input))
    db.load()

    config: PrimeConfigTable | None = db.get_prime_config_table()
    if config is None:
        raise ValueError("No prime_config table found")

    existing_oids = db.get_commit_oids()
    logger.debug(
        "Found {} stored commit OIDs in {}",
        len(existing_oids),
        db.db_path,
    )

    with config.get_repo() as repo:
        logger.debug(
            "Importing Git history from {} into {} (object format: {})",
            config.repo_path,
            db.db_path,
            config.object_format,
        )

        new_rows = iter_commits(
            repo,
            object_format=config.object_format,
            exclude_oids=existing_oids,
        )
        processed = db.write_commits(rows=new_rows)

    logger.info(
        "Processed {} previously unseen commits in {}",
        processed,
        db.db_path,
    )
