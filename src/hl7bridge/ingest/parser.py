"""Thin wrapper over python-hl7 with explicit field addressing.

Field references use HL7 spec positions ("OBR-3", "PID-5"). python-hl7
special-cases MSH so that spec positions work there too (MSH-9 is the
message type, MSH-10 the control id); verified by unit test.

``extract_field`` already unescapes HL7 escape sequences (\\T\\ -> &), so
values returned here are plain text and must NOT be unescaped again.
"""

from __future__ import annotations

import functools
import re
import string
import unicodedata
from typing import Any

import hl7

from ..errors import HL7ParseError
from ..logsafety import install_hl7_handler, install_third_party_redaction

# python-hl7 logs a bad escape or a stray segment with the message text;
# its records are withheld wherever this parser is used.
install_third_party_redaction()

_FIELD_REF_RE = re.compile(r"^([A-Z][A-Z0-9]{2})-(\d{1,2})$")


_EMPTY_SEGMENTS = re.compile(r"\r{2,}")


def normalize_segments(raw: str) -> str:
    """Normalize segment terminators to the HL7-standard carriage return.

    Empty segment lines (a doubled terminator, CR CR or CR LF CR LF, anywhere
    in the message) are dropped: a lenient reading of a sender fault. CR
    only ever ends a segment (in data it must be escaped), so an empty line
    holds no segment id and no field, and dropping it removes no data. Left
    in, python-hl7 makes it a segment with no id, and reading any segment by
    name then fails: every field read as empty, so MSH-10 looked missing. A
    line of only spaces is not empty and is kept."""
    text = raw.replace("\r\n", "\r").replace("\n", "\r")
    return _EMPTY_SEGMENTS.sub("\r", text).strip("\r") + "\r"


BATCH_REFUSAL = (
    "batch and file wrappers (BHS, BTS, FHS, FTS) are not supported, send one message per frame"
)
_WRAPPER_IDS = frozenset({"BHS", "BTS", "FHS", "FTS"})
_SEGMENT_ID = re.compile(r"[A-Z][A-Z0-9]{2}")
# The characters a field separator or an encoding character may be: ASCII
# punctuation. Letters, digits, whitespace, controls, a BOM and any non-ASCII
# character are not.
_PUNCTUATION = string.punctuation


class HL7RefusedError(HL7ParseError):
    """A refusal whose text names no value from the message (a segment's
    position, a fixed reason), so a command may print it."""


class HL7BatchError(HL7RefusedError):
    """A BHS, BTS, FHS or FTS segment: a batch or file wrapper."""


@functools.lru_cache(maxsize=len(_PUNCTUATION))
def _header_pattern(separator: str) -> re.Pattern[str]:
    others = "".join(re.escape(c) for c in _PUNCTUATION if c != separator)
    sep = re.escape(separator)
    return re.compile(f"MSH{sep}([{others}]{{4,5}}){sep}")


@functools.lru_cache(maxsize=len(_PUNCTUATION) ** 2)
def _typed_tail(separator: str, component: str) -> re.Pattern[str]:
    """What follows a header's closing separator when it is a message header:
    six fields (MSH-3 to MSH-8), each with no CR, LF or separator, then MSH-9:
    three capital letters, ``component``, three capital letters or digits, then
    its end or another component, and the end of the field. One match reads at
    most the next seven fields of the same line, so a scan of a text is linear."""
    sep = re.escape(separator)
    comp = re.escape(component)
    field = f"[^{sep}\r\n]"
    return re.compile(
        f"(?:{field}*{sep}){{6}}[A-Z]{{3}}{comp}[A-Z0-9]{{3}}(?:{comp}{field}*)?(?=[{sep}\r\n]|$)"
    )


def header_starts(text: str, separator: str) -> list[int]:
    """Where a header sits in ``text``: MSH, the field separator, four or five
    pairwise distinct ASCII punctuation characters (none the separator), the
    separator again, as in ``MSH|^~\\&|``, and a message type at its MSH-9
    position (the seventh field after the header, in the same segment line):
    three capital letters, its first encoding character, three capital
    letters or digits. A shorter text, such as ``ZMD|MSH|!@#$|``, is a value.
    One pass, linear in the text."""
    found: list[int] = []
    for m in _header_pattern(separator).finditer(text):
        encoding = m.group(1)
        if len(set(encoding)) != len(encoding):
            continue
        if _typed_tail(separator, encoding[0]).match(text, m.end()) is None:
            continue
        found.append(m.start())
    return found


def starts_message(segment: str) -> bool:
    """True when a segment line of a file starts a new message: a full header,
    ``MSH``, the field separator, four or five pairwise distinct ASCII
    punctuation characters (none the separator) and the separator again, as in
    ``MSH|^~\\&|``. ``MSHIP ...`` or ``MSH: note`` after a raw line break in a
    value is a continuation line, refused in its message, not the start of
    another.

    Limit, documented: a message whose own header is damaged (``MSH|^~&|``,
    ``MSH|^~\\\\&|``) is not a split point, so it joins the message before
    it, which is then refused as more than one MSH segment, and the message
    numbers after it shift by one."""
    if segment[:3] != "MSH" or len(segment) < 4 or segment[3] not in _PUNCTUATION:
        return False
    header = _header_pattern(segment[3]).match(segment)
    return header is not None and len(set(header.group(1))) == len(header.group(1))


def _prepared(segments: list[str]) -> list[str]:
    """``segments`` as python-hl7 reads them: it strips whitespace from the
    start of the whole message only, so the first segment that holds anything
    loses its leading whitespace and no other does. Positions are kept."""
    first = next((n for n, s in enumerate(segments) if s.strip()), None)
    if first is None:
        return list(segments)
    return [*segments[:first], segments[first].lstrip(), *segments[first + 1 :]]


def _first_separator(segments: list[str]) -> str:
    """MSH-1 of the first MSH segment of ``_prepared`` segments ('' when there
    is none or it is odd)."""
    for segment in segments:
        if segment.startswith("MSH"):
            return segment[3] if len(segment) > 3 and segment[3] in _PUNCTUATION else ""
    return ""


def _is_wrapper(segment: str) -> bool:
    return segment[:3] in _WRAPPER_IDS and (len(segment) == 3 or segment[3] in _PUNCTUATION)


def check_wrappers(segments: list[str]) -> None:
    """Raise HL7BatchError when a segment is a BHS, BTS, FHS or FTS (a batch or
    file wrapper). For a file of several messages: it runs on the whole file
    before the split, since a wrapper belongs to no one message."""
    if any(_is_wrapper(segment) for segment in _prepared(segments)):
        raise HL7BatchError(BATCH_REFUSAL)


def check_segment_ids(segments: list[str]) -> None:
    """Raise HL7RefusedError unless every segment of one message starts with
    an id of three characters, the first a capital letter and the others
    capital letters or digits, then the field separator (MSH-1 of the first
    MSH) or its end. Only the first segment loses its leading whitespace (as
    python-hl7 does for the message), so ``\\r OBX|`` is refused. A BOM or NUL
    before MSH, a lowercase id, ``NTE `` and ``MSH `` are refused, naming the
    segment's position and never its text. A BHS, BTS, FHS or FTS segment (a
    batch or file wrapper) is refused with HL7BatchError. A line of only
    whitespace is skipped. ``segments`` are CR-split, none holding a CR."""
    segments = _prepared(segments)
    separator = _first_separator(segments)
    for position, segment in enumerate(segments, start=1):
        if not segment.strip():
            continue
        seg_id, after = segment[:3], segment[3:4]
        if _is_wrapper(segment):
            raise HL7BatchError(BATCH_REFUSAL)
        if seg_id == "MSH":
            ok = not after or after in _PUNCTUATION
        else:
            # With no MSH to name the separator any punctuation passes; the parse fails anyway.
            ok = bool(_SEGMENT_ID.fullmatch(seg_id)) and (
                not after or (after == separator if separator else after in _PUNCTUATION)
            )
        if not ok:
            raise HL7RefusedError(
                f"segment {position} does not start with a segment id "
                "(a capital letter, then two capital letters or digits) and the field separator"
            )


# Bounds on what one message may make the readers do. python-hl7 reads a field
# by scanning the segments (and a repetition by splitting the field), so the
# work grows with the square of these counts; the frame limit alone
# (``ingest.mllp.MAX_FRAME_BYTES``, one million bytes) allows hundreds of
# thousands of segments. The values are far above any report (a long report is
# some thousands of OBX lines; PID-3 repeats a handful of times) and refuse the
# rest before python-hl7 reads a field.
MAX_SEGMENTS = 20_000
MAX_REPETITIONS = 1_000
# A field decodes (``\.in99\`` is seven bytes and 396 characters) to more than
# was sent. No field may decode to more than a whole frame (1,000,000
# characters) and no message to more than four of them, so a frame of
# formatting escapes cannot make a reader hold tens of megabytes (and the ACK
# and the store echo them).
MAX_FIELD_CHARS = 1_000_000
MAX_DECODED_CHARS = 4_000_000
# python-hl7 builds one Field object for each field separator, so a frame of
# a million separators makes a million objects. A real segment holds at most
# a few hundred fields (1,000 is unheard of); the message limit allows 20
# fields for each of the most segments a message may hold.
MAX_FIELDS_PER_SEGMENT = 1_000
# python-hl7 builds an object for each field, repetition, component and
# subcomponent separator (about 160 bytes and 8 microseconds each: a million
# of them is 160 MB and 8 s, from one frame of ``^`` or ``|^``). One cap counts
# all four before python-hl7 reads the text. The largest message in the tests
# holds 213 (the largest fixture, an ORU); this is more than 1,000 times that
# and still holds the 20,000-line report the tests map (220,000), at about
# 40 MB and 2 s to build.
MAX_SEPARATORS = 250_000


def check_separator_count(text: str) -> None:
    """Raise HL7RefusedError when ``text`` holds more than ``MAX_SEPARATORS``
    separators of the four kinds (those MSH-1 and MSH-2 name, and python-hl7's
    defaults, so a damaged MSH-2 does not lower the count). Counts text only:
    it runs before python-hl7 parses, and on every reader of a message."""
    start = text.find("MSH")
    chars = set("|^~&")
    if start >= 0:
        # MSH-1, then MSH-2's component, repetition and subcomponent characters
        # (the escape character, the third, builds nothing).
        header = text[start : start + 8]
        chars.update(header[i] for i in (3, 4, 5, 7) if i < len(header))
        chars.discard("\r")
    if sum(text.count(c) for c in chars) > MAX_SEPARATORS:
        raise HL7RefusedError("too many separators in the message")


def check_encoding_characters(segments: list[str]) -> None:
    """Raise HL7RefusedError unless the first MSH names its encoding
    characters (MSH-2) the way python-hl7 and every bound here assume: four
    or five distinct ASCII punctuation characters, none the field separator.
    python-hl7 reads a short or odd MSH-2 with its defaults (``~``), a letter
    as a separator shifts the parity of every escape, and a repeated one is an
    assertion error, so no other reading of the message is trusted. The
    refusal names no value."""
    for segment in segments:
        if not segment.startswith("MSH"):
            continue
        if len(segment) < 4:
            return  # python-hl7 refuses it
        sep = segment[3]
        end = segment.find(sep, 4)
        enc = segment[4:] if end < 0 else segment[4:end]
        if (
            len(enc) not in (4, 5)
            or len(set(enc)) != len(enc)
            or sep in enc
            or any(c not in _PUNCTUATION for c in enc)
        ):
            raise HL7RefusedError(
                "MSH-2 is not four or five distinct punctuation characters other than MSH-1"
            )
        return


def _check_repetitions(prepared: list[str]) -> None:
    """Raise HL7RefusedError when a segment holds too many fields (more than
    ``MAX_FIELDS_PER_SEGMENT``) or a field
    more than ``MAX_REPETITIONS`` repetitions. Runs after
    ``check_encoding_characters``: the repetition separator is MSH-2's second
    character."""
    separator = _first_separator(prepared)
    if not separator:
        return
    msh = next(s for s in prepared if s.startswith("MSH"))
    rep = msh[5] if len(msh) > 5 else ""
    for segment in prepared:
        if segment.count(separator) > MAX_FIELDS_PER_SEGMENT:
            raise HL7RefusedError("too many fields in a segment")
        if not rep or segment.count(rep) < MAX_REPETITIONS:
            continue
        if any(f.count(rep) >= MAX_REPETITIONS for f in segment.split(separator)):
            raise HL7RefusedError(f"a field repeats more than {MAX_REPETITIONS} times")


def check_one_message(normalized: str) -> None:
    """Raise HL7RefusedError unless ``normalized`` (``normalize_segments``)
    can hold exactly one message: ``check_segment_ids`` passes and there is no
    second MSH, which is a segment line that starts with MSH or, in the text,
    a second header (``header_starts``, a message type at its MSH-9 included)
    with the first message's own field separator, as a message that lost its
    segment terminator holds inside its last field. A field separator must be
    escaped in a value, so valid data holds none. Not detected: a missing
    terminator plus a header that is damaged (fewer than four or more than
    five encoding characters, a repeated one, a non-punctuation one, a NUL or
    other character inside ``MSH``) or has another field separator. A file of
    several messages is split first (``starts_message``) and each message is
    checked on its own, with its own field separator."""
    check_separator_count(normalized)
    segments = normalized.split("\r")
    if segments and segments[-1] == "":
        segments.pop()
    if len(segments) > MAX_SEGMENTS:
        raise HL7RefusedError(f"more than {MAX_SEGMENTS} segments")
    check_segment_ids(segments)
    prepared = _prepared(segments)
    check_encoding_characters(prepared)
    _check_repetitions(prepared)
    first = -1
    offset = 0
    count = 0
    for raw, segment in zip(segments, prepared, strict=True):
        if segment.startswith("MSH"):
            count += 1
            if first < 0:
                first = offset + len(raw) - len(segment)
        offset += len(raw) + 1
    separator = _first_separator(prepared)
    starts = header_starts(normalized, separator) if separator else []
    if count > 1 or any(start != first for start in starts):
        raise HL7RefusedError("more than one MSH segment (more than one message)")


def _parse_checked(normalized: str, *, bound_escapes: bool = True) -> hl7.Message:
    """python-hl7's parse with its failures as HL7ParseError. No second-message
    check: the callers that skip it read only the first message's MSH. The
    escape bounds (``check_escape_bounds``) are skipped only by callers that
    read nothing but through ``bounded_field`` or ``raw_field``, which decode
    no formatting escape."""
    check_separator_count(normalized)
    if bound_escapes:
        check_encoding_characters(_prepared(normalized.split("\r")))
    # A logging.config.dictConfig that names "hl7" removes the handler that
    # withholds python-hl7's records; put it back before python-hl7 can log.
    install_hl7_handler()
    try:
        message = hl7.parse(normalized)
    except (hl7.ParseException, ValueError, IndexError) as exc:
        raise HL7ParseError(f"not parseable as HL7 v2: {exc}") from exc
    except AssertionError as exc:  # python-hl7 asserts on repeated encoding characters
        raise HL7ParseError("not parseable as HL7 v2: bad MSH encoding characters") from exc
    if bound_escapes:
        check_escape_bounds(normalized, message)
    return message


def parse_reply(raw: str) -> hl7.Message:
    """Parse a reply (an ACK) as sent. Not the checks for what hl7bridge takes
    in (``check_one_message``): a third party's ACK may quote a header-like
    text in a later segment, and the caller reads its MSA, not a message to
    store. Nor the escape bounds: the reply is read with ``raw_field`` and
    ``bounded_field``, which decode no formatting escape, so a third party's
    ACK with a long repeat count in a field is read like any other."""
    normalized = normalize_segments(raw)
    if not normalized.strip():
        raise HL7ParseError("empty message")
    return _parse_checked(normalized, bound_escapes=False)


def parse_hl7(raw: str) -> hl7.Message:
    """Parse one message. More than one MSH segment (two messages in one
    frame or file, which python-hl7 would read as one) is refused. Only the
    start of the whole message loses leading whitespace, as in python-hl7."""
    normalized = normalize_segments(raw)
    if not normalized.strip():
        raise HL7ParseError("empty message")
    check_one_message(normalized)
    return _parse_checked(normalized)


def split_field_ref(ref: str) -> tuple[str, int]:
    m = _FIELD_REF_RE.match(ref)
    if m is None:
        raise ValueError(f"bad HL7 field reference {ref!r}; expected like 'OBR-3'")
    return m.group(1), int(m.group(2))


def get_field(
    message: hl7.Message,
    ref: str,
    *,
    repetition: int = 1,
    component: int = 1,
    segment_num: int = 1,
    subcomponent: int | None = None,
) -> str:
    """Return the (unescaped) component value, or '' when absent.

    Absence is a normal outcome; callers that require the field raise
    MessageValidationError themselves with a reason code.
    """
    segment_name, field_num = split_field_ref(ref)
    try:
        value = message.extract_field(
            segment_name,
            segment_num=segment_num,
            field_num=field_num,
            repeat_num=repetition,
            component_num=component,
            subcomponent_num=subcomponent,
        )
    except (KeyError, IndexError):
        return ""
    return str(value).strip()


def raw_field(message: hl7.Message, ref: str, *, segment_num: int = 1) -> str:
    """The field as sent, still escaped, with its repetitions; '' when absent."""
    segment_name, field_num = split_field_ref(ref)
    try:
        segment = message.segments(segment_name)[segment_num - 1]
    except (KeyError, IndexError):
        return ""
    if field_num >= len(segment):
        return ""
    return str(segment[field_num])


def get_repetition_count(message: hl7.Message, ref: str, *, segment_num: int = 1) -> int:
    """How many repetitions the field holds (0 when it is empty or absent)."""
    text = raw_field(message, ref, segment_num=segment_num)
    return len(text.split(message.separators[2])) if text else 0


# The escape sequences python-hl7 decodes without complaint (HL7 v2
# chapter 2.7): separators, highlighting, formatting with an optional
# count, and hex data in whole bytes. \Z..\ (local), \C..\ and \M..\
# (character sets) are not decoded, so they count as malformed here.
# python-hl7 decodes a formatting escape as ``int(text after the three
# characters)``, which also takes a sign, spaces and underscores
# (``\.in+999999999\``, ``\.sp 999999999\``, ``\.sp99_999_999\``) and raises on
# anything else (``\.spx\``). So a formatting directive is accepted only as
# the directive and 0 to 2 ASCII digits and nothing more (HL7 sets no maximum;
# two digits are this project's policy). The spec's signed counts such as
# ``\.in+4\`` are refused too, for now.
_DIRECTIVE_RE = re.compile(r"\.(?:br|sp|in|ti|sk|ce|fi|nf)[0-9]{0,2}")
_DIRECTIVE_NAMES = frozenset({".br", ".sp", ".in", ".ti", ".sk", ".ce", ".fi", ".nf"})
# Characters one repeat decodes to, as python-hl7 maps them.
_DIRECTIVE_WIDTH = {".br": 1, ".sp": 1, ".fi": 0, ".nf": 0, ".in": 4, ".ti": 4, ".sk": 1, ".ce": 1}


def _leaf_chars(leaf: str, esc: str) -> int:
    """The characters ``leaf`` (text with no field, repetition, component or
    subcomponent separator) decodes to, at most; raise HL7ParseError for a
    formatting escape that is not a directive and 0 to 2 digits."""
    parts = leaf.split(esc)
    total = len(parts[0])
    for n in range(1, len(parts)):
        part = parts[n]
        if n % 2 == 0:
            total += len(part)  # text between two sequences
            continue
        if n == len(parts) - 1:
            total += len(part) + 1  # an escape with no closing one: not a sequence
            continue
        if part[:3] in _DIRECTIVE_NAMES:
            if _DIRECTIVE_RE.fullmatch(part) is None:
                raise HL7ParseError("not accepted: escape sequence repeat count out of range")
            total += _DIRECTIVE_WIDTH[part[:3]] * (int(part[3:]) if len(part) > 3 else 1)
        else:
            total += len(part)  # a bound: every other sequence decodes to no more than it is
    return total


def check_escape_bounds(normalized: str, message: hl7.Message) -> None:
    """Refuse a message whose formatting escapes python-hl7 could not decode
    safely (see ``_DIRECTIVE_RE``) or would decode to more than
    ``MAX_FIELD_CHARS`` in a field or ``MAX_DECODED_CHARS`` in the message.
    Reads the text the way python-hl7 unescapes it: each leaf, the text between
    field, repetition, component and subcomponent separators, on its own."""
    esc = message.esc
    if not esc or esc not in normalized:
        return
    field_sep, rep_sep, comp_sep, sub_sep = (
        message.separators[1],
        message.separators[2],
        message.separators[3],
        message.separators[4],
    )
    if len({esc, field_sep, rep_sep, comp_sep, sub_sep}) != 5:
        raise HL7RefusedError("MSH-2 is not four or five distinct punctuation characters")
    leaf_split = re.compile("[" + re.escape(rep_sep + comp_sep + sub_sep) + "]")
    total = 0
    for line in normalized.split("\r"):
        if esc not in line:
            total += len(line)
            continue
        for fld in line.split(field_sep):
            if esc not in fld:
                size = len(fld) + 1
            else:
                # python-hl7 unescapes a leaf (``get_field``), the mappers a
                # whole repetition (``FieldReader.text``) and the malformed
                # check reads the whole field: bound the text at every level.
                leaves = sum(_leaf_chars(leaf, esc) for leaf in leaf_split.split(fld))
                reps = sum(_leaf_chars(r, esc) for r in fld.split(rep_sep))
                size = max(leaves, reps, _leaf_chars(fld, esc)) + 1
            if size > MAX_FIELD_CHARS:
                raise HL7RefusedError(f"a field decodes to more than {MAX_FIELD_CHARS} characters")
            total += size
        if total > MAX_DECODED_CHARS:
            raise HL7RefusedError(
                f"the message decodes to more than {MAX_DECODED_CHARS} characters"
            )


_ESCAPE_OK = re.compile(r"[FRSTEHN]|\.(?:br|sp|in|ti|sk|ce|fi|nf)[0-9]{0,2}|X(?:[0-9A-Fa-f]{2})+")


def has_malformed_escape(raw: str, esc: str) -> bool:
    """True when ``raw`` (a field as sent) holds an escape sequence that is
    unterminated, empty or one python-hl7 cannot decode. python-hl7 logs
    those with the whole field value, so callers refuse them first."""
    if not esc or esc not in raw:
        return False
    parts = raw.split(esc)
    if len(parts) % 2 == 0:  # an escape character with no closing one
        return True
    return any(not _ESCAPE_OK.fullmatch(p) for p in parts[1::2])


def pick_mrn_repetition(types: list[str]) -> int | None:
    """Which PID-3 repetition holds the medical record number.

    ``types`` is PID-3 component 5 (identifier type code) of each
    repetition, in order. With no type code anywhere, the first repetition
    is the MRN, as before. When any repetition carries a type code, the
    first one typed MR is the MRN, and None (refuse) when none is: a typed
    list without MR names no medical record number to key a patient on.
    """
    if not types:
        return None
    if not any(types):
        return 1
    for n, code in enumerate(types, start=1):
        if code == "MR":
            return n
    return None


def get_segment_count(message: hl7.Message, segment_name: str) -> int:
    try:
        return len(message.segments(segment_name))
    except KeyError:
        return 0


def get_message_type(message: hl7.Message) -> str:
    """Return 'TYPE^TRIGGER' (e.g. 'ORU^R01'), or 'ACK' for bare ACKs."""
    msg_type = get_field(message, "MSH-9", component=1)
    trigger = get_field(message, "MSH-9", component=2)
    if not msg_type:
        return ""
    return f"{msg_type}^{trigger}" if trigger else msg_type


def get_control_id(message: hl7.Message) -> str:
    return get_field(message, "MSH-10")


# An identifier (MSH-10, MSA-2) and an ACK code are read with separator and
# hex escapes only. Neither decodes longer than it was sent, so a reply cannot
# make the reader allocate past the frame size, as a formatting escape such
# as \.sp99999999\ would, and a malformed one cannot raise.
_ID_ESCAPE_OK = re.compile(r"[FRSTE]|X(?:[0-9A-Fa-f]{2})+")


def bounded_field(
    message: hl7.Message, ref: str, *, component: int = 1, segment_num: int = 1
) -> str | None:
    """``get_field`` for a field whose escapes are all separator or hex
    escapes. None when it holds any other escape, a malformed one, or hex
    that is not text (decoded to a replacement character, it would make
    distinct values equal)."""
    raw = raw_field(message, ref, segment_num=segment_num)
    esc = message.esc
    if esc and esc in raw:
        parts = raw.split(esc)
        if len(parts) % 2 == 0 or not all(_ID_ESCAPE_OK.fullmatch(p) for p in parts[1::2]):
            return None
    try:
        value = get_field(message, ref, component=component, segment_num=segment_num)
    except ValueError:
        return None
    if esc and esc in raw and "\ufffd" in value:
        return None
    return value


def normalize_control_id(value: str) -> str:
    """A control id in the form an ACK can carry back: control characters
    dropped (``ack_value`` drops them from the echo) and the ends trimmed (the
    reader of the echo trims). Sender and listener compare this form."""
    return "".join(c for c in value if unicodedata.category(c) != "Cc").strip()


# A control id is a short token; a longer MSH-10 names none.
MAX_CONTROL_ID_CHARS = 200


def control_id_of(raw: bytes) -> str:
    """MSH-10 of a frame, normalized (``normalize_control_id``), or '' when
    there is no readable one. The frame is read as the listener reads it: line
    ends become CR and leading whitespace is skipped (python-hl7 strips it).
    Only the MSH segment is decoded, up to a second header on its line (the
    one ``check_one_message`` counts: a message type at its MSH-9), and
    strictly, so a message whose body is broken or not UTF-8 still names its
    control id, but an MSH that is not UTF-8 names none: replacement characters
    would make distinct ids equal.
    An escape other than a separator or hex escape names none either. Sender
    and listener both use this, so they agree."""
    text = raw.decode("utf-8", errors="surrogateescape")
    text = text.replace("\r\n", "\r").replace("\n", "\r").lstrip()
    first = text.split("\r", 1)[0]
    if not first.startswith("MSH"):
        return ""
    if len(first) > 3 and first[3] in _PUNCTUATION:
        # A second message on this line (a missing CR) must not lend its fields.
        later = [n for n in header_starts(first, first[3]) if n > 0]
        if later:
            first = first[: later[0]]
    # Only MSH-10 is read: keep the first ten fields (a line of a million field
    # separators is never parsed) and name no id for a longer one.
    if len(first) > 3:
        parts = first.split(first[3], 10)
        if len(parts) > 9 and len(parts[9]) > MAX_CONTROL_ID_CHARS:
            return ""
        first = first[3].join(parts[:10])
    try:
        first.encode("utf-8")  # a lone surrogate is a byte that was not UTF-8
        # Not parse_hl7: a second message joined onto this line must not hide
        # the first one's id, which a refusal can then echo.
        value = bounded_field(
            _parse_checked(normalize_segments(first), bound_escapes=False), "MSH-10"
        )
    except (HL7ParseError, UnicodeError, ValueError, IndexError, KeyError):
        return ""
    return normalize_control_id(value) if value is not None else ""


def get_facilities(message: hl7.Message) -> tuple[str, str]:
    """(sending facility MSH-4, receiving facility MSH-6)."""
    return get_field(message, "MSH-4"), get_field(message, "MSH-6")


def get_version(message: hl7.Message) -> str:
    return get_field(message, "MSH-12") or "2.3"


def _segment_field(
    segments: Any, number: int, field_num: int, *, repetition: int = 1, component: int = 1
) -> str:
    """``get_field`` on segment ``number`` of ``segments`` (a message's segments
    of one id, fetched once). A loop over a message's segments uses this, not
    ``get_field``, which scans every segment of the message at each call."""
    try:
        value = segments(number).extract_field(number, field_num, repetition, component, None)
    except (KeyError, IndexError):
        return ""
    return str(value).strip()


def get_mrn(message: hl7.Message) -> str | None:
    """PID-3 component 1 of the repetition ``pick_mrn_repetition`` chooses:
    '' when PID-3 is empty, None when PID-3 is typed and holds no MR."""
    reps = get_repetition_count(message, "PID-3")
    if reps == 0:
        return ""
    try:
        pid = message.segments("PID")
    except KeyError:
        return ""
    types = [_segment_field(pid, 1, 3, repetition=n, component=5) for n in range(1, reps + 1)]
    chosen = pick_mrn_repetition(types)
    if chosen is None:
        return None
    return _segment_field(pid, 1, 3, repetition=chosen, component=1)


def collect_obx_text(message: hl7.Message) -> str:
    """Join the text of all TX/FT/ST OBX segments, one line per segment."""
    try:
        obx = message.segments("OBX")
    except KeyError:
        return ""
    lines: list[str] = []
    for i in range(1, len(obx) + 1):
        if _segment_field(obx, i, 2) in ("TX", "FT", "ST", ""):
            text = _segment_field(obx, i, 5)
            if text:
                lines.append(text)
    return "\n".join(lines)
