"""Parser wrapper: spec-positional addressing, single unescape, loud failures."""

import pytest

from hl7bridge.errors import HL7ParseError
from hl7bridge.ingest.parser import (
    check_segment_ids,
    check_wrappers,
    collect_obx_text,
    control_id_of,
    get_control_id,
    get_facilities,
    get_field,
    get_message_type,
    get_segment_count,
    get_version,
    normalize_segments,
    parse_hl7,
    split_field_ref,
)

from ..blanklines import (
    BATCH_LED_JOINS,
    BEFORE_MSH,
    ONLY_TERMINATORS,
    TWO_MESSAGE_JOINS,
    UNDETECTED_JOINS,
    VARIANTS,
    with_blank_lines,
)

# A refused pair: a second MSH, or a segment that does not start with an id.
REFUSED_JOIN = "more than one MSH segment|segment [0-9]+ does not start with a segment id"
BATCH = "batch and file wrappers .BHS, BTS, FHS, FTS. are not supported"


def _tail(component: str, sep: str = "|") -> str:
    """The fields of a header after its MSH-2, with a message type at MSH-9
    (what a second header has to hold); ``component`` is its separator."""
    return sep.join(
        ["RIS", "HOSPA", "EHR", "BAYIMG", "20261014", "", f"ORU{component}R01", "MSG00002", "P"]
    )


ORU = (
    "MSH|^~\\&|RIS|HOSPA|EHR|BAYIMG|20261014093000||ORU^R01|MSG00001|P|2.3\r"
    "PID|1||123456^^^HOSPA^MR~999888^^^STATE^SS||ZZZTEST^ALPHA||19700101|F\r"
    "ORC|RE|PLACER1|FILLER1\r"
    "OBR|1|ORD123|ACC987654|71250^CT CHEST WO CONTRAST^C4|||20261014080000"
    "|||||||||1234^READER^SYNTH||||||20261014092500||CT|F\r"
    "OBX|1|TX|IMPRESSION||Tom \\T\\ Jerry: no acute findings.||||||F\r"
    "OBX|2|TX|IMPRESSION||Second line.||||||F\r"
)


def test_msh_fields_use_spec_positions():
    m = parse_hl7(ORU)
    assert get_message_type(m) == "ORU^R01"
    assert get_control_id(m) == "MSG00001"
    assert get_facilities(m) == ("HOSPA", "BAYIMG")
    assert get_version(m) == "2.3"


def test_field_addressing_and_components():
    m = parse_hl7(ORU)
    assert get_field(m, "OBR-3") == "ACC987654"
    assert get_field(m, "ORC-3") == "FILLER1"
    assert get_field(m, "OBR-4", component=2) == "CT CHEST WO CONTRAST"
    assert get_field(m, "PID-3", repetition=2, component=1) == "999888"
    assert get_field(m, "OBR-25") == "F"


def test_absent_fields_return_empty_string():
    m = parse_hl7(ORU)
    assert get_field(m, "OBR-18") == ""
    assert get_field(m, "ZZZ-1") == ""  # absent segment
    assert get_field(m, "PID-3", repetition=5) == ""


def test_unescape_happens_exactly_once():
    m = parse_hl7(ORU)
    # \T\ must decode to '&' and never be double-processed.
    assert get_field(m, "OBX-5") == "Tom & Jerry: no acute findings."


def test_collect_obx_text_joins_lines():
    m = parse_hl7(ORU)
    assert collect_obx_text(m) == "Tom & Jerry: no acute findings.\nSecond line."


def test_newline_variants_normalized():
    m = parse_hl7(ORU.replace("\r", "\n"))
    assert get_control_id(m) == "MSG00001"
    m = parse_hl7(ORU.replace("\r", "\r\n"))
    assert get_control_id(m) == "MSG00001"


@pytest.mark.parametrize("variant", sorted(VARIANTS))
def test_empty_segment_lines_are_skipped(variant):
    text = with_blank_lines(variant, ORU)
    assert normalize_segments(text) == normalize_segments(ORU)
    m = parse_hl7(text)
    assert str(m) == str(parse_hl7(ORU))
    assert get_control_id(m) == "MSG00001"
    assert get_message_type(m) == "ORU^R01"
    assert get_field(m, "PID-5", component=2) == "ALPHA"
    assert get_segment_count(m, "OBX") == 2
    assert collect_obx_text(m) == "Tom & Jerry: no acute findings.\nSecond line."


def test_only_empty_lines_are_dropped():
    # A line of spaces is not empty, and an escaped CR is data.
    kept = "MSH|^~\\&|A\r \rPID|1\rOBX|1|TX|||A\\X0D\\\\X0D\\B\r"
    assert normalize_segments(kept) == kept
    assert get_field(parse_hl7(kept), "OBX-5") == "A\r\rB"


@pytest.mark.parametrize("join", sorted(TWO_MESSAGE_JOINS))
def test_two_messages_in_one_payload_are_refused(join):
    with pytest.raises(HL7ParseError, match=REFUSED_JOIN):
        parse_hl7(TWO_MESSAGE_JOINS[join](ORU, ORU.replace("MSG00001", "MSG00002")))


@pytest.mark.parametrize("join", sorted(UNDETECTED_JOINS))
def test_a_missing_cr_plus_a_damaged_second_header_is_a_known_gap(join):
    """Documented in the CHANGELOG: the second message is read as part of the
    first. If this starts to fail, the gap is closed: move the case to
    TWO_MESSAGE_JOINS and drop it from the CHANGELOG list."""
    text = UNDETECTED_JOINS[join](ORU, ORU.replace("MSG00001", "MSG00002"))
    assert get_control_id(parse_hl7(text)) == "MSG00001"


@pytest.mark.parametrize("where", sorted(BEFORE_MSH))
def test_whitespace_before_an_msh_does_not_hide_it(where):
    first, second = BEFORE_MSH[where]
    with pytest.raises(HL7ParseError, match=REFUSED_JOIN):
        parse_hl7(first + ORU + second + ORU.replace("MSG00001", "MSG00002"))
    assert get_control_id(parse_hl7(first + ORU)) == "MSG00001"


def test_a_second_header_with_other_encoding_characters_is_refused():
    """The header is read from the first message, whatever its MSH-2 holds."""
    first = ORU.replace("MSH|^~\\&", "MSH|#$!*").replace("ORU^R01", "ORU#R01", 1)
    second = first.replace("MSG00001", "MSG00002")
    assert get_control_id(parse_hl7(first)) == "MSG00001"
    with pytest.raises(HL7ParseError, match="more than one MSH segment"):
        parse_hl7(first.rstrip("\r") + second)


@pytest.mark.parametrize(
    "second_msh",
    [
        "MSH|^~\\|RIS|HOSPA",  # three encoding characters
        "MSH|^~\\&%!|RIS|HOSPA",  # six
        "MSH|^^~\\|RIS",  # a repeated one
        "MSH#^~\\&#RIS#HOSPA",  # another field separator
        "MSH|RIS|HOSPA",  # no encoding characters
        "MSH\x00^~\\&\x00RIS",  # NUL as the separator
    ],
)
def test_a_second_msh_segment_is_refused_whatever_its_header_holds(second_msh):
    """A segment that starts with MSH is a second message, header or not."""
    with pytest.raises(HL7ParseError, match=r"more than one MSH segment|does not start"):
        parse_hl7(ORU + second_msh + "\r")
    with pytest.raises(HL7ParseError, match="more than one MSH segment"):
        parse_hl7(ORU + second_msh.replace("\x00", "$") + "\r")


def test_a_second_message_with_other_encoding_characters_is_refused():
    """Its header differs from the first, but it starts a segment line."""
    second = ORU.replace("MSH|^~\\&", "MSH|#$!*").replace("MSG00001", "MSG00002")
    with pytest.raises(HL7ParseError, match="more than one MSH segment"):
        parse_hl7(ORU + second)


@pytest.mark.parametrize(
    "text",
    [
        "\ufeff" + ORU,
        "\x00" + ORU,
        "\x00MSH|^~\\&|A\r",
        "MS\x00H|^~\\&|A\r",
        "msh|^~\\&|A\r",
        "MSH |^~\\&|A\r",
        "MSHA^~\\&A\r",
        "\ufeffMSH|^~\\&|A\r",
    ],
)
def test_a_segment_with_no_valid_id_is_a_parse_error(text):
    with pytest.raises(HL7ParseError, match="segment 1 does not start with a segment id"):
        parse_hl7(text)


@pytest.mark.parametrize(
    "bad", ["\x00PID|1", "pid|1", "PI|1", "PIDX|1", "P1D |1", "1ID|1", "PID 1", "P\x00D|1"]
)
def test_every_segment_id_is_checked_not_only_the_first(bad):
    text = ORU.replace("ORC|RE", bad + "\rORC|RE")
    expected = "segment 3 does not start with a segment id"
    if bad == "1ID|1":
        expected = "segment 3 does not start with a segment id"
    with pytest.raises(HL7ParseError, match=expected):
        parse_hl7(text)


def test_a_refusal_names_the_position_and_never_the_text():
    with pytest.raises(HL7ParseError) as exc:
        parse_hl7(ORU.replace("ORC|RE", "CANARY0042|RE"))
    assert "CANARY0042" not in str(exc.value) and "segment 3" in str(exc.value)


def test_a_segment_id_may_be_followed_by_nothing_and_ids_may_hold_digits():
    parse_hl7(ORU + "ZZ1\rZ99|x\r")


@pytest.mark.parametrize("batch", ["BHS", "FHS", "BTS", "FTS"])
@pytest.mark.parametrize("place", ["first", "middle", "last"])
def test_a_batch_or_file_wrapper_is_refused_with_one_error(batch, place):
    wrapper = f"{batch}|^~\\&|SENDER\r"
    text = {"first": wrapper + ORU, "middle": ORU + wrapper, "last": ORU + "\r" + wrapper}
    with pytest.raises(HL7ParseError, match=BATCH):
        parse_hl7(text[place])


@pytest.mark.parametrize("join", sorted(BATCH_LED_JOINS))
def test_a_batch_header_before_the_first_msh_is_refused_whatever_follows(join):
    first, second = ORU, ORU.replace("MSG00001", "MSG00002")
    with pytest.raises(HL7ParseError, match=BATCH):
        parse_hl7(BATCH_LED_JOINS[join](first, second))


@pytest.mark.parametrize("junk", ["", "\ufeff", "\x00", "\x1f"])
def test_a_header_with_other_encoding_characters_inside_a_value_is_refused(junk):
    """The first message's separator and four or five other distinct ASCII
    punctuation characters, then the separator again: a header."""
    second_msh = "MSH|^~\\%|" + _tail("^")
    text = ORU.replace("Second line.", "Second line." + junk + second_msh)
    with pytest.raises(HL7ParseError, match="more than one MSH segment"):
        parse_hl7(text)


@pytest.mark.parametrize("chars", ["^~\\&", "^~\\&#", "!@#$", "!@#$%", "^~\\@"])
def test_the_encoding_characters_may_number_four_or_five(chars):
    text = ORU.replace("Second line.", f"Second line.MSH|{chars}|" + _tail(chars[0]))
    with pytest.raises(HL7ParseError, match="more than one MSH segment"):
        parse_hl7(text)


@pytest.mark.parametrize(
    "chars",
    ["^~\\", "!@#", "^~\\&#$", "!@#$%^", "^~\\&%$#", "^^~\\&", "^~~\\&", "^~\\&&", "!!!!", "*****"],
)
def test_three_six_and_repeated_encoding_characters_are_not_a_header(chars):
    """Fewer than four, more than five, or a repeated one: text, not a header
    (a documented gap when the second message lost its CR)."""
    text = ORU.replace("Second line.", f"Second line.MSH|{chars}|" + _tail(chars[0]))
    assert get_control_id(parse_hl7(text)) == "MSG00001"


@pytest.mark.parametrize("chars", ["abc.", "ab12", "a^~\\", "山田太郎", "^~\\é", "^~ \\&"])
def test_only_ascii_punctuation_makes_a_header(chars):
    """Letters, digits, spaces and any non-ASCII character are not encoding
    characters, so this is text, not a second message."""
    text = ORU.replace("Second line.", f"Second line.MSH|{chars}|" + _tail("^"))
    assert get_control_id(parse_hl7(text)) == "MSG00001"


# Valid single messages a looser header rule refused: text that looks like a
# header but is not MSH, this message's own field separator and distinct ASCII
# punctuation.
_VALID_FIELD_TEXT = [
    "NTE|1||MSH@#$%!@",
    "OBX|2|ED|DOC||^AP^Octet-stream^Base64^MSH/++++/AAA",
    "PID|1||12345^^^MSH|^^^^|DOE^JOHN",
    "OBX|3|TX|T||x|****|",
    "OBX|3|TX|T||x|MSH|山田太郎|",
    "OBX|3|TX|T||MSH|محمد|",
    "OBX|3|TX|T||MSHのセグメントの",
    "OBX|3|TX|T||MSH$#%!*$",
    "OBX|3|TX|T||MSH#^~\\&#RIS#HOSPA",  # another separator: text under a | first header
    "OBX|3|TX|T||MSH$#%!*$RIS$HOSPA",
    "OBX|3|TX|T||MSH|^~\\&",  # no closing separator
    "OBX|3|TX|T||MSH||^~\\&||",  # the separator among the encoding characters
    "OBX|3|TX|T||MSH|^^^^|",  # repeated characters
]


@pytest.mark.parametrize("segment", _VALID_FIELD_TEXT)
@pytest.mark.parametrize("junk", ["", "\ufeff", "\x00"])
def test_valid_text_that_only_looks_like_a_header_is_one_message(segment, junk):
    assert not segment.startswith("MSH")  # the junk sits inside a value, never at a segment start
    text = ORU + segment.replace("MSH", junk + "MSH", 1) + "\r"
    assert get_control_id(parse_hl7(text)) == "MSG00001"


def test_a_bar_header_under_a_hash_first_header_is_text():
    """MSH-1 is ``#`` and MSH-2 ``$%!*``; ``NTE#1##MSH|^~\\&|`` is a value."""
    text = (
        "MSH#$%!*#RIS#HOSPA#EHR#BAYIMG#20261014093000##ORU$R01#MSG00001#P#2.3\rNTE#1##MSH|^~\\&|\r"
    )
    assert get_control_id(parse_hl7(text)) == "MSG00001"


def test_a_hash_header_under_a_hash_first_header_is_refused():
    text = (
        "MSH#$%!*#RIS#HOSPA#EHR#BAYIMG#20261014093000##ORU$R01#MSG00001#P#2.3\rNTE#1##MSH#$%!*#"
        + _tail("$", "#")
        + "\r"
    )
    with pytest.raises(HL7ParseError, match="more than one MSH segment"):
        parse_hl7(text)


@pytest.mark.parametrize(
    "value",
    [
        "ZMD|MSH|!@#$|",  # the header shape and nothing after it
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014",  # fewer than seven fields
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU",  # no component
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU!",  # an empty trigger event
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU!R0",  # two characters
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||oru!r01",  # lowercase
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||OR1!R01",  # a digit in the type
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORUR01",  # no component separator
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU^R01",  # ^ is not its separator
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU!r01",  # lowercase trigger
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU!R01X",  # a fourth character
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG||ORU!R01",  # the type one field early
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014|||ORU!R01",  # one field late
    ],
)
def test_a_header_shape_without_a_message_type_at_msh_9_is_a_value(value):
    """Valid separate messages that a header-shaped value must not refuse."""
    text = ORU + value + "\r"
    assert get_control_id(parse_hl7(text)) == "MSG00001"


@pytest.mark.parametrize(
    "value",
    [
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU!R01|MSG00002",
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU!R01!ORU_R01|MSG00002",
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ORU!R01",  # the field's end is the text's
        "ZMD|MSH|!@#$%|RIS|HOSPA|EHR|BAYIMG|20261014||ORU!R01|MSG00002",  # five characters
        "ZMD|MSH|!@#$|RIS|HOSPA|EHR|BAYIMG|20261014||ABC!1B2|MSG00002",  # letters, then digits
    ],
)
def test_a_header_with_a_message_type_at_msh_9_is_a_second_message(value):
    with pytest.raises(HL7ParseError, match="more than one MSH segment"):
        parse_hl7(ORU + value + "\r")


def test_the_message_type_is_read_in_the_same_segment_line():
    """Fields of the next segment line do not count towards MSH-9."""
    text = ORU + "ZMD|MSH|!@#$|RIS|HOSPA|EHR|\rZZ1|20261014||ORU!R01|MSG00002\r"
    assert get_control_id(parse_hl7(text)) == "MSG00001"


def test_a_bom_led_single_message_stays_a_parse_error():
    with pytest.raises(HL7ParseError, match="segment 1 does not start"):
        parse_hl7("\ufeff" + ORU)


@pytest.mark.parametrize(
    "second_msh",
    ["MSH|^~\\&|X|Y|Z|W|20261014||ORU^R01|MSG00002", "MSH|^~\\%|" + _tail("^")],
)
@pytest.mark.parametrize("junk", ["", "\ufeff", "\x00"])
def test_control_id_of_reads_the_first_msh_10_when_a_second_header_is_on_its_line(second_msh, junk):
    """The first message has only its MSH; the second is joined onto that
    line. The frame is refused, but its control id is still the first one's."""
    first = ORU.split("\r", 1)[0]
    assert control_id_of((first + junk + second_msh + "\r").encode()) == "MSG00001"
    with pytest.raises(HL7ParseError):
        parse_hl7(first + junk + second_msh)


def test_control_id_of_never_reads_an_id_from_a_typed_second_message():
    """The second header has a message type (ORU^R01), so it is detected and
    begins inside the first's last field: MSH-10 is cut short there and the
    frame names no id, not the second message's 20261014 or C2."""
    raw = b"MSH|^~\\&|A|BMSH|^~\\&|S|F|R|RF|20261014||ORU^R01|C2\r"
    assert control_id_of(raw) == ""


def test_control_id_of_reads_the_date_when_the_second_type_is_bare():
    """Documented limit (UNDETECTED_JOINS): MSH-9 of the second header is a bare
    ORU, so the join is not detected and MSH-10 of the first line reads
    20261014, the same value 0.6.0 returns."""
    raw = b"MSH|^~\\&|A|BMSH|^~\\&|S|F|R|RF|20261014||ORU|C2\r"
    assert control_id_of(raw) == "20261014"
    ok = b"MSH|^~\\&|A|B|C|D|E||ORU|C1|P|2.3|MSH|^~\\&|S|F|R|RF|20261014||ORU|C2\r"
    assert control_id_of(ok) == "C1"


def test_control_id_of_is_still_empty_for_an_unreadable_msh():
    assert control_id_of(b"MSH|^~\\&|X\r") == ""
    assert control_id_of(b"BHS|^~\\&|X\r" + ORU.encode()) == ""
    assert control_id_of(b"\x00" + ORU.encode()) == ""


@pytest.mark.parametrize("raw", ["MSH", "MSH|^~", "MSH|^~\\"])
def test_a_text_shorter_than_a_header_is_left_to_the_parse(raw):
    try:
        parse_hl7(raw)
    except HL7ParseError as exc:
        assert "more than one" not in str(exc)


def test_the_header_escaped_in_a_value_is_not_a_second_message():
    """A value cannot hold a bare field separator, so this is just text."""
    text = ORU.replace("no acute findings", "the header MSH\\F\\^~\\E\\T\\ is text")
    assert get_control_id(parse_hl7(text)) == "MSG00001"


@pytest.mark.parametrize("raw", ONLY_TERMINATORS)
def test_a_message_of_only_terminators_is_empty(raw):
    with pytest.raises(HL7ParseError, match="empty message"):
        parse_hl7(raw)


@pytest.mark.parametrize("bad", ["", "   ", "garbage with no segments", "XYZ|1|2\r"])
def test_unparseable_raises(bad):
    with pytest.raises(HL7ParseError):
        parse_hl7(bad)


def test_split_field_ref():
    assert split_field_ref("OBR-3") == ("OBR", 3)
    assert split_field_ref("MSH-10") == ("MSH", 10)
    with pytest.raises(ValueError, match="bad HL7 field reference"):
        split_field_ref("OBR3")


@pytest.mark.parametrize("lead", [" ", "\t", "  "])
def test_only_the_first_segment_loses_its_leading_whitespace(lead):
    """python-hl7 strips the start of the whole message only, so a segment
    that starts with whitespace is no segment with that id."""
    spaced = ORU.replace("\rOBX|1|", "\r" + lead + "OBX|1|")
    assert spaced != ORU
    with pytest.raises(HL7ParseError, match="segment 5 does not start with a segment id"):
        parse_hl7(spaced)
    assert get_control_id(parse_hl7(lead + ORU)) == "MSG00001"
    assert get_control_id(parse_hl7(lead + "\r" + ORU)) == "MSG00001"


def test_a_line_of_only_whitespace_is_skipped_not_an_id():
    assert get_segment_count(parse_hl7(ORU.replace("\rORC|", "\r \rORC|")), "ORC") == 1


@pytest.mark.parametrize("seg_id", ["1AB", "9ZZ", "-AB"])
def test_a_segment_id_starts_with_a_letter(seg_id):
    with pytest.raises(HL7ParseError, match="segment 3 does not start with a segment id"):
        parse_hl7(ORU.replace("ORC|RE", seg_id + "|RE"))


def test_check_wrappers_runs_on_a_whole_file_and_ids_on_one_message():
    two = ORU + ORU.replace("MSG00001", "MSG00002").replace("ORC|RE", "ZZ |RE")
    check_wrappers(two.split("\r"))  # no wrapper: not its job to see the bad id
    with pytest.raises(HL7ParseError, match="segment 3"):
        check_segment_ids(two.split("\r")[6:])
    with pytest.raises(HL7ParseError, match=BATCH):
        check_wrappers([*two.split("\r"), "BTS|2"])
    with pytest.raises(HL7ParseError, match=BATCH):
        check_wrappers(["  ", " BHS|x", "MSH|^~\\&|"])  # python-hl7 strips the start
