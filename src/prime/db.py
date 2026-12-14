from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from itertools import islice
from pathlib import Path

import git
from git import Repo
from loguru import logger
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Engine,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    create_engine,
    event,
    false,
    select,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import NoSuchTableError  # Add at module scope.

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
    """
    Individual rows of the commits table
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


@dataclass(frozen=True)
class CommitImport:
    """Carry a parsed commit and its direct parents in Git header order.

    :param row: Metadata and original payload for the commit.
    :param parent_oids: Direct parent OIDs, including parents outside the
        imported history. An empty tuple identifies a root commit.
    """

    row: CommitRow
    parent_oids: tuple[str, ...]


class DB:
    """
    Database to store prime information
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path: Path = db_path.absolute()
        self.engine: Engine = create_engine(f"sqlite:///{self.db_path}")

        @event.listens_for(self.engine, "connect")
        def _enable_foreign_keys(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys = ON")
            finally:
                cursor.close()

        self.metadata: MetaData = MetaData()

    def _define_commit_related_tables(self) -> None:
        """Define the relations for commit ancestry, analysis, and capture."""
        metadata = self.metadata

        parents = Table(
            "commit_parents",
            metadata,
            Column(
                "commit_oid",
                Text,
                ForeignKey("commits.commit_oid"),
                primary_key=True,
            ),
            Column("parent_index", Integer, primary_key=True),
            # Deliberately not a foreign key: the parent may not be imported.
            Column("parent_commit_oid", Text, nullable=False),
            CheckConstraint(
                "parent_index >= 1",
                name="ck_commit_parents_positive_index",
            ),
        )
        Index("ix_commit_parents_parent_oid", parents.c.parent_commit_oid)

        diffs = Table(
            "commit_diffs",
            metadata,
            Column("diff_id", Integer, primary_key=True),
            Column(
                "commit_oid",
                Text,
                ForeignKey("commits.commit_oid"),
                nullable=False,
            ),
            Column("parent_index", Integer),
            Column("baseline_kind", Text, nullable=False),
            Column("diff_profile", Text, nullable=False),
            Column("status", Text, nullable=False),
            ForeignKeyConstraint(
                ["commit_oid", "parent_index"],
                ["commit_parents.commit_oid", "commit_parents.parent_index"],
                name="fk_commit_diffs_parent_edge",
            ),
            CheckConstraint(
                "(baseline_kind = 'parent' AND parent_index IS NOT NULL) OR "
                "(baseline_kind = 'empty_tree' AND parent_index IS NULL)",
                name="ck_commit_diffs_baseline",
            ),
            CheckConstraint(
                "status IN ('complete', 'unavailable', 'failed')",
                name="ck_commit_diffs_status",
            ),
        )
        Index(
            "uq_commit_diffs_parent_profile",
            diffs.c.commit_oid,
            diffs.c.parent_index,
            diffs.c.diff_profile,
            unique=True,
            sqlite_where=diffs.c.parent_index.is_not(None),
        )
        Index(
            "uq_commit_diffs_root_profile",
            diffs.c.commit_oid,
            diffs.c.diff_profile,
            unique=True,
            sqlite_where=diffs.c.parent_index.is_(None),
        )

        Table(
            "commit_trailers",
            metadata,
            Column(
                "commit_oid",
                Text,
                ForeignKey("commits.commit_oid"),
                primary_key=True,
            ),
            Column("parser_profile", Text, primary_key=True),
            Column("ordinal", Integer, primary_key=True),
            Column("trailer_key", Text, nullable=False),
            Column("trailer_value", Text, nullable=False),
            CheckConstraint(
                "ordinal >= 1",
                name="ck_commit_trailers_positive_ordinal",
            ),
        )

        signatures = Table(
            "signature_checks",
            metadata,
            Column("check_id", Integer, primary_key=True),
            Column(
                "commit_oid",
                Text,
                ForeignKey("commits.commit_oid"),
                nullable=False,
            ),
            Column("checked_at_epoch", Integer, nullable=False),
            Column("verifier_context", Text, nullable=False),
            Column("status", Text, nullable=False),
            Column("trust_level", Text),
            Column("signer_name", Text),
            Column("key_id", Text),
            Column("fingerprint", Text),
            Column("primary_fingerprint", Text),
            Column("verification_output", LargeBinary),
            CheckConstraint(
                "status IN ('G', 'B', 'U', 'X', 'Y', 'R', 'E', 'N')",
                name="ck_signature_checks_status",
            ),
        )
        Index("ix_signature_checks_commit_oid", signatures.c.commit_oid)

        Table(
            "capture_snapshots",
            metadata,
            Column("snapshot_id", Integer, primary_key=True),
            Column("captured_at_epoch", Integer, nullable=False),
            Column("source", Text),
            Column("git_version", Text, nullable=False),
            Column("capture_scope", Text, nullable=False),
        )

        refs = Table(
            "refs",
            metadata,
            Column(
                "snapshot_id",
                Integer,
                ForeignKey("capture_snapshots.snapshot_id"),
                primary_key=True,
            ),
            Column("ref_context", Text, primary_key=True),
            Column("ref_name", Text, primary_key=True),
            Column("target_object_oid", Text),
            Column("symbolic_target", Text),
            Column("peeled_object_oid", Text),
            Column("peeled_commit_oid", Text, ForeignKey("commits.commit_oid")),
            CheckConstraint(
                "target_object_oid IS NOT NULL OR symbolic_target IS NOT NULL",
                name="ck_refs_has_target",
            ),
            CheckConstraint(
                "peeled_commit_oid IS NULL OR "
                "peeled_commit_oid IS COALESCE(peeled_object_oid, target_object_oid)",
                name="ck_refs_resolution_matches_target",
            ),
        )
        Index("ix_refs_peeled_commit_oid", refs.c.peeled_commit_oid)

        notes = Table(
            "commit_notes",
            metadata,
            Column(
                "snapshot_id",
                Integer,
                ForeignKey("capture_snapshots.snapshot_id"),
                primary_key=True,
            ),
            Column("notes_ref", Text, primary_key=True),
            Column("annotated_object_oid", Text, primary_key=True),
            Column("notes_ref_tip_oid", Text, nullable=False),
            Column("note_blob_oid", Text, nullable=False),
            Column("note_content", LargeBinary, nullable=False),
            Column("commit_oid", Text, ForeignKey("commits.commit_oid")),
            CheckConstraint(
                "commit_oid IS NULL OR commit_oid = annotated_object_oid",
                name="ck_commit_notes_resolution_matches_target",
            ),
        )
        Index("ix_commit_notes_commit_oid", notes.c.commit_oid)

        reflogs = Table(
            "reflog_entries",
            metadata,
            Column(
                "snapshot_id",
                Integer,
                ForeignKey("capture_snapshots.snapshot_id"),
                primary_key=True,
            ),
            Column("ref_context", Text, primary_key=True),
            Column("ref_name", Text, primary_key=True),
            Column("ordinal", Integer, primary_key=True),
            Column("old_object_oid", Text),
            Column("new_object_oid", Text),
            Column("new_commit_oid", Text, ForeignKey("commits.commit_oid")),
            Column("actor_name", Text),
            Column("actor_email", Text),
            Column("event_epoch", Integer),
            Column("event_tz_offset", Text),
            Column("message", Text),
            Column("raw_entry", LargeBinary),
            CheckConstraint(
                "ordinal >= 0",
                name="ck_reflog_entries_nonnegative_ordinal",
            ),
            CheckConstraint(
                "new_commit_oid IS NULL OR new_commit_oid IS new_object_oid",
                name="ck_reflog_entries_resolution_matches_target",
            ),
        )
        Index("ix_reflog_entries_new_commit_oid", reflogs.c.new_commit_oid)

    def create_tables(self) -> None:
        # Prime config table
        _: Table = Table(
            "prime_config",
            self.metadata,
            Column("id", Integer, primary_key=True, nullable=False),
            Column("repo_path", Text, nullable=False),
            Column(
                "enable_optimizations",
                Boolean(create_constraint=True),
                nullable=False,
                server_default=false(),
            ),
            Column("object_format", Text, nullable=False),
            Column("gitpython_version", Text, nullable=False),
            Column("prime_version", Text, nullable=False),
            CheckConstraint("id = 1", name="ck_prime_config_singleton"),
            CheckConstraint(
                "object_format IN ('sha1', 'sha256')",
                name="ck_prime_config_object_format",
            ),
        )

        # Prime commits table
        _: Table = Table(
            "commits",
            self.metadata,
            Column("commit_oid", Text, primary_key=True, nullable=False),
            Column("tree_oid", Text, nullable=False),
            Column("author_name", Text, nullable=False),
            Column("author_email", Text, nullable=False),
            Column("author_epoch", Integer, nullable=False),
            Column("author_tz_offset", Text, nullable=False),
            Column("committer_name", Text, nullable=False),
            Column("committer_email", Text, nullable=False),
            Column("committer_epoch", Integer, nullable=False),
            Column("committer_tz_offset", Text, nullable=False),
            Column("message_encoding", Text, nullable=True),
            Column("message_text", Text, nullable=False),
            Column("raw_commit", LargeBinary, nullable=False),
        )

        self._define_commit_related_tables()

        logger.debug("Ensuring Prime tables exist in {}", self.db_path)
        self.metadata.create_all(bind=self.engine)
        logger.debug("Prime schema creation check completed for {}", self.db_path)

    def get_prime_config(self) -> PrimeConfigTable:
        """Read the repository configuration from an existing database."""
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Database file not found: {self.db_path}")
        logger.debug("Reading Prime configuration from {}", self.db_path)

        with self.engine.connect() as conn:
            table = Table("prime_config", MetaData(), autoload_with=conn)
            required = {
                "id",
                "repo_path",
                "enable_optimizations",
                "object_format",
                "gitpython_version",
                "prime_version",
            }
            missing = required.difference(table.c.keys())
            if missing:
                raise RuntimeError(
                    "prime_config requires a schema migration; "
                    f"missing columns: {', '.join(sorted(missing))}"
                )

            row = (
                conn.execute(select(table).where(table.c.id == 1))
                .mappings()
                .one_or_none()
            )

        if row is None:
            raise LookupError(f"No prime_config row in {self.db_path}")
        logger.debug(
            "Read Prime configuration from {} (object format: {})",
            self.db_path,
            row["object_format"],
        )

        return PrimeConfigTable(
            repo_path=Path(row["repo_path"]),
            enable_optimizations=row["enable_optimizations"],
            object_format=row["object_format"],
            gitpython_version=row["gitpython_version"],
            prime_version=row["prime_version"],
        )

    def get_commits(self, *, batch_size: int = 5_000) -> Iterator[list[CommitRow]]:
        """Yield stored commits in batches ordered by commit object ID.

        Read only from the existing database. Release the database connection
        before yielding each batch so the caller can write derived rows between
        batches. The final batch may contain fewer than ``batch_size`` rows.
        An empty table yields no batches.

        Validation and database access begin when iteration starts. Batches do
        not share a single read snapshot; avoid changing the ``commits`` table
        during iteration if you need a stable scan.

        :param batch_size: Maximum number of commits to yield per batch.
        :yields: A nonempty list of stored commit rows, including raw payloads.
        :raises ValueError: If ``batch_size`` is less than one.
        :raises FileNotFoundError: If the database file does not exist.
        :raises RuntimeError: If the database has no ``commits`` table.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Database file not found: {self.db_path}")

        try:
            with self.engine.connect() as conn:
                commits = Table("commits", MetaData(), autoload_with=conn)
        except NoSuchTableError as exc:
            raise RuntimeError(
                f"{self.db_path} is missing the commits table; "
                "check the database path and whether the schema needs a migration"
            ) from exc

        base_query = select(commits).order_by(commits.c.commit_oid).limit(batch_size)
        last_oid: str | None = None
        batch_number = 0

        logger.debug(
            "Reading commits from {} (batch size: {})",
            self.db_path,
            batch_size,
        )

        while True:
            query = base_query
            if last_oid is not None:
                query = query.where(commits.c.commit_oid > last_oid)

            with self.engine.connect() as conn:
                batch = [CommitRow(**row) for row in conn.execute(query).mappings()]

            if not batch:
                return

            last_oid = batch[-1].commit_oid
            is_final_batch = len(batch) < batch_size
            batch_number += 1
            logger.debug(
                "Read commit batch {} from {}: {} rows",
                batch_number,
                self.db_path,
                len(batch),
            )
            yield batch

            if is_final_batch:
                return

    def write_prime_config(self, data: PrimeConfigTable) -> None:
        """Insert the configuration without replacing an existing row."""
        if not data.repo_path.is_absolute():
            raise ValueError("repo_path must be the absolute common Git directory")

        table = self.metadata.tables["prime_config"]
        row = asdict(data)
        row["id"] = 1
        row["repo_path"] = str(data.repo_path)

        with self.engine.begin() as conn:
            conn.execute(table.insert(), row)

        logger.debug("Saved Prime configuration in {}", self.db_path)

    def write_commits(
        self,
        rows: Iterable[CommitImport],
        *,
        batch_size: int = 5_000,
    ) -> int:
        """Persist commits and their ordered parent edges in batches.

        Each batch is atomic. Reimporting an existing commit verifies its stored
        payload before backfilling missing parent edges. An error rolls back the
        current batch, not earlier committed batches.

        :param rows: Parsed commits and their direct parent OIDs.
        :param batch_size: Maximum number of commits per transaction.
        :returns: The number of commits processed, including existing commits.
        :raises ValueError: If ``batch_size`` is less than one.
        :raises FileNotFoundError: If the database file does not exist.
        :raises RuntimeError: If a stored payload or parent edge conflicts with
            the imported commit.
        """
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Database file not found: {self.db_path}")

        # Inside write_commits(), after the existing checks:
        metadata = MetaData()
        try:
            commits = Table("commits", metadata, autoload_with=self.engine)
            parents = Table("commit_parents", metadata, autoload_with=self.engine)
        except NoSuchTableError as exc:
            raise RuntimeError(
                f"{self.db_path} is missing a required table ({exc}); "
                "check the database path and whether the schema needs a migration"
            ) from exc

        insert_commit = sqlite_insert(commits).on_conflict_do_nothing(
            index_elements=[commits.c.commit_oid],
        )
        insert_parent = sqlite_insert(parents).on_conflict_do_nothing(
            index_elements=[parents.c.commit_oid, parents.c.parent_index],
        )

        source = iter(rows)
        processed = 0
        batch_number = 0
        logger.debug(
            "Starting commit writes to {} (batch size: {})",
            self.db_path,
            batch_size,
        )

        while batch := list(islice(source, batch_size)):
            batch_number += 1
            with self.engine.begin() as conn:
                for item in batch:
                    oid = item.row.commit_oid
                    result = conn.execute(insert_commit, asdict(item.row))

                    if result.rowcount == 0:
                        stored_payload = conn.execute(
                            select(commits.c.raw_commit).where(
                                commits.c.commit_oid == oid
                            )
                        ).scalar_one()
                        if stored_payload != item.row.raw_commit:
                            raise RuntimeError(f"{oid}: stored commit payload differs")

                    expected = dict(enumerate(item.parent_oids, start=1))
                    if expected:
                        conn.execute(
                            insert_parent,
                            [
                                {
                                    "commit_oid": oid,
                                    "parent_index": index,
                                    "parent_commit_oid": parent_oid,
                                }
                                for index, parent_oid in expected.items()
                            ],
                        )

                    stored = dict(
                        conn.execute(
                            select(
                                parents.c.parent_index, parents.c.parent_commit_oid
                            ).where(parents.c.commit_oid == oid)
                        )
                        .tuples()
                        .all()
                    )
                    if stored != expected:
                        raise RuntimeError(f"{oid}: stored parent edges differ")

            processed += len(batch)
            logger.debug(
                "Committed batch {} to {}: {} commits processed ({} total)",
                batch_number,
                self.db_path,
                len(batch),
                processed,
            )

        return processed
