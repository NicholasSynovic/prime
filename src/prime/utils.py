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
