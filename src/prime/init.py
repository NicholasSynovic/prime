from argparse import Namespace
from pathlib import Path

from git import InvalidGitRepositoryError, Repo

from prime.db import DB, PrimeConfigTable


def check_if_git_repo(repo_path: Path) -> Repo:
    repo: Repo = Repo(path=repo_path.absolute())

    if repo.bare:
        raise InvalidGitRepositoryError(repo_path.absolute())

    return repo


def check_prime_db(db_path: Path) -> bool:
    return db_path.absolute().is_file()


def check_repo_optimizations(repo: Repo) -> bool:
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
    git_dir: Path = Path(repo.common_dir).absolute()

    print(f"Writing commit graph to {git_dir} ...")
    repo.git.commit_graph("write", "--reachable")

    print(f"Verifying commit graph in {git_dir} ...")
    repo.git.commit_graph("verify")


def init(args: Namespace) -> None:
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
        enable_optimizations=args.enable_optimizations,
    )
    db.write_table(table_name="prime_config", data=data)
