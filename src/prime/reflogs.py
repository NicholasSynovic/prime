"""Capture file-backed Git reflogs in a Prime database."""

import re
from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path
from time import time

from git import Repo
from loguru import logger

from prime.db import ReflogRow
from prime.db.relational import RelationalDB

_OID_LENGTHS = {"sha1": 40, "sha256": 64}
_PRIVATE_PREFIXES = ("refs/bisect/", "refs/worktree/", "refs/rewritten/")
_CAPTURE_SCOPE = "configured-context:file-reflogs-v1"

_IDENTITY = re.compile(rb"(.*) <([^<>]*)> (-?[0-9]+) ([+-][0-9]{4})")


def parse_reflog_entry(
    raw: bytes,
    *,
    ref_context: str,
    ref_name: str,
    ordinal: int,
    object_format: str,
) -> ReflogRow:
    """Parse one LF-terminated record, preserving its original bytes."""
    label = f"{ref_context}:{ref_name}: record {ordinal}"
    if not raw.endswith(b"\n"):
        raise ValueError(f"{label}: incomplete reflog record")

    header, tab, message = raw[:-1].partition(b"\t")
    fields = header.split(b" ", 2)
    if len(fields) != 3:
        raise ValueError(f"{label}: malformed reflog header")
    old, new, actor = fields

    length = _OID_LENGTHS[object_format]
    oid_pattern = rb"[0-9a-f]{%d}" % length
    if not all(re.fullmatch(oid_pattern, oid) for oid in (old, new)):
        raise ValueError(f"{label}: malformed object ID")

    identity = _IDENTITY.fullmatch(actor)
    if identity is None:
        raise ValueError(f"{label}: malformed reflog actor")
    name, email, timestamp, offset = identity.groups()
    zero = b"0" * length

    return ReflogRow(
        ref_context=ref_context,
        ref_name=ref_name,
        ordinal=ordinal,
        old_object_oid=None if old == zero else old.decode("ascii"),
        new_object_oid=None if new == zero else new.decode("ascii"),
        actor_name=name.decode("utf-8", errors="replace"),
        actor_email=email.decode("utf-8", errors="replace"),
        event_epoch=int(timestamp),
        event_tz_offset=offset.decode("ascii"),
        message=message.decode("utf-8", errors="replace") if tab else None,
        raw_entry=raw,
    )


def iter_reflogs(repo: Repo, *, object_format: str) -> Iterator[ReflogRow]:
    """Read shared ref logs and the configured worktree's private logs."""
    git = repo.git
    common_dir = Path(git.rev_parse("--path-format=absolute", "--git-common-dir"))
    head_log = Path(git.rev_parse("--path-format=absolute", "--git-path", "logs/HEAD"))

    def read_log(context: str, name: str, path: Path) -> Iterator[ReflogRow]:
        with path.open("rb") as stream:
            for ordinal, raw in enumerate(stream):
                yield parse_reflog_entry(
                    raw,
                    ref_context=context,
                    ref_name=name,
                    ordinal=ordinal,
                    object_format=object_format,
                )

    if head_log.is_file():
        yield from read_log("configured", "HEAD", head_log)

    for context, root in (
        ("shared", common_dir / "logs"),
        ("configured", head_log.parent),
    ):
        for path in sorted((root / "refs").rglob("*")):
            if not path.is_file() or path.name.endswith(".lock"):
                continue
            name = path.relative_to(root).as_posix()
            is_private = name.startswith(_PRIVATE_PREFIXES)
            if is_private != (context == "configured"):
                continue
            yield from read_log(context, name, path)


def reflogs(args: Namespace) -> None:
    """Capture a new reflog snapshot in the database at args.input."""
    db = RelationalDB(db_path=Path(args.input))
    db.load()

    config = db.get_prime_config_table()
    if config is None:
        raise LookupError("No prime_config row found")

    with config.get_repo() as repo:
        object_format = repo.git.rev_parse("--show-object-format")
        if object_format != config.object_format:
            raise ValueError(
                f"Repository object format {object_format!r} does not match "
                f"configured format {config.object_format!r}"
            )

        git_version = repo.git.version()
        captured_at_epoch = int(time())
        rows = list(iter_reflogs(repo, object_format=object_format))

    snapshot_id = db.write_reflog_snapshot(
        rows=rows,
        captured_at_epoch=captured_at_epoch,
        source=str(config.repo_path),
        git_version=git_version,
        capture_scope=_CAPTURE_SCOPE,
    )
    logger.info(
        "Captured {} reflog entries in snapshot {} in {}",
        len(rows),
        snapshot_id,
        db.db_path,
    )
