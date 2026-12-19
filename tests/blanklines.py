"""Empty segment lines (a doubled segment terminator) for the parser, store,
direct and to-fhir tests. Each variant is the same message with empty lines
added; every path must handle it exactly as the message without them."""

from __future__ import annotations

from collections.abc import Callable


def _before_last(text: str, blank: str) -> str:
    cut = text.rstrip("\r").rfind("\r") + 1
    return text[:cut] + blank + text[cut:]


def _crlf(text: str) -> str:
    return text.replace("\r", "\r\n")


def _lf(text: str) -> str:
    return text.replace("\r", "\n")


# id -> how to add empty lines to a CR-terminated message
VARIANTS: dict[str, Callable[[str], str]] = {
    "cr_cr_after_msh": lambda t: t.replace("\r", "\r\r", 1),
    "cr_cr_before_last": lambda t: _before_last(t, "\r"),
    "cr_run_middle": lambda t: t.replace("\r", "\r\r\r\r", 1),
    "cr_cr_every_line": lambda t: t.replace("\r", "\r\r"),
    "cr_cr_end": lambda t: t + "\r",
    "crlf_crlf_middle": lambda t: _crlf(t).replace("\r\n", "\r\n\r\n", 1),
    "crlf_crlf_end": lambda t: _crlf(t) + "\r\n",
    "lf_lf_middle": lambda t: _lf(t).replace("\n", "\n\n", 1),
    "cr_lf_cr_middle": lambda t: t.replace("\r", "\r\n\r", 1),
    "lf_cr_middle": lambda t: t.replace("\r", "\n\r", 1),
    "cr_cr_lf_middle": lambda t: t.replace("\r", "\r\r\n", 1),
    "cr_cr_before_msh": lambda t: "\r\r" + t,
    "crlf_crlf_before_msh": lambda t: "\r\n\r\n" + _crlf(t),
}

# Payloads with no segment at all, only terminators (or nothing).
ONLY_TERMINATORS = ["", "\r", "\r\r", "\r\r\r", "\n", "\n\n", "\r\n", "\r\n\r\n", "\n\r"]


def with_blank_lines(variant: str, text: str) -> str:
    """``text`` (CR line ends only) with the empty lines ``variant`` adds."""
    assert "\n" not in text and text.endswith("\r"), "start from a CR-terminated message"
    changed = VARIANTS[variant](text)
    assert changed != text
    return changed


# What joins two messages into one payload: they must be refused, not read
# as one message (python-hl7 would), with or without an empty line between.
# Each message ends in CR, so "\r\n" between them makes CR CR LF.
# no_cr drops the first message's last CR (the second header lands inside its
# last field); bom and nul put a character before the second MSH (a segment
# that does not start with a segment id). The mixed_ joins give the second
# message another MSH-2 (a changed escape character), so its header is not a
# copy of the first one's. The sep_ joins give it another field separator
# (MSH-1 is "#"), so its later segments do not start with the first message's
# separator (a second message that is only an MSH is a gap, see
# UNDETECTED_JOINS).
_BOM = "\ufeff"  # always the escape, never the character: a formatter may strip it


def _mixed(second: str) -> str:
    assert second.startswith("MSH|^~\\&|")
    return "MSH|^~\\%|" + second[len("MSH|^~\\&|") :]


def _other_separator(second: str) -> str:
    assert "#" not in second
    return second.replace("|", "#")


_PLAIN_JOINS: dict[str, Callable[[str, str], str]] = {
    "no_cr": lambda first, second: first.rstrip("\r") + second,
    "bom": lambda first, second: first + _BOM + second,
    "nul": lambda first, second: first + "\x00" + second,
}

TWO_MESSAGE_JOINS: dict[str, Callable[[str, str], str]] = {
    "cr": lambda first, second: first + second,
    "cr_cr": lambda first, second: first + "\r" + second,
    "cr_cr_lf": lambda first, second: first + "\r\n" + second,
    **_PLAIN_JOINS,
    **{
        f"mixed_{name}": lambda first, second, join=join: join(first, _mixed(second))
        for name, join in _PLAIN_JOINS.items()
    },
    **{
        f"sep_{name}": lambda first, second, join=join: join(first, _other_separator(second))
        for name, join in _PLAIN_JOINS.items()
    },
}


def _damaged(old: str, new: str) -> Callable[[str, str], str]:
    """A join with no CR whose second header has ``old`` replaced by ``new``."""
    return lambda first, second: first.rstrip("\r") + second.replace(old, new, 1)


# Two messages joined without a CR, behind a header the guard does not know:
# another field separator, encoding characters out of the 4 to 5 bounds, or a
# damaged MSH (lowercase, a space or a NUL in it), or no message type at MSH-9.
# Not detected (a documented gap): the second message reads as part of the first.
UNDETECTED_JOINS: dict[str, Callable[[str, str], str]] = {
    "sep_msh_only_no_cr": lambda first, second: (
        first.rstrip("\r") + _other_separator(second.split("\r")[0])
    ),
    "three_encoding_characters": _damaged("MSH|^~\\&|", "MSH|^~\\|"),
    "six_encoding_characters": _damaged("MSH|^~\\&|", "MSH|^~\\&%!|"),
    "non_punctuation_encoding_character": _damaged("MSH|^~\\&|", "MSH|^~\\é|"),
    "repeated_encoding_character": _damaged("MSH|^~\\&|", "MSH|^~\\^&|"),
    "lowercase_msh": _damaged("MSH|", "msh|"),
    "space_in_msh": _damaged("MSH|", "MSH |"),
    "nul_inside_msh": _damaged("MSH|", "MS\x00H|"),
    "bare_message_type": _damaged("ORU^R01", "ORU"),
    "lowercase_message_type": _damaged("ORU^R01", "oru^r01"),
}


# The same, with a batch header segment (BHS or FHS) before the first MSH: a
# wrapper, refused outright whatever follows it.
BATCH_HEADERS = {"bhs": "BHS|^~\\&|SENDER\r", "fhs": "FHS|^~\\&|SENDER\r"}
BATCH_LED_JOINS: dict[str, Callable[[str, str], str]] = {
    f"{header}_{name}": lambda first, second, h=text, join=join: join(h + first, second)
    for header, text in BATCH_HEADERS.items()
    for name, join in TWO_MESSAGE_JOINS.items()
    if name in ("no_cr", "bom", "nul", "mixed_no_cr", "mixed_bom", "mixed_nul", "sep_bom")
}

# Whitespace python-hl7 strips or keeps, put before an MSH: still two messages.
BEFORE_MSH = {"space_first": (" ", ""), "tab_first": ("\t", ""), "space_second": ("", " ")}
