"""Initialize a Prime database for a non-bare Git repository.

Use :py:func:`~prime.init.init` to create the database and record the
repository configuration. Initialization can also write and verify a
Git commit graph.
"""

from argparse import Namespace
from pathlib import Path

from git import InvalidGitRepositoryError, Repo

from prime.db import DB, PrimeConfigTable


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
    :raises git.exc.GitCommandError: If a Git command fails, including when
        the configuration lookup exits unsuccessfully with no value set.
    """
    # Check if the git config has enabled the commit graph
    if repo.git.config("--type=bool", "--get", "core.commitGraph") == "false":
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

    Print a progress message before each Git operation. The graph is written
    from reachable commits before verification runs. This function does not
    set ``core.commitGraph``.

    :param repo: Repository whose commit graph to write and verify.
    :raises git.exc.GitCommandError: If writing or verifying the graph fails.
    """
    git_dir: Path = Path(repo.common_dir).absolute()

    print(f"Writing commit graph to {git_dir} ...")
    repo.git.commit_graph("write", "--reachable")

    print(f"Verifying commit graph in {git_dir} ...")
    repo.git.commit_graph("verify")


def init(args: Namespace) -> None:
    """Create and configure a Prime database for a Git repository.

    Open the input repository, create the output database tables, and
    optionally write and verify the repository's commit graph. Then store
    the absolute path to the common Git directory and the requested
    optimization flag in the database.

    Database tables are created before the optional Git operations. If a
    later step fails, the output database can remain without a configuration
    row.

    :param args: Parsed ``init`` arguments. ``input`` is the repository path,
        ``output`` is the database path, and ``enable_optimizations``
        controls whether to write and verify the commit graph.
    :raises git.exc.NoSuchPathError: If the input repository path does not
        exist.
    :raises git.exc.InvalidGitRepositoryError: If GitPython cannot open the
        input as a repository or the repository is bare.
    :raises FileExistsError: If the output path already points to a file.
    :raises git.exc.GitCommandError: If a requested commit-graph operation
        fails.
    """
    # Check if the input path is a git repo
    repo: Repo = check_if_git_repo(repo_path=args.input)

    # If the prime db exists, raise an error
    if check_prime_db(db_path=args.output):
        raise FileExistsError(f"{args.output} already exists")
    else:
        db: DB = DB(db_path=args.output)
        db.create_tables()

    # If repo optimizations are enabled, check the status
    if args.enable_optimizations:
        enable_repo_optimizations(repo=repo)

    data: PrimeConfigTable = PrimeConfigTable(
        repo_path=Path(repo.common_dir).absolute(),
        enable_optimizations=check_repo_optimizations(repo=repo),
    )
    db.write_table(table_name="prime_config", data=data)
