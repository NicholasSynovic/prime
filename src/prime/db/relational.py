from collections.abc import Iterable, Iterator, Sequence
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
from sqlalchemy.engine import Connection, CursorResult, RowMapping

from prime.db import (
    CommitDiffRow,
    CommitNoteRow,
    CommitParentsRow,
    CommitRow,
    CommitRowImport,
    DiffPlan,
    MailmapRuleRow,
    PrimeConfigTable,
    ReflogRow,
    RefRow,
    TrailerRow,
)

_CAPTURE_SCOPE = "configured-context:refs+HEAD"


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
                "ordinal >= 0",
                name="ck_commit_trailers_positive_ordinal",
            ),
        )

        # signatures: Table = Table(
        #     "signature_checks",
        #     self.metadata,
        #     Column("check_id", Integer, primary_key=True),
        #     Column(
        #         "commit_oid",
        #         Text,
        #         ForeignKey("commits.commit_oid"),
        #         nullable=False,
        #     ),
        #     Column("checked_at_epoch", Integer, nullable=False),
        #     Column("verifier_context", Text, nullable=False),
        #     Column("status", Text, nullable=False),
        #     Column("trust_level", Text),
        #     Column("signer_name", Text),
        #     Column("key_id", Text),
        #     Column("fingerprint", Text),
        #     Column("primary_fingerprint", Text),
        #     Column("verification_output", LargeBinary),
        #     CheckConstraint(
        #         "status IN ('G', 'B', 'U', 'X', 'Y', 'R', 'E', 'N')",
        #         name="ck_signature_checks_status",
        #     ),
        # )
        # Index("ix_signature_checks_commit_oid", signatures.c.commit_oid)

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

        Table(
            "mailmap_rules",
            self.metadata,
            Column(
                "snapshot_id",
                Integer,
                ForeignKey("capture_snapshots.snapshot_id"),
                primary_key=True,
            ),
            Column("rule_ordinal", Integer, primary_key=True),
            Column("match_email", Text, nullable=False),
            Column("canonical_email", Text, nullable=False),
            CheckConstraint(
                "rule_ordinal >= 0",
                name="ck_mailmap_rules_nonnegative_ordinal",
            ),
        )

    def _reflect_table(self, table_name: str) -> Table:
        return Table(
            table_name,
            self.metadata,
            autoload_with=self.engine,
        )

    def _iter_commit_pages(
        self,
        *,
        columns: tuple[str, ...] | None,
        batch_size: int,
    ) -> Iterator[list[RowMapping]]:
        """Read bounded pages using the last commit OID as the cursor."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")

        if columns is not None:
            if not columns:
                raise ValueError("columns must contain at least one column name")
            if len(set(columns)) != len(columns):
                raise ValueError("columns must not contain duplicate names")

        commits: Table = self._reflect_table(table_name="commits")
        oid_column: Column[str] = commits.c.commit_oid

        if columns is None:
            statement = select(commits)
        else:
            unknown: list[str] = [name for name in columns if name not in commits.c]
            if unknown:
                raise ValueError(f"Unknown commits columns: {', '.join(unknown)}")

            selected: list[Column[object]] = [commits.c[name] for name in columns]
            if "commit_oid" not in columns:
                # Fetch the paging key internally without returning it to callers.
                statement = select(*selected, oid_column)
            else:
                statement = select(*selected)

        ordered = statement.order_by(oid_column).limit(batch_size)
        last_oid: str | None = None
        conn: Connection

        while True:
            query = (
                ordered if last_oid is None else ordered.where(oid_column > last_oid)
            )

            with self.engine.connect() as conn:
                page: list[RowMapping] = list(conn.execute(query).mappings().all())

            if not page:
                return

            last_oid = page[-1]["commit_oid"]
            yield page

            if len(page) < batch_size:
                return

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

    def get_commit_oids(self) -> set[str]:
        """Return the OIDs of all stored commits after the schema is loaded."""
        commits: Table = self.metadata.tables["commits"]
        with self.engine.connect() as conn:
            return set(conn.execute(select(commits.c.commit_oid)).scalars())

    def get_commits_table_columns(
        self,
        columns: list[str],
        *,
        batch_size: int = 5_000,
    ) -> Iterator[list[dict[str, object]]]:
        """Yield selected commit columns in ascending commit OID order.

        Each result dictionary contains only the requested columns, in
        the order supplied.

        :param columns: Nonempty list of distinct commit column names.
        :param batch_size: Maximum number of commits per batch.
        :returns: An iterator over nonempty batches of projected rows.
        :raises ValueError: If ``batch_size`` is less than one or the
            column list is empty or contains duplicate or unknown names.
        """
        requested: tuple[str, ...] = tuple(columns)
        for page in self._iter_commit_pages(
            columns=requested,
            batch_size=batch_size,
        ):
            batch: list[dict[str, object]] = [
                {name: row[name] for name in requested} for row in page
            ]
            yield batch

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
        commits: Table = self._reflect_table(table_name="commits")
        parents: Table = self._reflect_table(table_name="commit_parents")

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

    def replace_commit_trailers(
        self,
        *,
        commit_oids: Sequence[str],
        parser_profile: str,
        rows: Sequence[TrailerRow],
    ) -> None:
        """Replace one parser profile's trailers for a batch of commits.

        Delete old rows for the supplied commits even if there are no
        replacement rows. Delete and insert in one transaction, leaving
        other parser profiles unchanged.

        :param commit_oids: Commit OIDs whose trailer rows may be replaced.
        :param parser_profile: Parser profile to replace.
        :param rows: Replacement trailer rows for the batch.
        :raises ValueError: If a replacement row belongs to a commit
            outside the batch or uses a different parser profile.
        """
        allowed_oids: set[str] = set(commit_oids)
        row: TrailerRow

        for row in rows:
            if row.commit_oid not in allowed_oids:
                raise ValueError(
                    f"Trailer row is outside the commit batch: {row.commit_oid!r}"
                )
            if row.parser_profile != parser_profile:
                raise ValueError("Trailer row does not match the parser profile")

        if not commit_oids:
            return

        table: Table = self._reflect_table(table_name="commit_trailers")
        values: list[dict[str, object]] = [asdict(row) for row in rows]
        conn: Connection

        with self.engine.begin() as conn:
            conn.execute(
                table.delete().where(
                    table.c.commit_oid.in_(commit_oids),
                    table.c.parser_profile == parser_profile,
                )
            )
            if values:
                conn.execute(table.insert(), values)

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

    def write_ref_snapshot(
        self,
        *,
        rows: Sequence[RefRow],
        captured_at_epoch: int,
        source: str,
        git_version: str,
        batch_size: int = 500,
    ) -> int:
        """Write one snapshot and its refs atomically; resolve imported commits."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        batch_size = min(batch_size, 500)

        snapshots = self.metadata.tables["capture_snapshots"]
        refs_table = self.metadata.tables["refs"]
        commit_oid = self.metadata.tables["commits"].c.commit_oid

        with self.engine.begin() as conn:
            result = conn.execute(
                snapshots.insert().values(
                    captured_at_epoch=captured_at_epoch,
                    source=source,
                    git_version=git_version,
                    capture_scope=_CAPTURE_SCOPE,
                )
            )
            snapshot_id = int(result.inserted_primary_key[0])

            for start in range(0, len(rows), batch_size):
                batch = rows[start : start + batch_size]
                candidates = [
                    row.peeled_object_oid or row.target_object_oid for row in batch
                ]
                oids = {oid for oid in candidates if oid is not None}
                imported = (
                    set(
                        conn.execute(
                            select(commit_oid).where(commit_oid.in_(oids))
                        ).scalars()
                    )
                    if oids
                    else set()
                )
                conn.execute(
                    refs_table.insert(),
                    [
                        {
                            **asdict(row),
                            "snapshot_id": snapshot_id,
                            "peeled_commit_oid": oid if oid in imported else None,
                        }
                        for row, oid in zip(batch, candidates, strict=True)
                    ],
                )

        return snapshot_id

    def get_notes_ref_tips(self, *, snapshot_id: int) -> dict[str, str]:
        """Return the shared notes refs and their recorded tips."""
        snapshots = self.metadata.tables["capture_snapshots"]
        refs = self.metadata.tables["refs"]

        with self.engine.connect() as conn:
            snapshot = conn.execute(
                select(snapshots.c.source, snapshots.c.capture_scope).where(
                    snapshots.c.snapshot_id == snapshot_id
                )
            ).one_or_none()
            if snapshot is None:
                raise LookupError(f"Unknown capture snapshot {snapshot_id}")
            if not snapshot.capture_scope.startswith("configured-context:refs+HEAD"):
                raise ValueError(f"Snapshot {snapshot_id} is not a refs capture")

            configured_source = conn.execute(
                select(self.metadata.tables["prime_config"].c.repo_path)
            ).scalar_one()
            if snapshot.source != configured_source:
                raise ValueError(
                    f"Snapshot {snapshot_id} was not captured from the configured repository"
                )

            captured = conn.execute(
                select(refs.c.ref_name, refs.c.target_object_oid).where(
                    refs.c.snapshot_id == snapshot_id,
                    refs.c.ref_context == "shared",
                    refs.c.ref_name.like("refs/notes/%"),
                )
            ).all()

        tips: dict[str, str] = {}
        for name, tip in captured:
            if tip is None:
                raise ValueError(f"Snapshot {snapshot_id}: {name} has no captured tip")
            tips[name] = tip
        return tips

    def replace_commit_notes(
        self,
        *,
        snapshot_id: int,
        rows: Sequence[CommitNoteRow],
    ) -> None:
        """Replace one snapshot's notes and resolve imported commits."""
        tips = self.get_notes_ref_tips(snapshot_id=snapshot_id)
        for row in rows:
            if tips.get(row.notes_ref) != row.notes_ref_tip_oid:
                raise ValueError(
                    f"{row.notes_ref}: note tip does not match snapshot {snapshot_id}"
                )

        table = self.metadata.tables["commit_notes"]
        commit_oid = self.metadata.tables["commits"].c.commit_oid

        with self.engine.begin() as conn:
            conn.execute(table.delete().where(table.c.snapshot_id == snapshot_id))

            for start in range(0, len(rows), 500):
                batch = rows[start : start + 500]
                candidates = {row.annotated_object_oid for row in batch}
                imported = set(
                    conn.execute(
                        select(commit_oid).where(commit_oid.in_(candidates))
                    ).scalars()
                )
                conn.execute(
                    table.insert(),
                    [
                        {
                            **asdict(row),
                            "snapshot_id": snapshot_id,
                            "commit_oid": (
                                row.annotated_object_oid
                                if row.annotated_object_oid in imported
                                else None
                            ),
                        }
                        for row in batch
                    ],
                )

    def write_reflog_snapshot(
        self,
        *,
        rows: Sequence[ReflogRow],
        captured_at_epoch: int,
        source: str,
        git_version: str,
        capture_scope: str,
    ) -> int:
        """Insert a reflog snapshot and its entries in one transaction."""
        snapshots = self.metadata.tables["capture_snapshots"]
        entries = self.metadata.tables["reflog_entries"]
        commit_oid = self.metadata.tables["commits"].c.commit_oid

        with self.engine.begin() as conn:
            result = conn.execute(
                snapshots.insert().values(
                    captured_at_epoch=captured_at_epoch,
                    source=source,
                    git_version=git_version,
                    capture_scope=capture_scope,
                )
            )
            snapshot_id = int(result.inserted_primary_key[0])

            for start in range(0, len(rows), 500):
                batch = rows[start : start + 500]
                candidates = {
                    row.new_object_oid
                    for row in batch
                    if row.new_object_oid is not None
                }
                imported = (
                    set(
                        conn.execute(
                            select(commit_oid).where(commit_oid.in_(candidates))
                        ).scalars()
                    )
                    if candidates
                    else set()
                )

                conn.execute(
                    entries.insert(),
                    [
                        {
                            **asdict(row),
                            "snapshot_id": snapshot_id,
                            "new_commit_oid": (
                                row.new_object_oid
                                if row.new_object_oid in imported
                                else None
                            ),
                        }
                        for row in batch
                    ],
                )

        return snapshot_id

    def write_mailmap_snapshot(
        self,
        *,
        rows: Sequence[MailmapRuleRow],
        captured_at_epoch: int,
        source: str,
        git_version: str,
        capture_scope: str,
    ) -> int:
        """Insert a mailmap snapshot and its projected rules atomically."""
        snapshots = self.metadata.tables["capture_snapshots"]
        rules = self.metadata.tables["mailmap_rules"]

        with self.engine.begin() as conn:
            result = conn.execute(
                snapshots.insert().values(
                    captured_at_epoch=captured_at_epoch,
                    source=source,
                    git_version=git_version,
                    capture_scope=capture_scope,
                )
            )
            snapshot_id = int(result.inserted_primary_key[0])

            if rows:
                conn.execute(
                    rules.insert(),
                    [{"snapshot_id": snapshot_id, **asdict(row)} for row in rows],
                )

        return snapshot_id

    def iter_diff_plan_pages(self) -> Iterator[list[DiffPlan]]:
        """Plan comparisons from imported commits and ordered parent edges."""
        commits = self.metadata.tables["commits"]
        edges = self.metadata.tables["commit_parents"]
        parent = commits.alias("parent")
        for page in self._iter_commit_pages(
            columns=("commit_oid", "tree_oid", "raw_commit"), batch_size=500
        ):
            grouped = {row["commit_oid"]: [] for row in page}
            statement = (
                select(
                    edges.c.commit_oid,
                    edges.c.parent_index,
                    edges.c.parent_commit_oid,
                    parent.c.tree_oid,
                )
                .select_from(
                    edges.outerjoin(
                        parent, edges.c.parent_commit_oid == parent.c.commit_oid
                    )
                )
                .where(edges.c.commit_oid.in_(list(grouped)))
                .order_by(edges.c.commit_oid, edges.c.parent_index)
            )
            with self.engine.connect() as conn:
                for oid, index, parent_oid, parent_tree in conn.execute(statement):
                    grouped[oid].append((index, parent_oid, parent_tree))

            plans = []
            for row in page:
                oid, tree = row["commit_oid"], row["tree_oid"]
                header, separator, _ = row["raw_commit"].partition(b"\n\n")
                if not separator:
                    raise ValueError(f"{oid}: malformed stored commit header")
                expected = [
                    line[7:].decode("ascii")
                    for line in header.split(b"\n")
                    if line.startswith(b"parent ")
                ]
                actual = grouped[oid]
                if [(i, p) for i, p, _ in actual] != list(enumerate(expected, 1)):
                    raise ValueError(
                        f"{oid}: stored parent edges do not match raw_commit"
                    )
                if actual:
                    plans.extend(DiffPlan(oid, tree, i, p, t) for i, p, t in actual)
                else:
                    plans.append(DiffPlan(oid, tree, None, None, None))
            yield plans

    def write_commit_diffs(self, *, rows: Sequence[CommitDiffRow]) -> None:
        """Insert or refresh outcomes, preserving existing diff IDs."""
        table = self.metadata.tables["commit_diffs"]
        with self.engine.begin() as conn:
            for root in (False, True):
                values = [
                    asdict(row) for row in rows if (row.parent_index is None) == root
                ]
                if not values:
                    continue
                keys = [table.c.commit_oid]
                if not root:
                    keys.append(table.c.parent_index)
                keys.append(table.c.diff_profile)
                predicate = (
                    table.c.parent_index.is_(None)
                    if root
                    else table.c.parent_index.is_not(None)
                )
                statement = sqlite_insert(table)
                statement = statement.on_conflict_do_update(
                    index_elements=keys,
                    index_where=predicate,
                    set_={"status": statement.excluded.status},
                )
                conn.execute(statement, values)
