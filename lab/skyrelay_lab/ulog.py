"""Reads a few topics from PX4's flight log, a ULog file.

The format is described at https://docs.px4.io/main/en/dev_log/ulog_file_format.html. After a
header come messages with a size, a type and a body. `F` says which fields a topic has, `A` gives
a topic a number, and `D` is one row of the topic with that number.
"""
import re
import struct
from pathlib import Path

MAGIC = b"ULog\x01\x12\x35"
HEADER_SIZE = 16  # the magic bytes, one byte for the version, eight for the start time
MESSAGE_HEAD = struct.Struct("<HB")
# Settings, texts, sync marks and dropouts. A dropout needs no care here: its rows are missing,
# so whoever uses the topic finds a gap.
NOT_NEEDED = b"PQMILSCRO"
FIELD = re.compile(r"(\w+)(?:\[([0-9]{1,5})\])? (\w+)", re.ASCII)
NUMBERS = {
    "bool": struct.Struct("<?"),
    "char": struct.Struct("<b"),
    "int8_t": struct.Struct("<b"),
    "uint8_t": struct.Struct("<B"),
    "int16_t": struct.Struct("<h"),
    "uint16_t": struct.Struct("<H"),
    "int32_t": struct.Struct("<i"),
    "uint32_t": struct.Struct("<I"),
    "int64_t": struct.Struct("<q"),
    "uint64_t": struct.Struct("<Q"),
    "float": struct.Struct("<f"),
    "double": struct.Struct("<d"),
}


class LogError(ValueError):
    """The log is damaged, or is not a flight log. The message says what is wrong with it."""


def read_topics(path: Path, wanted: dict[str, list[str]]) -> dict[str, list[dict]]:
    """The wanted fields of every row of each wanted topic, in the order of the log.

    A last message that is cut short ends the data and is no error, because the log stops
    wherever PX4 did. A topic that the log does not have gets no rows.
    """
    try:
        data = path.read_bytes()
    except OSError as problem:
        raise LogError(f"cannot be read: {problem.strerror}") from problem
    formats = {}
    sizes = {name: number.size for name, number in NUMBERS.items()}
    layouts = {}  # topic number -> name and layout, or None for a topic nobody asked for
    rows = {topic: [] for topic in wanted}
    for kind, body in _messages(data):
        if kind == "F":
            topic, fields = _format(body)
            if topic in formats:
                raise LogError(f"describes {topic} twice")
            formats[topic] = fields
        elif kind == "A":
            if len(body) < 4:
                raise LogError("has a topic without a name")
            [instance, number] = struct.unpack_from("<BH", body)
            topic = body[3:].decode("ascii", "replace")
            if number in layouts:
                raise LogError(f"uses the number {number} for two topics")
            # A second instance is another sensor or estimate of the same thing.
            use = topic in wanted and instance == 0
            layouts[number] = (topic, _layout(formats, sizes, topic, wanted[topic])) if use else None
        elif kind == "D":
            number = int.from_bytes(body[:2], "little")
            if len(body) < 2 or number not in layouts:
                raise LogError(f"has data for topic number {number}, which it never named")
            if layouts[number]:
                topic, layout = layouts[number]
                rows[topic].append(_row(topic, layout, body[2:]))
        elif kind == "B":
            _check_flags(body)
    return rows


def _messages(data):
    if len(data) < HEADER_SIZE or not data.startswith(MAGIC):
        raise LogError("does not start like a PX4 flight log")
    if data[len(MAGIC)] not in (0, 1):
        raise LogError(f"has the unknown format version {data[len(MAGIC)]}")
    at = HEADER_SIZE
    while at + MESSAGE_HEAD.size <= len(data):
        size, kind = MESSAGE_HEAD.unpack_from(data, at)
        start, at = at + MESSAGE_HEAD.size, at + MESSAGE_HEAD.size + size
        if kind not in b"FADB" + NOT_NEEDED:
            raise LogError(f"has a message of the unknown type {chr(kind)!r} at byte {start - 1}")
        if at > len(data):
            return
        yield chr(kind), data[start:at]


def _check_flags(body):
    """The second eight bytes are for what a reader must understand to read the file right."""
    must_understand = body[8:16]
    if len(must_understand) < 8:
        raise LogError("has flags that are cut short")
    if must_understand[0] & 1:
        raise LogError("has data appended at its end, which this reader does not read")
    if any(must_understand):
        raise LogError(f"needs a feature that this reader does not know: flags {must_understand.hex()}")


def _format(body):
    topic, _, text = body.decode("ascii", "replace").partition(":")
    fields = []
    for part in text.removesuffix(";").split(";"):
        field = FIELD.fullmatch(part)
        if not field:
            raise LogError(f"describes {topic[:60]!r} in a way that makes no sense: {part[:60]!r}")
        kind, count, name = field.groups()
        fields.append((kind, count, name))
    return topic, fields


def _layout(formats, sizes, topic, wanted):
    """Where each wanted field starts, and the shortest and longest a row may be."""
    starts = {}
    shortest = longest = 0
    for kind, count, name in _fields(formats, topic):
        if name in wanted:
            if count or kind not in NUMBERS:
                raise LogError(f"has {topic}.{name} as something else than a number")
            if name == "timestamp" and kind != "uint64_t":  # a double can be NaN, which has no place in time
                raise LogError(f"has {topic}.timestamp as {kind} instead of uint64_t")
            starts[name] = (longest, NUMBERS[kind])
        longest += _size(formats, sizes, kind) * int(count or 1)
        # PX4 leaves out the padding at the end of a row, although the format lists it.
        if not name.startswith("_padding"):
            shortest = longest
    for name in wanted:
        if name not in starts:
            raise LogError(f"has no field {name} in {topic}")
    return starts, shortest, longest


def _size(formats, sizes, kind):
    """Bytes of one value, which can itself be made of fields."""
    if kind not in sizes:
        try:
            sizes[kind] = sum(
                _size(formats, sizes, inner) * int(count or 1) for inner, count, _ in _fields(formats, kind)
            )
        except RecursionError as problem:
            raise LogError(f"describes {kind} as part of itself") from problem
    return sizes[kind]


def _fields(formats, topic):
    if topic not in formats:
        raise LogError(f"never describes {topic}")
    return formats[topic]


def _row(topic, layout, body):
    starts, shortest, longest = layout
    if not shortest <= len(body) <= longest:
        raise LogError(f"has a row of {topic} with {len(body)} bytes instead of {shortest} to {longest}")
    return {name: number.unpack_from(body, start)[0] for name, (start, number) in starts.items()}
