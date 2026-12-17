from dataclasses import dataclass, field
from pathlib import Path

import git
from git import Repo

from prime import get_version


@dataclass
class PrimeConfigTable:
    """Store the configuration for the single Git repository tracked by Prime.

    The optimization flag is an observation from initialization, not a live
    check or a guarantee that the commit graph is valid. Use
    :py:meth:`~PrimeConfigTable.get_repo` to reopen the repository and
    verify its storage hash algorithm against the saved value.

    :param repo_path: Absolute path to the common Git directory.
    :param enable_optimizations: Whether initialization found a commit-graph
        file and ``core.commitGraph`` was not explicitly disabled.
    :param object_format: Recorded storage hash algorithm, ``sha1`` or
        ``sha256``.
    :param gitpython_version: GitPython library version, not the Git
        executable version. Defaults to the version of the imported library.
    :param prime_version: Prime distribution version. If omitted, read it
        from the installed distribution metadata when constructing the row.
    """

    repo_path: Path
    enable_optimizations: bool
    object_format: str
    gitpython_version: str = git.__version__
    prime_version: str = field(default_factory=get_version)
    id: int = 0

    @staticmethod
    def read_object_format(repo: Repo) -> str:
        """Read the repository's storage hash algorithm from Git.

        :param repo: Repository whose object format to inspect.
        :returns: ``sha1`` or ``sha256``.
        :raises git.exc.GitCommandError: If Git fails to report the storage
            object format.
        :raises ValueError: If the reported format is not supported.
        """
        object_format: str = repo.git.rev_parse("--show-object-format=storage").strip()
        if object_format not in {"sha1", "sha256"}:
            raise ValueError(f"Unsupported Git object format: {object_format!r}")
        return object_format

    def get_repo(self) -> Repo:
        """Open the configured repository and verify its storage hash algorithm.

        This check verifies the object format only. It does not establish
        that a repository now at the saved path is the original repository.

        :returns: The opened repository with the expected object format.
        :raises git.exc.NoSuchPathError: If the configured path does not exist.
        :raises git.exc.InvalidGitRepositoryError: If the configured path
            cannot be opened as a Git repository.
        :raises git.exc.GitCommandError: If Git fails to report the storage
            object format.
        :raises ValueError: If the reported format is unsupported or differs
            from the saved format.

        >>> from pathlib import Path
        >>> from tempfile import TemporaryDirectory
        >>> from git import Repo
        >>> from prime.db import PrimeConfigTable
        >>> with TemporaryDirectory() as directory:
        ...     with Repo.init(directory) as repo:
        ...         actual = PrimeConfigTable.read_object_format(repo)
        ...         other = "sha256" if actual == "sha1" else "sha1"
        ...         config = PrimeConfigTable(
        ...             repo_path=Path(repo.common_dir).absolute(),
        ...             enable_optimizations=False,
        ...             object_format=other,
        ...             prime_version="0.0.0",
        ...         )
        ...         try:
        ...             with config.get_repo():
        ...                 pass
        ...         except ValueError:
        ...             print("Object format mismatch rejected")
        Object format mismatch rejected
        """
        repo: Repo = Repo(path=self.repo_path)
        actual: str = self.read_object_format(repo)
        if actual != self.object_format:
            raise ValueError(
                f"Git object format mismatch for {self.repo_path}: "
                f"expected {self.object_format!r}, found {actual!r}"
            )
        return repo


@dataclass
class CommitRow:
    """Represent one row in the commits table.

    Author and committer metadata are stored separately. ``message_text``
    holds the commit message as text, while ``raw_commit`` holds the raw
    commit data as bytes.

    :param commit_oid: Object ID of the commit.
    :param tree_oid: Object ID of the commit's root tree.
    :param author_name: Name recorded for the author.
    :param author_email: Email address recorded for the author.
    :param author_epoch: Author timestamp in seconds since the Unix epoch.
    :param author_tz_offset: Author's recorded UTC offset, such as ``+0000``.
    :param committer_name: Name recorded for the committer.
    :param committer_email: Email address recorded for the committer.
    :param committer_epoch: Committer timestamp in seconds since the Unix epoch.
    :param committer_tz_offset: Committer's recorded UTC offset, such as
        ``-0600``.
    :param message_text: Commit message represented as text.
    :param raw_commit: Raw commit data as bytes.
    :param message_encoding: Recorded message encoding, or ``None`` if no
        encoding is recorded.
    """

    commit_oid: str
    tree_oid: str
    author_name: str
    author_email: str
    author_epoch: int
    author_tz_offset: str
    committer_name: str
    committer_email: str
    committer_epoch: int
    committer_tz_offset: str
    message_text: str
    raw_commit: bytes
    message_encoding: str | None = None


@dataclass
class CommitRowImport:
    """Bundle a commit row with its ordered parent object IDs for import.

    The writer assigns one-based parent indexes in tuple order. A parent
    object ID can be recorded even if that parent commit has not been
    imported.

    :param row: Commit data to persist in the ``commits`` table.
    :param parent_oids: Direct parent object IDs in commit order. Use an
        empty tuple for a root commit.
    """

    row: CommitRow
    parent_oids: tuple[str, ...] = ()


@dataclass
class CommitParentsRow:
    commit_oid: str
    parent_index: int
    parent_commit_oid: str


@dataclass
class TrailerRow:
    commit_oid: str
    parser_profile: str
    ordinal: int
    trailer_key: str
    trailer_value: str


@dataclass(frozen=True)
class RefRow:
    ref_context: str
    ref_name: str
    target_object_oid: str | None
    symbolic_target: str | None
    peeled_object_oid: str | None


@dataclass(frozen=True)
class CommitNoteRow:
    notes_ref: str
    annotated_object_oid: str
    notes_ref_tip_oid: str
    note_blob_oid: str
    note_content: bytes


@dataclass(frozen=True)
class ReflogRow:
    ref_context: str
    ref_name: str
    ordinal: int
    old_object_oid: str | None
    new_object_oid: str | None
    actor_name: str | None
    actor_email: str | None
    event_epoch: int | None
    event_tz_offset: str | None
    message: str | None
    raw_entry: bytes


@dataclass(frozen=True)
class MailmapRuleRow:
    rule_ordinal: int
    match_email: str
    canonical_email: str


@dataclass(frozen=True)
class DiffPlan:
    commit_oid: str
    tree_oid: str
    parent_index: int | None
    parent_oid: str | None
    parent_tree_oid: str | None


@dataclass(frozen=True)
class CommitDiffRow:
    commit_oid: str
    parent_index: int | None
    baseline_kind: str
    diff_profile: str
    status: str
