from dataclasses import asdict, dataclass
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
)

from prime import get_version


@dataclass
class PrimeConfigTable:
    repo_path: Path
    enable_optimizations: bool
    git_version: str = git.__version__
    prime_version: str = get_version()

    def set_repo_path(self, repo: Repo) -> None:
        self.repo_path = Path(repo.common_dir).absolute()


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
