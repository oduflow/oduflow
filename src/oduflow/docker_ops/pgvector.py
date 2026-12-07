"""Recognize pgvector declarations and comments without executing dump SQL."""

from __future__ import annotations

import gzip
import re
from collections.abc import Iterator
from dataclasses import dataclass

from oduflow.errors import PrerequisiteNotMetError

_TOC_EXTENSION = re.compile(rb"^[0-9]+; [0-9]+ [0-9]+ EXTENSION - vector\s*$")
_VECTOR_TOC_COMMENT = (
    r"/^[0-9]+; [0-9]+ [0-9]+ COMMENT - EXTENSION vector[[:space:]]*$/d"
)


@dataclass(frozen=True)
class DumpVector:
    required: bool = False
    filter_comment: bool = False


def archive_declares_vector(toc: bytes) -> bool:
    return any(_TOC_EXTENSION.fullmatch(line) for line in toc.splitlines())


def archive_vector_comment(toc: bytes) -> bool:
    return any(
        re.fullmatch(rb"[0-9]+; [0-9]+ [0-9]+ COMMENT - EXTENSION vector\s*", line)
        for line in toc.splitlines()
    )


def archive_command(
    tool: list[str], archive: str, *, gzipped: bool = False
) -> list[str]:
    """Run pg_restore with just the vector extension comment left out."""
    listing = 'pg_restore --list "$archive"'
    restore = '"$@" --use-list="$toc" "$archive"'
    if gzipped:
        # --list closes stdin once it has read the header and TOC. Check the
        # whole gzip stream (including its checksum) during the actual load.
        listing = '(set +o pipefail; gzip -dc "$archive" | pg_restore --list)'
        restore = 'gzip -dc "$archive" | "$@" --use-list="$toc"'
    script = (
        "set -eo pipefail\narchive=$1\nshift\ntoc=$(mktemp)\n"
        "trap 'rm -f \"$toc\"' EXIT\n"
        f"{listing} | sed -E '{_VECTOR_TOC_COMMENT}' > \"$toc\"\n{restore}"
    )
    return ["bash", "-c", script, "pg_restore", archive, *tool]


# pg_dump uses dollar-quoted function bodies, COPY blocks, and quoted literals.
# Keep only the initial tokens of each statement. Large INSERTs and function
# bodies don't have to be buffered to identify the two statements we care about.
_TOKEN = re.compile(
    rb"""\s+|--|/\*|[eE]'|'|"|\$(?:[a-zA-Z_\x80-\xff][\w\x80-\xff]*)?\$"""
    rb"""|[a-zA-Z_\x80-\xff][\w$\x80-\xff]*|."""
)
_STRING = re.compile(rb"''|'")
_ESCAPE_STRING = re.compile(rb"\\.|''|'")
_IDENTIFIER = re.compile(rb'""|"')
_BLOCK_COMMENT = re.compile(rb"/\*|\*/")
_LITERAL = b"<literal>"
_WORD_LIMIT = 32


def _statements(lines: Iterator[bytes]) -> Iterator[tuple[int, list[bytes]]]:
    words: list[bytes] = []
    end: re.Pattern[bytes] | None = None
    depth = 0
    identifier: bytes | None = None
    in_copy = False
    copy_from_stdin = False
    previous = b""
    for number, line in enumerate(lines, 1):
        if in_copy:
            in_copy = line.rstrip(b"\r\n") != rb"\."
            continue
        if end is None and line.lstrip().startswith(b"\\"):
            # pg_dump's psql directives are outside statements.
            words.clear()
            continue
        offset = 0
        while offset < len(line):
            if end is not None:
                match = end.search(line, offset)
                if identifier is not None:
                    identifier += line[offset : match.end() if match else None]
                if match is None:
                    break
                offset = match.end()
                if depth:
                    depth += 1 if match[0] == b"/*" else -1
                    if depth:
                        continue
                if end in (_STRING, _ESCAPE_STRING, _IDENTIFIER) and len(match[0]) > 1:
                    continue
                if identifier is not None and len(words) < _WORD_LIMIT:
                    words.append(identifier)
                identifier = None
                end = None
                continue

            token = _TOKEN.match(line, offset)
            assert token is not None
            value = token[0]
            offset = token.end()
            if value == b"--":
                break
            if value == b"/*":
                end = _BLOCK_COMMENT
                depth = 1
                continue
            if value == b";":
                if words:
                    yield number, words
                in_copy = copy_from_stdin
                copy_from_stdin = False
                previous = b""
                words = []
                if in_copy:
                    break
                continue
            if value.isspace():
                continue
            if value == b'"':
                end = _IDENTIFIER
                identifier = value
                continue
            if value.endswith(b"'"):
                end = _STRING if value == b"'" else _ESCAPE_STRING
                value = _LITERAL
            elif value.startswith(b"$") and value.endswith(b"$"):
                end = re.compile(re.escape(value))
                value = _LITERAL
            value = value.lower()
            if words[:1] == [b"copy"] and previous == b"from" and value == b"stdin":
                copy_from_stdin = True
            previous = value
            if len(words) < _WORD_LIMIT:
                words.append(value)


def _identifier(word: bytes) -> bytes:
    return word[1:-1].replace(b'""', b'"') if word.startswith(b'"') else word


def require_public_schema(schema: str) -> None:
    if schema != "public":
        raise PrerequisiteNotMetError(
            f"pgvector is declared in schema {schema!r}. Oduflow requires pgvector "
            'in schema "public". Move it to "public" in the source and create a new dump.'
        )


def sql_declares_vector(
    lines: Iterator[bytes], *, default_schema: str = "public"
) -> bool:
    found = False
    for _, words in _statements(lines):
        if words[:2] != [b"create", b"extension"]:
            continue
        tail = words[2:]
        if tail[:3] == [b"if", b"not", b"exists"]:
            tail = tail[3:]
        if not tail or _identifier(tail[0]) != b"vector":
            continue
        schema = default_schema
        for word, name in zip(tail[1:], tail[2:]):
            if word == b"schema":
                schema = _identifier(name).decode(errors="replace")
                break
        require_public_schema(schema)
        found = True
    return found


def inspect_sql(path: str, *, gzipped: bool) -> DumpVector:
    opener = gzip.open if gzipped else open
    with opener(path, "rb") as dump:
        return DumpVector(required=sql_declares_vector(iter(dump)))


def _is_vector_comment(words: list[bytes]) -> bool:
    return (
        len(words) == 6
        and words[:3] == [b"comment", b"on", b"extension"]
        and _identifier(words[3]) == b"vector"
        and words[4] == b"is"
        and words[5] in (_LITERAL, b"null")
    )


def only_dump_comments(path: str, numbers: set[int], *, gzipped: bool) -> bool:
    """Only accept an error on the closing line of a vector comment statement."""
    if not numbers:
        return True
    opener = gzip.open if gzipped else open
    found = set()
    last = max(numbers)
    with opener(path, "rb") as dump:
        for number, words in _statements(iter(dump)):
            if number in numbers:
                if number in found or not _is_vector_comment(words):
                    return False
                found.add(number)
            if number > last:
                break
    return found == numbers
