from collections.abc import Iterable, Iterator
from dataclasses import asdict
from itertools import chain, islice
from pathlib import Path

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
from sqlalchemy.dialects.sqlite import Insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, CursorResult

from prime.db import CommitParentsRow, CommitRow, CommitRowImport, PrimeConfigTable


class RelationalDB:
    """Manage the SQLite database that stores Prime configuration and Git data.

    The schema stores commits and their parent relationships, diff records,
    trailers, and signature checks. Capture snapshots group refs, notes, and
    reflog entries.

    Construction configures the database connection but does not create tables.
    Call :py:meth:`create_tables` to initialize the schema or :py:meth:`load`
    to ensure the tables exist in an existing database file.
    """

    def __init__(self, db_path: Path) -> None:
        """Configure the SQLite engine and initialize empty schema metadata.

        Store the database path as an absolute path and enable foreign-key
        enforcement on each new database connection.

        :param db_path: Path to the SQLite database file.
        """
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

    def _define_prime_config_table(self) -> None:
        """Register the ``prime_config`` table in the schema metadata.

        The primary key and its check constraint permit at most one row, with
        ``id = 0``. The table accepts ``sha1`` and ``sha256`` as object formats
        and defaults ``enable_optimizations`` to false when omitted on insert.

        This method defines the table without creating it in the database.
        """
        Table(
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
            CheckConstraint("id = 0", name="ck_prime_config_singleton"),
            CheckConstraint(
                "object_format IN ('sha1', 'sha256')",
                name="ck_prime_config_object_format",
            ),
        )

    def _define_commit_tables(self) -> None:
        """Register the commit and capture tables in the schema metadata.

        Parent edges use one-based positions. A parent object ID can be recorded
        even if the parent commit has not been imported. Diff records compare a
        commit against a recorded parent edge or an empty tree, with at most one
        record per commit, baseline, and diff profile.

        Trailer ordinals are one-based within each commit and parser profile.
        Signature checks are stored as separate records associated with a commit.

        Capture snapshots group refs, notes, and reflog entries. These records
        can carry object IDs without a corresponding row in ``commits``.
        When a resolved commit ID is supplied, it must reference a stored commit
        and match the corresponding object ID. Reflog ordinals are nonnegative.

        This method defines tables, constraints, and indexes without creating
        them in the database.
        """
        Table(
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

        parents: Table = Table(
            "commit_parents",
            self.metadata,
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

        diffs: Table = Table(
            "commit_diffs",
            self.metadata,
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
            self.metadata,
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

        signatures: Table = Table(
            "signature_checks",
            self.metadata,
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

        _: Table = Table(
            "capture_snapshots",
            self.metadata,
            Column("snapshot_id", Integer, primary_key=True),
            Column("captured_at_epoch", Integer, nullable=False),
            Column("source", Text),
            Column("git_version", Text, nullable=False),
            Column("capture_scope", Text, nullable=False),
        )

        refs: Table = Table(
            "refs",
            self.metadata,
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

        notes: Table = Table(
            "commit_notes",
            self.metadata,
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

        reflogs: Table = Table(
            "reflog_entries",
            self.metadata,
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

    def _reflect_commit_write_tables(self) -> tuple[Table, Table]:
        """Load the commit and parent table definitions from the database."""
        commits: Table = Table(
            "commits",
            self.metadata,
            autoload_with=self.engine,
        )
        parents: Table = Table(
            "commit_parents",
            self.metadata,
            autoload_with=self.engine,
        )

        return commits, parents

    def create_tables(self) -> None:
        """Register the Prime schema and create any missing tables.

        Existing tables are left in place. This method does not migrate or
        validate their schema.
        """
        logger.debug("Ensuring prime tables exist in {}", self.db_path)

        self._define_prime_config_table()
        self._define_commit_tables()

        self.metadata.create_all(bind=self.engine)

        logger.debug(
            "prime schema creation check completed for {}",
            self.db_path,
        )

    def load(self) -> None:
        """Ensure the Prime tables exist in an existing database file.

        Create any missing tables without loading rows or migrating existing
        tables.

        :raises FileNotFoundError: If the configured database path does not
            point to a file.
        """
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Database file not found: {self.db_path}")
        self.create_tables()

    def get_prime_config_table(self) -> PrimeConfigTable | None:
        """Read the saved prime configuration.

        :returns: The saved configuration, or ``None`` if no row exists.
        :raises sqlalchemy.exc.MultipleResultsFound: If more than one row exists.
        """
        # Get table to read from
        table: Table = self.metadata.tables["prime_config"]

        # Read data from the database
        with self.engine.connect() as conn:
            row = conn.execute(table.select()).mappings().one_or_none()

        if row is None:
            logger.debug("No prime configuration found in {}", self.db_path)
            return None

        # Convert the row to a dataclass, restoring repo_path as a Path
        data = dict(row)
        data["repo_path"] = Path(data["repo_path"])
        config = PrimeConfigTable(**data)

        logger.debug("Loaded prime configuration from {}", self.db_path)
        return config

    def write_prime_config_table(self, data: PrimeConfigTable) -> None:
        """Insert a configuration row into the ``prime_config`` table.

        Store ``data.repo_path`` as an absolute path string without modifying
        the supplied configuration. This method inserts a new row; it does not
        update an existing row.

        :param data: Prime configuration to persist.
        """
        # Get table to write to
        table: Table = self.metadata.tables["prime_config"]

        # Convert dataclass to dict[str, str | int]
        row: dict[str, str | int] = asdict(data)
        row["repo_path"] = str(data.repo_path.absolute())

        # Write data to the database
        with self.engine.begin() as conn:
            conn.execute(table.insert(), row)

        logger.debug("Saved prime configuration in {}", self.db_path)

    def write_commits(
        self,
        rows: Iterable[CommitRowImport],
        *,
        batch_size: int = 5_000,
    ) -> int:
        """Persist commits and their ordered parent edges in batches.

        Reimporting an existing commit verifies its raw payload before
        backfilling missing parent edges. An error rolls back the current
        batch without undoing earlier committed batches.

        :param rows: Parsed commits and their direct parent OIDs.
        :param batch_size: Maximum number of commits per transaction.
        :returns: The number of commits processed, including existing commits.
        :raises ValueError: If ``batch_size`` is less than one.
        :raises FileNotFoundError: If the database file does not exist.
        :raises RuntimeError: If a required table is missing or stored data
            conflicts with an imported commit.
        """
        # Make sure that batch size is at least 1
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        # Counters for debugging purposes
        batch_number: int = 0
        processed_rows: int = 0

        # Reflect the current state of the commits and parents table
        commits: Table
        parents: Table
        commits, parents = self._reflect_commit_write_tables()

        # Build Insert ojects to simplify writing to the table
        insert_commit: Insert = sqlite_insert(commits).on_conflict_do_nothing(
            index_elements=[commits.c.commit_oid],
        )
        insert_parent: Insert = sqlite_insert(parents).on_conflict_do_nothing(
            index_elements=[parents.c.commit_oid, parents.c.parent_index],
        )

        # Get the iterator for importing commit rows
        source: Iterator[CommitRowImport] = iter(rows)
        logger.debug(
            "Starting commit writes to {} (batch size: {})",
            self.db_path,
            batch_size,
        )

        # Iterate until there are no more batches from the source iterator
        commit_row_import: CommitRowImport
        conn: Connection
        while True:
            # Counter specific to each iteration of the while loop
            batch_rows: int = 0

            # Pull x number of commit rows from the source iterator
            batch: Iterator[CommitRowImport] = islice(source, batch_size)
            first: CommitRowImport | None = next(batch, None)
            if first is None:
                return processed_rows

            # Write batches to the database. For each row in the batch, insert
            # or verify that it is already in the database, and then add the
            # parent commits
            batch_number += 1
            with self.engine.begin() as conn:
                # `chain` has to be used here because we yield the first row
                for commit_row_import in chain((first,), batch):
                    self._insert_or_verify_commit(
                        conn=conn,
                        commits=commits,
                        insert_commit=insert_commit,
                        item=commit_row_import,
                    )
                    self._reconcile_commit_parents(
                        conn=conn,
                        parents=parents,
                        insert_parent=insert_parent,
                        item=commit_row_import,
                    )
                    batch_rows += 1

            # Keep track of the total processed rows outside of this iteration
            processed_rows += batch_rows
            logger.debug(
                "Committed batch {} to {}: {} commits processed ({} total)",
                batch_number,
                self.db_path,
                batch_rows,
                processed_rows,
            )

    @staticmethod
    def _insert_or_verify_commit(
        conn: Connection,
        commits: Table,
        insert_commit: Insert,
        item: CommitRowImport,
    ) -> None:
        """Insert a commit row or verify its stored raw payload.

        If the insert is skipped, compare the stored ``raw_commit`` bytes
        with the incoming payload. Do not compare other fields or update
        the existing row. The caller manages the transaction.

        :param conn: Connection for the insert and verification query.
        :param commits: Table used to look up the stored payload.
        :param insert_commit: Insert configured to skip conflicts on
            ``commit_oid``.
        :param item: Import record containing the commit row.
        :raises RuntimeError: If the stored raw payload differs.
        """
        row: CommitRow = item.row
        oid: str = row.commit_oid
        values: dict[str, object] = asdict(row)
        result: CursorResult[tuple[object, ...]] = conn.execute(insert_commit, values)

        if result.rowcount == 0:
            stored_payload: bytes = conn.execute(
                select(commits.c.raw_commit).where(commits.c.commit_oid == oid)
            ).scalar_one()
            if stored_payload != row.raw_commit:
                raise RuntimeError(f"{oid}: stored commit payload differs")

    @staticmethod
    def _reconcile_commit_parents(
        conn: Connection,
        parents: Table,
        insert_parent: Insert,
        item: CommitRowImport,
    ) -> None:
        """Backfill missing parent edges and verify the full stored mapping.

        Assign one-based indexes in the order of ``item.parent_oids``.
        Leave existing edges unchanged. If the import has no parents,
        verify that no edges are stored. The caller manages the transaction.

        :param conn: Connection for the inserts and verification query.
        :param parents: Table used to read the stored parent edges.
        :param insert_parent: Insert configured to skip conflicts on
            ``(commit_oid, parent_index)``.
        :param item: Import record containing the commit and its direct parents.
        :raises RuntimeError: If the stored parent mapping differs from the
            expected mapping after backfilling.
        """
        oid: str = item.row.commit_oid
        expected: dict[int, str] = {}
        values: list[dict[str, object]] = []
        index: int
        parent_oid: str

        for index, parent_oid in enumerate(item.parent_oids, start=1):
            edge: CommitParentsRow = CommitParentsRow(
                commit_oid=oid,
                parent_index=index,
                parent_commit_oid=parent_oid,
            )
            expected[edge.parent_index] = edge.parent_commit_oid
            values.append(asdict(edge))

        if values:
            conn.execute(insert_parent, values)

        stored: dict[int, str] = dict(
            conn.execute(
                select(parents.c.parent_index, parents.c.parent_commit_oid).where(
                    parents.c.commit_oid == oid
                )
            )
            .tuples()
            .all()
        )
        if stored != expected:
            raise RuntimeError(f"{oid}: stored parent edges differ")
