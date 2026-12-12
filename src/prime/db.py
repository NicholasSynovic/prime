from dataclasses import asdict, dataclass
from importlib.metadata import version
from pathlib import Path

import git
from git import Repo
from sqlalchemy import (
    Boolean,
    Column,
    Engine,
    MetaData,
    Table,
    Text,
    create_engine,
    false,
)


@dataclass
class PrimeConfigTable:
    repo_path: Path
    enable_optimizations: bool
    git_version: str = git.__version__
    prime_version: str = version(distribution_name="prime")

    def set_repo_path(self, repo: Repo) -> None:
        self.repo_path = Path(repo.common_dir).absolute()


class DB:
    def __init__(self, db_path: Path) -> None:
        self.db_path: Path = db_path.absolute()

        self.engine: Engine = create_engine(f"sqlite:///{self.db_path}")
        self.metadata: MetaData = MetaData()

    def create_tables(self) -> None:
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

        self.metadata.create_all(bind=self.engine)

    def write_table(self, table_name: str, data: PrimeConfigTable) -> None:
        table: Table = self.metadata.tables[table_name]
        row: dict = asdict(data)
        row["repo_path"] = str(data.repo_path)

        with self.engine.begin() as conn:
            conn.execute(statement=table.insert(), parameters=row)
