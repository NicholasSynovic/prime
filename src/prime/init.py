"""Initialize a Prime database for a non-bare Git repository.

Use :py:func:`~prime.init.init` to create the database and record the
repository configuration. Initialization can also write and verify a
Git commit graph.
"""

from argparse import Namespace
from pathlib import Path

from git import InvalidGitRepositoryError, Repo
from loguru import logger

from prime.db import PrimeConfigTable
from prime.db.relational import RelationalDB


def check_if_git_repo(repo_path: Path) -> Repo:
    """Open a non-bare Git repository at the given path.

    :param repo_path: Path to open as a Git repository.
    :returns: The opened repository.
    :raises git.exc.NoSuchPathError: If the path does not exist.
    :raises git.exc.InvalidGitRepositoryError: If GitPython cannot open the
        path as a repository or the repository is bare.
    """
    repo: Repo = Repo(path=repo_path.absolute())

    if repo.bare:
        raise InvalidGitRepositoryError(repo_path.absolute())

    return repo


def check_prime_db(db_path: Path) -> bool:
    """Check whether the requested database path points to an existing file.

    This check does not open the file or validate its contents or schema.

    :param db_path: Path to check.
    :returns: ``True`` if the path points to a file; otherwise ``False``.

    >>> from pathlib import Path
    >>> from tempfile import TemporaryDirectory
    >>> from prime.init import check_prime_db
    >>> with TemporaryDirectory() as directory:
    ...     path = Path(directory) / "prime.db"
    ...     before = check_prime_db(path)
    ...     path.touch()
    ...     after = check_prime_db(path)
    >>> before, after
    (False, True)
    """
    return db_path.absolute().is_file()


def check_repo_optimizations(repo: Repo) -> bool:
    """Check whether a commit-graph file is present and not disabled.

    Check for either a single commit-graph file or a split commit-graph
    chain file. This function checks for file presence, not graph validity.

    :param repo: Repository to inspect.
    :returns: ``False`` if ``core.commitGraph`` is explicitly ``false``.
        Otherwise, return whether either commit-graph file is present.
    :raises git.exc.GitCommandError: If a Git command fail.
    """
    # Check if the git config has enabled the commit graph
    if (
        repo.git.config(
            "--type=bool",
            "--default=true",
            "--get",
            "core.commitGraph",
        )
        == "false"
    ):
        return False

    # Identify if the commit graph is present
    object_path: Path = Path(
        repo.git.rev_parse("--path-format=absolute", "--git-path", "objects")
    ).absolute()

    return (object_path / "info" / "commit-graph").is_file() or (
        object_path / "info" / "commit-graphs" / "commit-graph-chain"
    ).is_file()


def enable_repo_optimizations(repo: Repo) -> None:
    """Write and verify a commit graph for the repository.

    Log an informational progress message before each Git operation. The graph is written
     from reachable commits before verification runs. This function does not
     set ``core.commitGraph``.

     :param repo: Repository whose commit graph to write and verify.
     :raises git.exc.GitCommandError: If writing or verifying the graph fails.
    """
    git_dir: Path = Path(repo.common_dir).absolute()

    logger.info("Writing commit graph in {}", git_dir)
    repo.git.commit_graph("write", "--reachable")

    logger.info("Verifying commit graph in {}", git_dir)
    repo.git.commit_graph("verify")


@logger.catch(
    reraise=True,
    exclude=(FileExistsError, InvalidGitRepositoryError),
    message="Prime initialization failed",
)
def init(args: Namespace) -> None:
    """Create and configure a Prime database for a non-bare Git repository.

    Open the input repository and create the output database tables. If
    requested, write and verify the repository's commit graph. Then read
    the repository's storage hash algorithm and check for a commit graph,
    even if none was requested.

    Store the absolute path to the common Git directory, the storage hash
    algorithm, and the result of the commit-graph check. The stored
    ``enable_optimizations`` value reflects whether a graph file was found
    and ``core.commitGraph`` was not explicitly disabled. It does not record
    the command-line flag or certify that the graph is valid.

    The database tables are created before the Git operations and the
    configuration insert. If a later step fails, the database can remain
    on disk without a configuration row.

    Log successful initialization after saving the configuration row.

    :param args: Parsed ``init`` arguments. ``input`` is the repository path,
        ``output`` is the database path, and ``enable_optimizations`` controls
        whether to write and verify a commit graph.
    :raises git.exc.NoSuchPathError: If the input repository path does not exist.
    :raises git.exc.InvalidGitRepositoryError: If the input is not a Git
        repository or the repository is bare.
    :raises FileExistsError: If the output path already points to a file.
    :raises git.exc.GitCommandError: If a Git command fails while writing,
        verifying, or checking for a commit graph, or while reading the
        storage hash algorithm. The graph check can also fail if
        ``core.commitGraph`` is unset.
    :raises ValueError: If the reported storage hash algorithm is unsupported.
    """
    logger.debug("Opening Git repository at {}", args.input)
    # Check if the input path is a git repo
    repo: Repo = check_if_git_repo(repo_path=args.input)

    # If the prime db exists, raise an error
    if check_prime_db(db_path=args.output):
        raise FileExistsError(f"{args.output} already exists")

    db: RelationalDB = RelationalDB(db_path=args.output)
    logger.debug("Creating Prime database tables at {}", db.db_path)
    db.create_tables()

    # Write and verify the commit graph if requested.
    if args.enable_optimizations:
        enable_repo_optimizations(repo=repo)

    # Get repo object format
    object_format: str = PrimeConfigTable.read_object_format(repo=repo)
    logger.debug("Repository object format: {}", object_format)

    # Check if optimizations are enabled
    optimizations_detected = check_repo_optimizations(repo=repo)
    logger.debug(
        "Commit graph detected and enabled: {}",
        optimizations_detected,
    )

    pct_data: PrimeConfigTable = PrimeConfigTable(
        repo_path=Path(repo.common_dir).absolute(),
        enable_optimizations=optimizations_detected,
        object_format=object_format,
    )
    db.write_prime_config_table(data=pct_data)

    logger.info("Initialized Prime database at {}", db.db_path)
