from collections.abc import Iterable
from dataclasses import asdict, dataclass
from itertools import batched
from pathlib import Path
from typing import Any

import git
from git import Repo
from sqlalchemy import (
    Boolean,
    Column,
    Engine,
    Integer,
    LargeBinary,
    MetaData,
    Table,
    Text,
    create_engine,
    false,
    select,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from prime import get_version


@dataclass
class PrimeConfigTable:
    repo_path: Path
    enable_optimizations: bool
    git_version: str = git.__version__
    prime_version: str = get_version()

    def set_repo_path(self, repo: Repo) -> None:
        self.repo_path = Path(repo.common_dir).absolute()

    def get_repo(self) -> Repo:
        return Repo(path=self.repo_path)


@dataclass
class CommitRow:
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


class DB:
    def __init__(self, db_path: Path) -> None:
        self.db_path: Path = db_path.absolute()

        self.engine: Engine = create_engine(f"sqlite:///{self.db_path}")
        self.metadata: MetaData = MetaData()

    def create_tables(self) -> None:
        # Prime config table
        _: Table = Table(
            "prime_config",
            self.metadata,
            Column(
                "repo_path",
                Text,
                nullable=False,
                server_default=".",
            ),
            Column(
                "enable_optimizations",
                Boolean(create_constraint=True),
                nullable=False,
                server_default=false(),
            ),
            Column("git_version", Text, nullable=False),
            Column("prime_version", Text, nullable=False),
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

        self.metadata.create_all(bind=self.engine)

    def write_table(
        self,
        table_name: str,
        data: Any,
    ) -> None:
        table = self.metadata.tables[table_name]
        row = asdict(data)

        if isinstance(data, PrimeConfigTable):
            row["repo_path"] = str(data.repo_path)

        with self.engine.begin() as conn:
            conn.execute(table.insert(), row)

    def get_prime_config(self) -> PrimeConfigTable:
        """Read the single configuration row from an existing database."""
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Database file not found: {self.db_path}")

        with self.engine.connect() as conn:
            table = Table("prime_config", MetaData(), autoload_with=conn)
            row = conn.execute(select(table)).mappings().one_or_none()

        if row is None:
            raise LookupError(f"No prime_config row in {self.db_path}")

        return PrimeConfigTable(
            repo_path=Path(row["repo_path"]),
            enable_optimizations=row["enable_optimizations"],
            git_version=row["git_version"],
            prime_version=row["prime_version"],
        )

    def write_commits(
        self,
        rows: Iterable[CommitRow],
        *,
        batch_size: int = 5_000,
    ) -> int:
        """Write commit batches and return the number of rows processed."""
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1")
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Database file not found: {self.db_path}")

        table = self.metadata.tables.get("commits")
        if table is None:
            table = Table("commits", MetaData(), autoload_with=self.engine)

        statement = sqlite_insert(table).on_conflict_do_nothing(
            index_elements=[table.c.commit_oid],
        )

        processed = 0
        for batch in batched(rows, batch_size):
            with self.engine.begin() as conn:
                conn.execute(statement, [asdict(row) for row in batch])
            processed += len(batch)

        return processed
