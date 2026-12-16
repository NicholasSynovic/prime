"""Populate commit_notes from the notes refs in a Prime capture snapshot."""

import re
from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path

from git import Repo
from loguru import logger

from prime.db import CommitNoteRow
from prime.db.relational import RelationalDB

_OID_LENGTHS = {"sha1": 40, "sha256": 64}


def iter_notes(
    repo: Repo,
    *,
    notes_ref: str,
    tip_oid: str,
    object_format: str,
) -> Iterator[CommitNoteRow]:
    """Read note mappings and exact blob bytes from a captured notes tip."""
    oid_length = _OID_LENGTHS[object_format]
    full_oid = re.compile(rb"[0-9a-fA-F]{%d}" % oid_length)
    prefix = re.compile(rb"[0-9a-fA-F]{2}")
    if not full_oid.fullmatch(tip_oid.encode("ascii")):
        raise ValueError(f"{notes_ref}: invalid captured tip OID {tip_oid!r}")

    seen: set[str] = set()
    git = repo.git

    with git.custom_environment(GIT_NO_REPLACE_OBJECTS="1"):
        entries: bytes = git.ls_tree(
            "-r", "-z", f"{tip_oid}^{{tree}}", stdout_as_string=False
        )
        for entry in entries.split(b"\0"):
            if not entry:
                continue

            header, path = entry.split(b"\t", 1)
            mode, kind, blob = header.split(b" ")
            if kind != b"blob" or mode not in {b"100644", b"100755"}:
                continue

            parts = path.split(b"/")
            annotated = b"".join(parts)
            if not full_oid.fullmatch(annotated):
                continue
            if any(not prefix.fullmatch(part) for part in parts[:-1]):
                continue
            if not parts[-1]:
                continue

            annotated_oid = annotated.decode("ascii").lower()
            if annotated_oid in seen:
                raise ValueError(f"{notes_ref}: duplicate note for {annotated_oid}")
            seen.add(annotated_oid)

            blob_oid = blob.decode("ascii")
            content: bytes = git.cat_file(
                "blob",
                blob_oid,
                stdout_as_string=False,
                strip_newline_in_stdout=False,
            )
            yield CommitNoteRow(
                notes_ref=notes_ref,
                annotated_object_oid=annotated_oid,
                notes_ref_tip_oid=tip_oid,
                note_blob_oid=blob_oid,
                note_content=content,
            )


def notes(args: Namespace) -> None:
    """Populate notes for the refs snapshot selected by args.snapshot_id."""
    db = RelationalDB(db_path=Path(args.input))
    db.load()

    config = db.get_prime_config_table()
    if config is None:
        raise LookupError("No prime_config row found")

    tips = db.get_notes_ref_tips(snapshot_id=args.snapshot_id)
    rows: list[CommitNoteRow] = []

    with config.get_repo() as repo:
        object_format = repo.git.rev_parse("--show-object-format")
        if object_format != config.object_format:
            raise ValueError(
                f"Repository object format {object_format!r} does not match "
                f"configured format {config.object_format!r}"
            )

        for notes_ref, tip_oid in tips.items():
            logger.debug("Reading notes from {} at {}", notes_ref, tip_oid)
            rows.extend(
                iter_notes(
                    repo,
                    notes_ref=notes_ref,
                    tip_oid=tip_oid,
                    object_format=object_format,
                )
            )

    db.replace_commit_notes(snapshot_id=args.snapshot_id, rows=rows)
    logger.info(
        "Stored {} notes from {} refs in snapshot {} in {}",
        len(rows),
        len(tips),
        args.snapshot_id,
        db.db_path,
    )
