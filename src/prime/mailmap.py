"""Capture the email-only projection of a worktree's .mailmap file."""

import re
from argparse import Namespace
from pathlib import Path
from time import time

from loguru import logger

from prime.db import MailmapRuleRow
from prime.db.relational import RelationalDB

_CAPTURE_SCOPE = "configured-worktree:mailmap-email-projection-v1"
_RULE = re.compile(
    r"(?P<canonical_name>[^<>]*)"
    r"<(?P<canonical_email>[^<>\s]+)>"
    r"(?:[ \t]*(?P<match_name>[^<>]*)"
    r"<(?P<match_email>[^<>\s]+)>)?"
)
_NAME_ONLY_RULE = re.compile(r"(?P<name>[^<>]+)<(?P<address>[^<>]+)>")


def parse_mailmap(text: str) -> tuple[list[MailmapRuleRow], int, int]:
    """Return projected rules, omitted rules, and dropped canonical names."""
    rows: list[MailmapRuleRow] = []
    omitted = 0
    dropped_names = 0

    for ordinal, raw in enumerate(text.split("\n")):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue

        name_only = _NAME_ONLY_RULE.fullmatch(line)
        if (
            name_only is not None
            and name_only["name"].strip()
            and name_only["address"].strip()
        ):
            omitted += 1
            continue

        rule = _RULE.fullmatch(line)
        if rule is None:
            # Git reads at most two identities. Accept additional
            # bracketed addresses without treating them as mappings.
            tail = re.search(r"(?:[ \t]+<[^<>\s]+>)+$", line)
            if tail is not None:
                for address in re.finditer(r"<[^<>\s]+>", line):
                    end = address.end()
                    suffix = line[end:]
                    if not re.fullmatch(r"(?:[ \t]+<[^<>\s]+>)+", suffix):
                        continue
                    candidate = _RULE.fullmatch(line[:end])
                    if candidate is not None and candidate["match_email"] is not None:
                        rule = candidate
                        logger.warning(
                            ".mailmap line {}: ignored trailing address fields",
                            ordinal + 1,
                        )
                        break

        if rule is None:
            raise ValueError(f".mailmap line {ordinal + 1}: malformed rule")

        match_email = rule["match_email"]
        canonical_name = rule["canonical_name"].strip()
        match_name = (rule["match_name"] or "").strip()

        if match_email is None:
            if not canonical_name:
                raise ValueError(f".mailmap line {ordinal + 1}: missing name")
            omitted += 1
            continue

        if match_name:
            omitted += 1
            continue

        if canonical_name:
            dropped_names += 1

        rows.append(
            MailmapRuleRow(
                rule_ordinal=ordinal,
                match_email=match_email,
                canonical_email=rule["canonical_email"],
            )
        )

    return rows, omitted, dropped_names


def mailmap(args: Namespace) -> None:
    """Capture the configured worktree's .mailmap in a new snapshot."""
    db = RelationalDB(db_path=Path(args.input))
    db.load()

    config = db.get_prime_config_table()
    if config is None:
        raise LookupError("No prime_config row found")

    with config.get_repo() as repo:
        if repo.working_tree_dir is None:
            raise ValueError("Mailmap capture requires a repository worktree")

        path = Path(repo.working_tree_dir) / ".mailmap"
        git_version = repo.git.version()
        captured_at_epoch = int(time())

        logger.debug("Reading mailmap from {}", path)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            logger.debug("No .mailmap present at {}", path)
            text = ""

    rows, omitted, dropped_names = parse_mailmap(text)

    if omitted or dropped_names:
        logger.warning(
            "Mailmap email projection omitted {} rules and dropped "
            "canonical names from {} stored rules",
            omitted,
            dropped_names,
        )

    snapshot_id = db.write_mailmap_snapshot(
        rows=rows,
        captured_at_epoch=captured_at_epoch,
        source=str(path),
        git_version=git_version,
        capture_scope=_CAPTURE_SCOPE,
    )
    logger.info(
        "Captured {} mailmap email rules in snapshot {} in {}",
        len(rows),
        snapshot_id,
        db.db_path,
    )
