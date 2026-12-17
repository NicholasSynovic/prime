"""Populate comparison status rows for imported commits."""

from argparse import Namespace
from pathlib import Path

from git import Git, Repo
from git.exc import GitCommandError
from loguru import logger

from prime.db import CommitDiffRow, DiffPlan
from prime.db.relational import RelationalDB

_DIFF_PROFILE = "prime-tree-no-renames-v1"


def _resolve_tree(git: Git, revision: str) -> str | None:
    logger.debug("Resolving Git revision {}", revision)
    try:
        oid = git.rev_parse("--verify", "--quiet", "--end-of-options", revision)
    except GitCommandError as exc:
        if exc.status == 1:
            logger.debug("Git revision {} did not resolve", revision)
            return None
        raise

    logger.debug("Git revision {} resolved to {}", revision, oid)
    return oid


def compare(repo: Repo, plan: DiffPlan) -> str:
    """Return the outcome of one planned comparison, not its patch."""
    git = repo.git
    logger.debug(
        "Comparing commit {} against parent index {} "
        "(parent OID: {}, parent tree: {}, child tree: {})",
        plan.commit_oid,
        plan.parent_index,
        plan.parent_oid,
        plan.parent_tree_oid,
        plan.tree_oid,
    )
    try:
        base_tree = plan.parent_tree_oid
        if plan.parent_oid is not None and base_tree is None:
            logger.debug(
                "Parent tree is not in the database; resolving {} in Git",
                plan.parent_oid,
            )
            base_tree = _resolve_tree(git, f"{plan.parent_oid}^{{tree}}")
            if base_tree is None:
                logger.debug(
                    "Comparison unavailable: cannot resolve parent tree for {}",
                    plan.parent_oid,
                )
                return "unavailable"

        if base_tree == plan.tree_oid:
            logger.debug(
                "Comparison complete without git diff-tree: both trees are {}",
                base_tree,
            )
            return "complete"

        child_tree = _resolve_tree(git, f"{plan.tree_oid}^{{tree}}")
        if child_tree is None:
            logger.debug(
                "Comparison unavailable: cannot resolve child tree {}", plan.tree_oid
            )
            return "unavailable"

        if base_tree is None:
            if _resolve_tree(git, f"{plan.commit_oid}^{{commit}}") is None:
                logger.debug(
                    "Comparison unavailable: cannot resolve root commit {}",
                    plan.commit_oid,
                )
                return "unavailable"
            revisions = ("--root", plan.commit_oid)
        else:
            if _resolve_tree(git, f"{base_tree}^{{tree}}") is None:
                logger.debug(
                    "Comparison unavailable: cannot resolve baseline tree {}", base_tree
                )
                return "unavailable"
            revisions = (base_tree, child_tree)

        logger.debug("Running git diff-tree with comparison arguments {}", revisions)
        git.diff_tree(
            "-r",
            "--raw",
            "--no-commit-id",
            "--no-renames",
            "--no-ext-diff",
            "--ignore-submodules=none",
            *revisions,
            "--",
            stdout_as_string=False,
        )
        logger.debug(
            "Comparison complete for {extra[commit_oid]} (parent {extra[parent_index]})"
        )
        return "complete"
    except GitCommandError as exc:
        logger.warning(
            "Diff failed for {} (parent {}): {}",
            plan.commit_oid,
            plan.parent_index,
            exc,
        )
        return "failed"


def diffs(args: Namespace) -> None:
    """Populate the commit_diffs table of the database at args.input."""
    db = RelationalDB(db_path=Path(args.input))
    logger.debug("Loading Prime database {}", db.db_path)
    db.load()

    config = db.get_prime_config_table()
    if config is None:
        raise LookupError("No prime_config row found")

    logger.debug(
        "Processing diffs from {} into {} with profile {}",
        config.repo_path,
        db.db_path,
        _DIFF_PROFILE,
    )

    counts = dict.fromkeys(("complete", "unavailable", "failed"), 0)
    with config.get_repo() as repo:
        object_format = repo.git.rev_parse("--show-object-format")
        logger.debug(
            "Repository object format: {}; configured format: {}",
            object_format,
            config.object_format,
        )
        if object_format != config.object_format:
            raise ValueError("Repository object format differs from Prime config")

        with repo.git.custom_environment(GIT_NO_REPLACE_OBJECTS="1"):
            for page_number, plans in enumerate(db.iter_diff_plan_pages(), start=1):
                logger.debug(
                    "Processing diff page {}: {} comparisons", page_number, len(plans)
                )
                rows: list[CommitDiffRow] = []

                for plan in plans:
                    status = compare(repo, plan)
                    counts[status] += 1
                    rows.append(
                        CommitDiffRow(
                            commit_oid=plan.commit_oid,
                            parent_index=plan.parent_index,
                            baseline_kind="empty_tree"
                            if plan.parent_index is None
                            else "parent",
                            diff_profile=_DIFF_PROFILE,
                            status=status,
                        )
                    )

                logger.debug(
                    "Writing {} comparison rows for page {}", len(rows), page_number
                )
                db.write_commit_diffs(rows=rows)
                logger.debug("Finished writing diff page {}", page_number)

    logger.info(
        "Diffs in {}: {} complete, {} unavailable, {} failed",
        db.db_path,
        counts["complete"],
        counts["unavailable"],
        counts["failed"],
    )
