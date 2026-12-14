from dataclasses import asdict, dataclass, field
from pathlib import Path

import git
from git import Repo
from sqlalchemy import (
    Boolean,
    CheckConstraint,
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

from prime import get_version


@dataclass
class PrimeConfigTable:
    """Store configuration for the single Git repository tracked by Prime.

    ``repo_path`` is the absolute common Git directory.
    ``enable_optimizations`` records the initialization request, not the
    current state of the repository's commit graph.
    """

    repo_path: Path
    enable_optimizations: bool
    object_format: str
    gitpython_version: str = git.__version__
    prime_version: str = field(default_factory=get_version)

    @staticmethod
    def read_object_format(repo: Repo) -> str:
        """Return the repository's storage hash algorithm."""
        object_format: str = repo.git.rev_parse("--show-object-format=storage").strip()
        if object_format not in {"sha1", "sha256"}:
            raise ValueError(f"Unsupported Git object format: {object_format!r}")
        return object_format

    def get_repo(self) -> Repo:
        """Open the configured repository and verify its object format."""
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


class DB:
    """
    Database to store prime information
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path: Path = db_path.absolute()
        self.engine: Engine = create_engine(f"sqlite:///{self.db_path}")
        self.metadata: MetaData = MetaData()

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

        self.metadata.create_all(bind=self.engine)

    def get_prime_config(self) -> PrimeConfigTable:
        """Read the repository configuration from an existing database."""
        if not self.db_path.is_file():
            raise FileNotFoundError(f"Database file not found: {self.db_path}")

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

        return PrimeConfigTable(
            repo_path=Path(row["repo_path"]),
            enable_optimizations=row["enable_optimizations"],
            object_format=row["object_format"],
            gitpython_version=row["gitpython_version"],
            prime_version=row["prime_version"],
        )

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
