"""Escape sequence repeat counts are bounded for every field."""

from __future__ import annotations

import time
import tracemalloc

import pytest

from hl7bridge.errors import HL7ParseError
from hl7bridge.ingest.parser import get_field, has_malformed_escape, parse_hl7, parse_reply

_MSH = "MSH|^~\\&|A|B|C|D|20260101||ORU^R01|X1|P|2.5"


def _msg(obx5: str) -> str:
    return "\r".join([_MSH, "PID|1||123^^^H^MR||DOE^J", f"OBX|1|ST|1^T||{obx5}"]) + "\r"


@pytest.mark.parametrize(
    "seq", ["\\.sp999999999\\", "\\.in999999999\\", "\\.br1000\\", "\\.ti123\\"]
)
def test_huge_count_refused_fast_without_allocating(seq: str) -> None:
    raw = _msg(seq)
    assert len(seq) <= 20
    tracemalloc.start()
    t0 = time.perf_counter()
    with pytest.raises(HL7ParseError):
        parse_hl7(raw)
    with pytest.raises(HL7ParseError):
        parse_reply(raw)
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert elapsed < 1.0
    assert peak < 5_000_000


def test_huge_count_refused_in_any_field() -> None:
    raw = _MSH.replace("|D|", "|\\.sp999999999\\|") + "\r"
    with pytest.raises(HL7ParseError):
        parse_hl7(raw)


def test_small_counts_still_accepted() -> None:
    for seq in ("\\.sp\\", "\\.sp2\\", "\\.in99\\", "\\.br\\"):
        message = parse_hl7(_msg(f"a{seq}b"))
        assert get_field(message, "OBX-5")


def test_malformed_check_rejects_long_counts() -> None:
    assert has_malformed_escape("\\.sp100\\", "\\")
    assert not has_malformed_escape("\\.sp99\\", "\\")
