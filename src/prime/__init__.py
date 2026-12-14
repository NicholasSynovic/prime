"""Expose the installed Prime distribution's version.

Use :py:func:`~prime.get_version` when reporting which release is running.
"""

from importlib.metadata import version


def get_version() -> str:
    """Return the version of the installed ``prime`` distribution.

    :returns: The version string from the distribution metadata.
    :raises importlib.metadata.PackageNotFoundError: If the ``prime``
        distribution metadata cannot be found in the current Python environment.

    >>> from importlib.metadata import version
    >>> from prime import get_version
    >>> get_version() == version("prime")
    True
    """
    return version(distribution_name="prime")
