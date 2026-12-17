"""Capture Git references from the repository configured in a Prime database.

Use :func:`iter_refs` to inspect an open repository without writing to the
database, or :func:`refs` to persist a new capture snapshot.
"""

from argparse import Namespace
from collections.abc import Iterator
from pathlib import Path
from time import time

from git import Repo
from git.exc import GitCommandError
from loguru import logger

from prime.db import PrimeConfigTable
from prime.db.relational import RefRow, RelationalDB

_PRIVATE_PREFIXES = ("refs/bisect/", "refs/worktree/", "refs/rewritten/")


def iter_refs(repo: Repo) -> Iterator[RefRow]:
    """Yield the configured context's enumerable refs and HEAD.

    Resolve symbolic refs to their object IDs while retaining their immediate
    targets. Peel by captured OID, not by ref name. An unresolved symbolic
    HEAD retains its name and symbolic target but has no object ID.

    Other root refs and pseudorefs are outside the capture scope. Keep the
    repository open until iteration ends. This is not an atomic Git read.
    """
    git = repo.git
    peeled_oids: dict[str, str] = {}

    def peel(oid: str | None) -> str | None:
        if oid is None:
            return None
        if oid not in peeled_oids:
            peeled_oids[oid] = git.rev_parse(
                "--verify", "--end-of-options", f"{oid}^{{}}"
            )
        return peeled_oids[oid]

    with git.custom_environment(GIT_NO_REPLACE_OBJECTS="1"):
        output: bytes = git.for_each_ref(
            "--format=%(refname)%00%(objectname)%00%(symref)",
            "refs/",
            stdout_as_string=False,
        )
        for line in output.split(b"\n"):
            if not line:
                continue
            name_bytes, oid_bytes, sym_bytes = line.split(b"\0")
            name = name_bytes.decode("utf-8")
            oid = oid_bytes.decode("ascii") or None
            symbolic = (
                git.symbolic_ref(name, stdout_as_string=False).decode("utf-8")
                if sym_bytes
                else None
            )

            if oid is None and symbolic is None:
                raise ValueError(f"{name}: ref has no object or symbolic target")

            yield RefRow(
                ref_context=(
                    "configured" if name.startswith(_PRIVATE_PREFIXES) else "shared"
                ),
                ref_name=name,
                target_object_oid=oid,
                symbolic_target=symbolic,
                peeled_object_oid=peel(oid),
            )

        try:
            head_symbolic = git.symbolic_ref(
                "--quiet",
                "HEAD",
                stdout_as_string=False,
            ).decode("utf-8")
        except GitCommandError as exc:
            if exc.status != 1:
                raise
            head_symbolic = None

        try:
            head_oid = git.rev_parse("--verify", "--quiet", "HEAD^{object}")
        except GitCommandError as exc:
            if head_symbolic is None or exc.status != 1:
                raise
            head_oid = None

        yield RefRow(
            "configured",
            "HEAD",
            head_oid,
            head_symbolic,
            peel(head_oid),
        )


def refs(args: Namespace) -> None:
    """Capture a fresh refs snapshot in the database at ``args.input``.

    ``args.batch_size``, if supplied, limits rows per database batch. All
    batches share one transaction. Extraction errors leave no snapshot.
    """
    batch_size = getattr(args, "batch_size", 500)
    db = RelationalDB(db_path=Path(args.input))
    db.load()
    config: PrimeConfigTable | None = db.get_prime_config_table()
    if config is None:
        raise LookupError("No prime_config row found")

    logger.debug("Capturing refs from {} into {}", config.repo_path, db.db_path)
    with config.get_repo() as repo:
        object_format = repo.git.rev_parse("--show-object-format")
        if object_format != config.object_format:
            raise ValueError(
                f"Repository object format {object_format!r} does not match "
                f"configured format {config.object_format!r}"
            )
        git_version = repo.git.version()
        captured_at_epoch = int(time())
        rows = list(iter_refs(repo))

    snapshot_id = db.write_ref_snapshot(
        rows=rows,
        captured_at_epoch=captured_at_epoch,
        source=str(config.repo_path),
        git_version=git_version,
        batch_size=batch_size,
    )

    logger.info(
        "Captured {} refs in snapshot {} in {}",
        len(rows),
        snapshot_id,
        db.db_path,
    )
