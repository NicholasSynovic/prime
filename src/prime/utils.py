import re

_TRAILER_LINE: re.Pattern[str] = re.compile(r"([A-Za-z0-9-]+):(.*)")


def decode_text(data: bytes, encoding: str) -> str:
    """Decode bytes with the requested encoding, falling back to UTF-8.

    If the encoding is unknown or decoding fails with a Unicode error,
    decode as UTF-8 and replace invalid byte sequences with U+FFFD.

    :param data: Bytes to decode.
    :param encoding: Codec name to try first.
    :returns: The decoded text.

    >>> from prime.commit import _decode_text
    >>> _decode_text(bytes([233]), "latin-1") == "é"
    True
    >>> _decode_text(bytes([255]), "ascii") == chr(0xFFFD)
    True
    >>> _decode_text(b"hello", "not-a-real-codec")
    'hello'
    """
    try:
        return data.decode(encoding=encoding)
    except (LookupError, UnicodeError):
        return data.decode(encoding="utf-8", errors="replace")


def parse_commit_trailers(message: str) -> list[tuple[str, str]]:
    """Parse a blank-line-delimited trailer block at the end of a message.

    Preserve key spelling, order, duplicate pairs, and empty values.
    Reject the entire final block if any line is not a trailer.

    :param message: Decoded commit message.
    :returns: Ordered trailer pairs, or an empty list if no block matches.
    """
    lines: list[str] = message.rstrip().split("\n")
    trailers: list[tuple[str, str]] = []
    line: str

    for line in reversed(lines):
        if not line.strip():
            trailers.reverse()
            return trailers

        match: re.Match[str] | None = _TRAILER_LINE.fullmatch(line)
        if match is None:
            return []

        trailers.append((match[1], match[2].strip()))

    # The candidate block reached the start without a preceding blank line.
    return []
