"""The second-header scan: a value shaped like a header, the file split, and
the cost of both on a hostile frame."""

from __future__ import annotations

import time

import pytest

from hl7bridge.explain import split_messages
from hl7bridge.ingest.parser import (
    HL7RefusedError,
    check_one_message,
    control_id_of,
    get_control_id,
    header_starts,
    normalize_segments,
    parse_hl7,
    starts_message,
)

FIRST = "MSH|^~\\&|RIS|HOSPA|EHR|BAYIMG|20261014093000||ORU^R01|MSG00001|P|2.3"

# A header whose MSH-5 and MSH-6 read ``MSH|!@#$``: a value, not a second message.
VALUE_LIKE_A_HEADER = [
    ("MSH|^~\\&|A|MSH|!@#$|D|2026||ADT^A04|C1|P|2.5", "C1"),
    ("MSH|^~\\&|MSH|!@#$|B|C|2026||ADT^A04|C1|P|2.5", "C1"),
    ("MSH|^~\\&|ADT|HOSPA|MSH|!@#$|20261007080000||ADT^A04|SMPA0001|T|2.3", "SMPA0001"),
    # inside the id: the id is C1MSH, as 0.6.0 reads it
    ("MSH|^~\\&|A|B|C|D|E||ADT^A04|C1MSH|!@#$|2.5", "C1MSH"),
]


@pytest.mark.parametrize(("text", "expected"), VALUE_LIKE_A_HEADER)
def test_control_id_of_reads_msh_10_past_a_value_shaped_like_a_header(text, expected):
    assert control_id_of((text + "\r").encode()) == expected
    assert get_control_id(parse_hl7(text + "\r")) == expected  # the listener's reading


@pytest.mark.parametrize(
    ("line", "starts"),
    [
        ("MSH|^~\\&|A|B", True),
        ("MSH|^~\\&|", True),
        ("MSH#^~\\&#A", True),
        ("MSH|!@#$%|A", True),
        ("MSH|^~\\&", False),  # no closing separator
        ("MSH: note", False),
        ("MSHIP note", False),
        ("MSH\x00x", False),
        ("MSH\x7fx", False),
        ("MSH\udcffx", False),
        ("MSH|^^~&|A", False),  # a repeated encoding character
        ("MSH|^~&|A", False),  # three characters
        ("MSH|^~\\&%@|A", False),  # six characters
        ("MSH", False),
        ("MSH|", False),
        ("MSH é^~\\&é", False),
        ("MSH ^~\\& ", False),  # a space is not a separator
    ],
)
def test_starts_message_needs_the_full_header_shape(line, starts):
    assert starts_message(line) is starts


_FRAME_BYTES = 1_000_000
_SMALL_BYTES = _FRAME_BYTES // 4
_CEILING_SECONDS = 20.0


def _scan(text: str) -> tuple[float, list[int]]:
    """Time the scan alone (not python-hl7's parse of the same text)."""
    start = time.perf_counter()
    found = header_starts(text, "|")
    return time.perf_counter() - start, found


def _assert_linear(build) -> None:
    """``build(size)`` makes a text of about ``size`` characters. The scan of
    four times the text must take under eight times as long (a quadratic scan
    takes sixteen), and under a generous absolute ceiling."""
    # Best of three per size, so one stall on a busy runner does not fail it.
    small_text, big_text = build(_SMALL_BYTES), build(_FRAME_BYTES)
    small_elapsed, small_found = min(_scan(small_text) for _ in range(3))
    big_elapsed, big_found = min(_scan(big_text) for _ in range(3))
    assert small_found == [0]
    assert big_found == [0]
    assert big_elapsed < 8 * max(small_elapsed, 0.05), (small_elapsed, big_elapsed)
    assert big_elapsed < _CEILING_SECONDS, big_elapsed


def test_the_scan_is_linear_for_header_shaped_values_on_one_line():
    """``NTE|1||`` and a header shape, 62,500 times on one line (1 MB at 16
    characters a repetition): each candidate is read for its message type and
    none may rescan the rest."""

    def build(size: int) -> str:
        return FIRST + "\r" + "NTE|1||MSH|!@#$|" * (size // 16) + "\r"

    text = build(_FRAME_BYTES)
    assert len(text) >= _FRAME_BYTES
    _assert_linear(build)
    # One message, a long NTE: but a segment of 250,000 fields is over the field
    # cap, so the message is refused (the control id is still read from MSH).
    with pytest.raises(HL7RefusedError, match=r"separators|fields"):
        parse_hl7(text)
    assert control_id_of(text.encode()) == "MSG00001"


def test_the_scan_is_linear_for_near_miss_headers():
    """Headers whose message type is one character short, back to back, and
    headers with six short fields and no type."""
    near = "MSH|!@#$|a|b|c|d|e||ORU!R0|"
    for unit in (near, "MSH|!@#$|" + "|".join(["xxx"] * 6) + "|"):
        _assert_linear(lambda size, unit=unit: FIRST + "\r" + unit * (size // len(unit)) + "\r")
    one_line = FIRST + near * (_FRAME_BYTES // len(near))  # the line the listener cuts
    assert header_starts(one_line, "|") == [0]
    assert control_id_of(one_line.encode()) == "MSG00001"


def test_a_message_with_a_damaged_header_joins_the_message_before_it():
    """Documented limit: ``MSH|^~&|`` (three encoding characters) and a doubled
    backslash are not split points, so that message is read as part of the one
    before it, which is refused (more than one MSH), and the message that
    follows is number 2, not 3."""
    good = FIRST + "\r"
    second = "MSH|^~\\&|RIS|HOSPA|EHR|BAYIMG|20261014093000||ORU^R01|MSG00002|P|2.3\r"
    third = FIRST.replace("MSG00001", "MSG00003") + "\r"
    for damaged in (
        second.replace("^~\\&", "^~&"),
        second.replace("^~\\&", "^~\\\\&"),
    ):
        messages = split_messages(good + damaged + third)
        assert len(messages) == 2
        with pytest.raises(HL7RefusedError, match="more than one MSH"):
            check_one_message(normalize_segments(messages[0]))
        check_one_message(normalize_segments(messages[1]))
        assert get_control_id(parse_hl7(messages[1])) == "MSG00003"
