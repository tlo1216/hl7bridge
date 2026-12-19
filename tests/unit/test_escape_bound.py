"""Formatting escape counts, segment and repetition counts and decoded length
are bounded for every field, on the inbound path; a reply is read as before."""

from __future__ import annotations

import time
import tracemalloc

import pytest

from hl7bridge.errors import HL7ParseError
from hl7bridge.ingest import parser
from hl7bridge.ingest.parser import (
    HL7RefusedError,
    bounded_field,
    collect_obx_text,
    control_id_of,
    get_field,
    get_mrn,
    has_malformed_escape,
    parse_hl7,
    parse_reply,
)

_MSH = "MSH|^~\\&|A|B|C|D|20260101||ORU^R01|X1|P|2.5"


def _msg(obx5: str) -> str:
    return "\r".join([_MSH, "PID|1||123^^^H^MR||DOE^J", f"OBX|1|ST|1^T||{obx5}"]) + "\r"


def _sequence(text: str) -> str:
    return "\\" + text + "\\"


# Each of these made python-hl7 build gigabytes (int() takes a sign, spaces and
# underscores) or raise ValueError (an internal_error): all are parse errors.
_REFUSED = [
    "in+999999999",
    "sp 999999999",
    "sp99_999_999",
    "spx",
    "in-5",
    "br+1",
    "sp 5",
    "sp5 ",
    "sp999999999",
    "in999999999",
    "br1000",
    "ti123",
    "sp\u0663",  # an Arabic-Indic digit: int() reads it
    "sp1_0",
    "ce\u00b2",
]


@pytest.mark.parametrize("body", _REFUSED)
def test_bad_count_refused_fast_without_allocating(body: str) -> None:
    raw = _msg(_sequence("." + body))
    assert len(raw) < 200
    tracemalloc.start()
    t0 = time.perf_counter()
    with pytest.raises(HL7ParseError):
        parse_hl7(raw)
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert elapsed < 1.0
    assert peak < 5_000_000


@pytest.mark.parametrize("body", ["in+999999999", "sp 999999999", "sp99_999_999", "spx"])
def test_the_four_probes_are_parse_errors_not_internal_errors(body: str) -> None:
    # parse_hl7 raises only HL7ParseError (never ValueError), whatever the field.
    for raw in (
        _msg(_sequence("." + body)),
        _MSH.replace("|D|", "|" + _sequence("." + body) + "|"),
    ):
        with pytest.raises(HL7ParseError):
            parse_hl7(raw + "\r")


@pytest.mark.parametrize("sep", ["^", "~", "&"])
def test_refused_inside_every_separator_level(sep: str) -> None:
    raw = _msg(f"a{sep}b{sep}" + _sequence(".in+999999999"))
    with pytest.raises(HL7ParseError):
        parse_hl7(raw)


def test_bad_count_refused_in_any_field() -> None:
    raw = _MSH.replace("|D|", "|\\.sp999999999\\|") + "\r"
    with pytest.raises(HL7ParseError):
        parse_hl7(raw)


def test_a_sequence_split_by_a_separator_is_not_one_sequence() -> None:
    # python-hl7 unescapes each component on its own: this holds no complete
    # sequence, so it decodes to nothing harmful and is read as before.
    message = parse_hl7(_msg("a\\.in+99^99\\b"))
    assert get_field(message, "OBX-5").startswith("a")  # the tail is kept or dropped by version


@pytest.mark.parametrize("body", ["sp", "sp2", "in99", "br", "ti0", "fi", "nf", "sk5", "ce10"])
def test_small_counts_still_accepted(body: str) -> None:
    message = parse_hl7(_msg(f"a{_sequence('.' + body)}b"))
    assert get_field(message, "OBX-5")


def test_other_escapes_still_accepted() -> None:
    message = parse_hl7(_msg("a\\F\\b\\T\\c\\X41\\d\\.in2\\e"))
    assert "A" in get_field(message, "OBX-5")


def test_signed_counts_stay_refused() -> None:
    # The spec's own example (\.in+4\) is refused for now: Tom decides.
    with pytest.raises(HL7ParseError):
        parse_hl7(_msg("\\.in+4\\"))


def test_malformed_check_rejects_long_counts() -> None:
    assert has_malformed_escape("\\.sp100\\", "\\")
    assert has_malformed_escape("\\.sp\u0663\\", "\\")
    assert not has_malformed_escape("\\.sp99\\", "\\")


def test_reply_with_a_long_count_is_read() -> None:
    # A third party's ACK is read through raw_field and bounded_field, which
    # decode no formatting escape: it is not refused for a long count.
    ack = (
        "MSH|^~\\&|R|F|A|B|20260101||ACK|C1|P|2.5\r"
        "MSA|AA|X1|text \\.sp999999999\\ and \\.in+99999\\\r"
    )
    message = parse_reply(ack)
    assert bounded_field(message, "MSA-1") == "AA"
    assert bounded_field(message, "MSA-3") is None
    assert control_id_of(ack.replace("|C1|", "|C\\.sp9999\\1|").encode()) == ""


def test_control_id_survives_a_bad_count_elsewhere() -> None:
    raw = _msg("\\.sp999999999\\").replace("|X1|", "|CTL7|").encode()
    assert control_id_of(raw) == "CTL7"


# Segment, repetition and decoded-length caps.


def test_segment_cap_refuses_before_any_field_is_read() -> None:
    body = "".join(f"OBX|{n}|ST|1^T||x\r" for n in range(parser.MAX_SEGMENTS))
    start = time.perf_counter()
    with pytest.raises(HL7RefusedError, match="segments"):
        parse_hl7(_MSH + "\r" + body)
    assert time.perf_counter() - start < 2.0


def test_a_message_at_the_segment_cap_reads_in_linear_time() -> None:
    n = parser.MAX_SEGMENTS - 2
    body = "".join(f"OBX|{i}|ST|1^T||line {i}\r" for i in range(n))
    message = parse_hl7(_MSH + "\rPID|1||123^^^H^MR\r" + body)
    start = time.perf_counter()
    text = collect_obx_text(message)
    assert time.perf_counter() - start < 5.0
    assert text.count("\n") == n - 1


def test_collect_obx_text_unchanged() -> None:
    raw = "\r".join(
        [
            _MSH,
            "OBX|1|ST|1^T||first",
            "OBX|2|NM|1^T||5",
            "OBX|3|TX|1^T||sec\\.br\\ond",
            "OBX|4|ST|1^T||",
        ]
    )
    assert collect_obx_text(parse_hl7(raw + "\r")) == "first\nsec\rond"


def test_get_mrn_unchanged() -> None:
    raw = "\r".join([_MSH, "PID|1||1^^^X^PI~2^^^H^MR||DOE^J"]) + "\r"
    assert get_mrn(parse_hl7(raw)) == "2"
    assert get_mrn(parse_hl7(_MSH + "\rPID|1||\r")) == ""


def test_repetition_cap() -> None:
    limit = parser.MAX_REPETITIONS
    ok = "~".join("1" for _ in range(limit))
    parse_hl7(f"{_MSH}\rPID|1||{ok}\r")
    with pytest.raises(HL7RefusedError, match="repeats"):
        parse_hl7(f"{_MSH}\rPID|1||{ok}~1\r")


def test_decoded_length_cap_per_field() -> None:
    # 140,000 sequences of seven bytes decode to 55 million characters.
    raw = _msg("\\.in99\\" * 140_000)
    assert len(raw) < parser.MAX_FIELD_CHARS
    tracemalloc.start()
    with pytest.raises(HL7RefusedError, match="decodes to more than"):
        parse_hl7(raw)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 20_000_000


def test_decoded_length_cap_per_message() -> None:
    # Many fields, each under the field cap, together over the message cap.
    per_field = "\\.in99\\" * 2_000  # 792,000 characters
    fields = "|".join([per_field] * 6)
    with pytest.raises(HL7RefusedError, match="message decodes"):
        parse_hl7(f"{_MSH}\rZZZ|{fields}\r")


def test_a_long_plain_report_is_accepted() -> None:
    text = "x" * 900_000
    assert len(get_field(parse_hl7(_msg(text)), "OBX-5")) == 900_000
