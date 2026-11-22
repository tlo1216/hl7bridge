"""Radiology HL7 v2 messages from Synthea FHIR R4 Bundles, offline.

``hl7bridge from-synthea PATH --hospital ID --out DIR`` reads Synthea
output (one Bundle file, or a folder of them) and writes, for every
ImagingStudy, the feed a radiology system would send: an ADT^A04 (A01 for
an inpatient encounter) once per visit, an ORM^O01 new order and an
ORU^R01 report. Only message types hl7bridge already accepts are written.
``index.json`` maps each study to its MRN, accession, visit and files.

PID is rendered by ``fromfhir.pid_segment``, so the MRN rules are those of
``from-fhir``: only an identifier under the profile's MRN systems, escaped,
and a Patient with none stops the run. Accession, placer and visit numbers
are short hashes of the MRN and the source resource, so they do not move
when the seed changes. The seed picks the order lead time, the report
delay and the boilerplate report lines, from a generator of its own per
study, so adding a patient changes no other patient's messages.

Input files are named by their position in sorted path order ("file 3"),
never by their name: Synthea names each file after its patient.

No clock, no network: the same input, seed and profile give the same
bytes. Everything is rendered in memory and checked before ``write_run``
writes a file, so a usage error leaves nothing behind. A study that cannot
be rendered as messages the listener accepts is skipped with a fixed
reason (never a value), and the run reports it.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import random
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import HospitalConfig
from ..errors import UsageError
from ..fromfhir import Mrn, escape, mrn_systems, pick_mrn, pid_segment
from ..hl7time import format_hl7_ts
from ..v2fhir.common import TOKEN_SPECIALS
from .hl7build import message, msh, obr, seg

MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_FILES = 20_000
MAX_STUDIES = 10_000
MAX_REPORT_TEXT_BYTES = 32 * 1024
MAX_REPORT_LINES = 500
MAX_MESSAGE_BYTES = 64 * 1024  # far under the listener's frame limit
INDEX_NAME = "index.json"
GENERATOR = "hl7bridge from-synthea"
PROCESSING_ID = "T"
NEEDED_TYPES = ("ADT^A04", "ORM^O01", "ORU^R01")
INPATIENT_EVENT = "ADT^A01"
YEARS = (1900, 2100)  # times outside are refused: no year below 1000 on any OS
BIRTH_YEARS = (1800, 2100)

SKIP_NO_PATIENT = "the ImagingStudy names no Patient in its Bundle"
SKIP_NO_ID = "the ImagingStudy has no id and no fullUrl to key it on"
SKIP_PATIENT_SHAPE = "the Patient's identifier, name or gender is not in FHIR shape"
SKIP_BIRTH_DATE = "the Patient's birthDate is not a full date from 1800 to 2100"
SKIP_UNSAFE_MRN = "the Patient's MRN is padded or holds a character a FHIR search key cannot"
SKIP_DUPLICATE = "the same ImagingStudy for the same MRN was already read"
SKIP_STARTED = "ImagingStudy.started is not a date and time with a UTC offset from 1900 to 2100"
SKIP_MODALITY = "the ImagingStudy has no DICOM modality code"
SKIP_CODE = "the procedure code is not a FHIR code"
SKIP_TIME = "a linked resource's time is not a date and time with a UTC offset from 1900 to 2100"
SKIP_ORDER = "the times are out of order (encounter, order, exam, report)"
SKIP_REPEATED_HOUR = "a time falls in a repeated local hour and the profile writes no UTC offset"
SKIP_CLASS = "the Encounter class has no HL7 table 0004 patient class"
SKIP_INPATIENT = "an inpatient Encounter, and the profile does not expect ADT^A01"
SKIP_REPORT_STATUS = "the linked DiagnosticReport's status has no ORU result status"
SKIP_REPORT_COUNT = "more than one DiagnosticReport names the ImagingStudy"
SKIP_REPORT_TEXT = "the linked DiagnosticReport's text is unreadable, over 32 KiB or over 500 lines"
SKIP_TOO_LARGE = "a rendered message would be over 64 KiB"

# Encounter.class (v3 ActCode) to PV1-2 (table 0004), the reverse of the
# IG map hl7bridge reads PV1-2 with; inpatient codes give an ADT^A01.
_PATIENT_CLASS = {
    "AMB": "O",
    "EMER": "E",
    "FLD": "O",
    "HH": "O",
    "IMP": "I",
    "ACUTE": "I",
    "NONAC": "I",
    "OBSENC": "O",
    "PRENC": "P",
    "SS": "O",
    "VR": "O",
}
_INPATIENT = frozenset({"I"})
# FHIR request-priority to table 0027. "urgent" has no 0027 code: left empty.
_PRIORITY = {"routine": "R", "asap": "A", "stat": "S"}
# DiagnosticReport.status to OBR-25. Only P, F and C are accepted by the
# listener; any other status skips the study.
_REPORT_STATUS = {
    "preliminary": "P",
    "partial": "P",
    "final": "F",
    "amended": "C",
    "corrected": "C",
    "appended": "C",
}
# Coding system URI to its HL7 table 0396 name in OBR-4.3; anything else is
# a local code (99 prefix).
_CODE_SYSTEMS = {
    "http://snomed.info/sct": "SCT",
    "http://loinc.org": "LN",
    "http://www.ama-assn.org/go/cpt": "C4",
}
LOCAL_CODE_SYSTEM = "99HUB"
_MODALITY = re.compile(r"[A-Z]{2,3}")
_UID = re.compile(r"[0-9]+(\.[0-9]+)*")
_FHIR_DATETIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T.+")
_FULL_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FHIR_CODE = re.compile(r"[^\s]+( [^\s]+)*")
_SEPARATORS = ("|", "^", "~", "\\", "&")

FINDINGS = (
    "FINDINGS: No acute abnormality.",
    "FINDINGS: No focal abnormality identified.",
    "FINDINGS: Unremarkable examination for age.",
    "FINDINGS: Normal appearance of the imaged structures.",
)
IMPRESSIONS = (
    "IMPRESSION: No acute findings.",
    "IMPRESSION: Normal examination.",
    "IMPRESSION: No significant abnormality.",
)
SYNTHETIC_LINE = "SYNTHETIC REPORT from Synthea data by hl7bridge. Not a real patient."
ORDER_LEAD_MINUTES = (15, 120)
REPORT_DELAY_MINUTES = (20, 240)


@dataclass(frozen=True, slots=True)
class Skip:
    source: str
    imaging_study: str
    reason: str


@dataclass(slots=True)
class SyntheaRun:
    """What one run would write. ``files`` maps a file name to its bytes,
    in feed order; ``index`` is the content of ``index.json``."""

    hospital_id: str
    seed: int
    bundles: int = 0
    studies: int = 0
    files: dict[str, bytes] = field(default_factory=dict)
    index: dict[str, Any] = field(default_factory=dict)
    skipped: list[Skip] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)


@dataclass(slots=True)
class _Study:
    source: str
    ref: str
    sort_index: int
    patient: dict[str, Any]
    mrn: Mrn
    started: datetime
    modality: str
    code: str
    code_text: str
    code_system: str
    priority: str
    study_uid: str | None
    visit_key: str
    visit: str
    patient_class: str
    encounter_start: datetime | None
    authored: datetime | None
    report_status: str
    report_issued: datetime | None
    report_lines: list[str] | None


@dataclass(slots=True)
class _Message:
    at: datetime
    rank: int
    seq: int
    kind: str
    text: str


class _StudySkipped(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# -- reading -------------------------------------------------------------------------------


def bundle_files(path: Path) -> list[Path]:
    """``path`` itself when it is a file, else every ``*.json`` below it
    (the suffix matched exactly, on every OS), sorted by relative path."""
    if path.is_file():
        return [path]
    if not path.exists():
        raise UsageError(f"{path} does not exist.", hint="Point PATH at Synthea's output/fhir.")
    files = sorted(
        (p for p in path.rglob("*") if p.suffix == ".json" and p.is_file()),
        key=lambda p: p.relative_to(path).as_posix(),
    )
    if not files:
        raise UsageError(f"no *.json files under {path}.", hint="Point PATH at output/fhir.")
    if len(files) > MAX_FILES:
        raise UsageError(
            f"{len(files)} files under {path}; the limit is {MAX_FILES}.",
            hint="Split the input into smaller folders.",
        )
    return files


def source_name(n: int) -> str:
    """How the index and errors name input file ``n`` (1-based, in sorted
    path order). Never the file name: Synthea names files after patients."""
    return f"file {n}"


def load_bundle(path: Path, source: str) -> dict[str, Any]:
    """One Bundle, read whole. Over MAX_BUNDLE_BYTES, not UTF-8 JSON (a
    lone surrogate escape included), or not a Bundle with a list of entries
    is a usage error naming the file by its position."""
    if path.stat().st_size > MAX_BUNDLE_BYTES:
        raise UsageError(f"{source} is larger than {MAX_BUNDLE_BYTES} bytes.")
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
        json.dumps(data, ensure_ascii=False).encode("utf-8")
    except (UnicodeError, ValueError, RecursionError):
        raise UsageError(f"{source} is not UTF-8 JSON.") from None
    if not isinstance(data, dict) or data.get("resourceType") != "Bundle":
        raise UsageError(f"{source} is not a FHIR Bundle.", hint="Point PATH at output/fhir.")
    entries = data.get("entry", [])
    if not isinstance(entries, list) or not all(
        isinstance(e, dict) and isinstance(e.get("resource"), dict) for e in entries
    ):
        raise UsageError(f"{source}: Bundle.entry is not a list of entries with a resource.")
    return data


def _obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


class _Refs:
    """Resolves references inside one Bundle: by ``fullUrl`` and by
    ``Type/id``. Nothing else is followed."""

    def __init__(self, bundle: dict[str, Any]) -> None:
        self.by_ref: dict[str, dict[str, Any]] = {}
        self.resources: list[tuple[str, dict[str, Any]]] = []
        for entry in _list(bundle.get("entry")):
            resource = entry["resource"]
            kind = _str(resource.get("resourceType"))
            full_url = _str(entry.get("fullUrl"))
            self.resources.append((full_url, resource))
            if full_url:
                self.by_ref.setdefault(full_url, resource)
            rid = _str(resource.get("id"))
            if kind and rid:
                self.by_ref.setdefault(f"{kind}/{rid}", resource)

    def get(self, reference: Any, kind: str) -> dict[str, Any] | None:
        target = self.by_ref.get(_str(_obj(reference).get("reference")))
        if target is None or target.get("resourceType") != kind:
            return None
        return target

    def of_type(self, kind: str) -> list[tuple[int, str, dict[str, Any]]]:
        return [
            (n, url, r)
            for n, (url, r) in enumerate(self.resources)
            if r.get("resourceType") == kind
        ]


def _when(value: Any, reason: str = SKIP_TIME) -> datetime:
    """A FHIR dateTime with a time, an offset and a year in YEARS."""
    text = _str(value)
    if not _FHIR_DATETIME.fullmatch(text):
        raise _StudySkipped(reason)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise _StudySkipped(reason) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _StudySkipped(reason)
    if not YEARS[0] <= parsed.year <= YEARS[1]:
        raise _StudySkipped(reason)
    return parsed


def _optional_when(value: Any) -> datetime | None:
    return None if value is None else _when(value)


def _coding(concept: Any) -> dict[str, Any]:
    return _obj(next(iter(_list(_obj(concept).get("coding"))), {}))


def _procedure(concept: Any, modality: str) -> tuple[str, str, str]:
    """(code, text, coding system name) for OBR-4, each escaped. With no
    code, a local code from the modality, so the order still has one."""
    coding = _coding(concept)
    raw_code = coding.get("code")
    code = escape(raw_code) if raw_code is not None else ""
    if raw_code is not None and not (
        isinstance(raw_code, str)
        and _FHIR_CODE.fullmatch(raw_code)
        and _FHIR_CODE.fullmatch(code)
        and not any(unicodedata.category(ch) == "Cc" for ch in raw_code)
    ):
        raise _StudySkipped(SKIP_CODE)
    text = escape(coding.get("display") or _obj(concept).get("text") or "")
    if not code:
        return f"IMG{modality}", text or f"{modality} imaging study", LOCAL_CODE_SYSTEM
    system = _CODE_SYSTEMS.get(_str(coding.get("system")), LOCAL_CODE_SYSTEM)
    return code, text, system


def _modality(study: dict[str, Any]) -> str:
    candidates = [_obj(m).get("code") for m in _list(study.get("modality"))]
    candidates += [_obj(_obj(s).get("modality")).get("code") for s in _list(study.get("series"))]
    for code in candidates:
        if isinstance(code, str) and _MODALITY.fullmatch(code):
            return code
    raise _StudySkipped(SKIP_MODALITY)


def _study_uid(study: dict[str, Any]) -> str | None:
    for ident in _list(study.get("identifier")):
        value = _str(_obj(ident).get("value"))
        uid = value.removeprefix("urn:oid:")
        if _UID.fullmatch(uid) and len(uid) <= 64:
            return uid
    return None


def _report_text(report: dict[str, Any]) -> list[str]:
    text = _str(report.get("conclusion"))
    if not text:
        for form in _list(report.get("presentedForm")):
            form = _obj(form)
            if _str(form.get("contentType")).startswith("text/plain") and form.get("data"):
                try:
                    text = base64.b64decode(_str(form["data"]), validate=True).decode("utf-8")
                except (binascii.Error, ValueError):
                    raise _StudySkipped(SKIP_REPORT_TEXT) from None
                break
    if len(text.encode("utf-8")) > MAX_REPORT_TEXT_BYTES:
        raise _StudySkipped(SKIP_REPORT_TEXT)
    lines = [line for line in (escape(raw) for raw in text.splitlines()) if line]
    if len(lines) > MAX_REPORT_LINES:
        raise _StudySkipped(SKIP_REPORT_TEXT)
    return lines


def _patient_shape_ok(patient: dict[str, Any]) -> bool:
    """The Patient elements ``pick_mrn`` and ``pid_segment`` read have
    their FHIR types, so a hand-edited file is a skip, never a crash."""
    idents = patient.get("identifier", [])
    if not isinstance(idents, list):
        return False
    for ident in idents:
        if not isinstance(ident, dict):
            return False
        if not all(isinstance(ident.get(k, ""), str) for k in ("system", "value")):
            return False
        kind = ident.get("type", {})
        if not isinstance(kind, dict) or not isinstance(kind.get("coding", []), list):
            return False
        if not all(isinstance(c, dict) for c in kind.get("coding", [])):
            return False
    names = patient.get("name", [])
    if not isinstance(names, list) or not all(isinstance(n, dict) for n in names):
        return False
    if names:
        given = names[0].get("given", [])
        if not isinstance(names[0].get("family", ""), str) or not isinstance(given, list):
            return False
        if not all(isinstance(g, str) for g in given):
            return False
    return isinstance(patient.get("gender", ""), str)


def _birth_date_ok(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, str) or not _FULL_DATE.fullmatch(value):
        return False
    try:
        born = date.fromisoformat(value)
    except ValueError:
        return False
    return BIRTH_YEARS[0] <= born.year <= BIRTH_YEARS[1]


def _unsafe_key(value: str) -> bool:
    return (
        not value.strip()
        or value != value.strip()
        or any(ch in value for ch in TOKEN_SPECIALS)
        or any(unicodedata.category(ch) == "Cc" for ch in value)
    )


def _hash(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest().upper()


# -- planning ------------------------------------------------------------------------------


class _Planner:
    def __init__(self, hospital: HospitalConfig, seed: int) -> None:
        self.hospital = hospital
        self.seed = seed
        self.systems = mrn_systems(hospital)
        self.studies: list[_Study] = []
        self.skipped: list[Skip] = []
        self.seen: set[tuple[str, str]] = set()
        self.total = 0

    def read(self, bundle: dict[str, Any], source: str) -> None:
        refs = _Refs(bundle)
        reports: dict[int, list[dict[str, Any]]] = {}
        for _, _, report in refs.of_type("DiagnosticReport"):
            targets = [refs.get(r, "ImagingStudy") for r in _list(report.get("imagingStudy"))]
            targets += [refs.get(r, "ServiceRequest") for r in _list(report.get("basedOn"))]
            for target in {id(t): t for t in targets if t is not None}:
                reports.setdefault(target, []).append(report)
        for n, full_url, study in refs.of_type("ImagingStudy"):
            self.total += 1
            if self.total > MAX_STUDIES:
                raise UsageError(
                    f"more than {MAX_STUDIES} imaging studies; the limit is {MAX_STUDIES}.",
                    hint="Split the input into smaller folders.",
                )
            rid = _str(study.get("id"))
            ref = f"ImagingStudy/{rid}" if rid else full_url or f"{source} entry {n + 1}"
            if not (rid or full_url):  # keys would move with the file's position
                self.skipped.append(Skip(source, ref, SKIP_NO_ID))
                continue
            try:
                planned = self._plan(refs, reports, study, source, ref)
            except _StudySkipped as skip:
                self.skipped.append(Skip(source, ref, skip.reason))
                continue
            self.seen.add((planned.mrn.value, ref))
            self.studies.append(planned)

    def _patient(
        self, refs: _Refs, study: dict[str, Any], source: str
    ) -> tuple[dict[str, Any], Mrn]:
        patient = refs.get(study.get("subject"), "Patient")
        if patient is None:
            raise _StudySkipped(SKIP_NO_PATIENT)
        if not _patient_shape_ok(patient):
            raise _StudySkipped(SKIP_PATIENT_SHAPE)
        if not _birth_date_ok(patient.get("birthDate")):
            raise _StudySkipped(SKIP_BIRTH_DATE)
        try:
            mrn = pick_mrn(patient, self.systems)
        except UsageError as exc:
            raise UsageError(f"{source}: {exc}", hint=exc.hint) from None
        if _unsafe_key(mrn.value):
            raise _StudySkipped(SKIP_UNSAFE_MRN)
        return patient, mrn

    def _plan(
        self,
        refs: _Refs,
        reports: dict[int, list[dict[str, Any]]],
        study: dict[str, Any],
        source: str,
        ref: str,
    ) -> _Study:
        patient, mrn = self._patient(refs, study, source)
        if (mrn.value, ref) in self.seen:
            raise _StudySkipped(SKIP_DUPLICATE)
        started = _when(study.get("started"), SKIP_STARTED)
        modality = _modality(study)

        encounter = refs.get(study.get("encounter"), "Encounter")
        patient_class = "O"
        encounter_start = None
        # No Encounter: the study is its own outpatient visit. The direct
        # listener writes nothing for an ADT with no PV1-19 and answers AE.
        visit_of = f"study|{ref}"
        if encounter is not None:
            code = _str(_obj(encounter.get("class")).get("code"))
            if code not in _PATIENT_CLASS:
                raise _StudySkipped(SKIP_CLASS)
            patient_class = _PATIENT_CLASS[code]
            if patient_class in _INPATIENT and (
                INPATIENT_EVENT not in self.hospital.expected_message_types
            ):
                raise _StudySkipped(SKIP_INPATIENT)
            encounter_start = _optional_when(_obj(encounter.get("period")).get("start"))
            enc_id = _str(encounter.get("id"))
            visit_of = f"Encounter/{enc_id}" if enc_id else str(study["encounter"]["reference"])
        visit = "V" + _hash("visit", mrn.value, visit_of)[:15]

        order = None
        for based_on in _list(study.get("basedOn")):
            order = refs.get(based_on, "ServiceRequest")
            if order is not None:
                break
        concept = study["procedureCode"][0] if _list(study.get("procedureCode")) else None
        priority = ""
        authored = None
        linked = list(reports.get(id(study), []))
        if order is not None:
            order_code = _obj(order.get("code"))
            if _list(order_code.get("coding")) or order_code.get("text"):
                concept = order_code
            priority = _PRIORITY.get(_str(order.get("priority")), "")
            authored = _optional_when(order.get("authoredOn"))
            linked += [r for r in reports.get(id(order), []) if r not in linked]
        code, code_text, code_system = _procedure(concept, modality)

        status, issued, lines = "F", None, None
        if len(linked) > 1:
            raise _StudySkipped(SKIP_REPORT_COUNT)
        if linked:
            report = linked[0]
            if _str(report.get("status")) not in _REPORT_STATUS:
                raise _StudySkipped(SKIP_REPORT_STATUS)
            status = _REPORT_STATUS[_str(report.get("status"))]
            issued = _optional_when(report.get("issued"))
            lines = _report_text(report) or None

        if (
            (encounter_start is not None and encounter_start > started)
            or (authored is not None and authored > started)
            or (issued is not None and issued < started)
        ):
            raise _StudySkipped(SKIP_ORDER)
        return _Study(
            source=source,
            ref=ref,
            sort_index=len(self.studies),
            patient=patient,
            mrn=mrn,
            started=started,
            modality=modality,
            code=code,
            code_text=code_text,
            code_system=code_system,
            priority=priority,
            study_uid=_study_uid(study),
            visit_key=f"{mrn.value}|{visit_of}",
            visit=visit,
            patient_class=patient_class,
            encounter_start=encounter_start,
            authored=authored,
            report_status=status,
            report_issued=issued,
            report_lines=lines,
        )


# -- rendering -----------------------------------------------------------------------------


@dataclass(slots=True)
class _Timed:
    study: _Study
    seq: int
    order_at: datetime
    report_at: datetime
    lines: list[str]


class _Writer:
    def __init__(self, hospital: HospitalConfig, seed: int) -> None:
        self.hospital = hospital
        self.seed = seed

    def local(self, at: datetime) -> datetime:
        return at.astimezone(self.hospital.tzinfo)

    def ts(self, at: datetime) -> str:
        return format_hl7_ts(self.local(at), include_offset=self.hospital.timestamps_include_offset)

    def ambiguous(self, at: datetime) -> bool:
        """True when ``at`` falls in a repeated local hour: written with no
        offset, the listener would read it as the earlier one."""
        local = self.local(at)
        return local.replace(fold=1 - local.fold).utcoffset() != local.utcoffset()

    def finish(self, message_type: str, app: str, at: datetime, s: _Study, *body: str) -> str:
        """The message: MSH, then ``body``. MSH-10 hashes the seed, the
        study and the body, so a changed message never reuses a control id."""
        control = "S" + _hash(str(self.seed), message_type, s.ref, *body)[:19]
        h = self.hospital
        header = msh(
            sending_app=app,
            sending_facility=h.facility_codes[0],
            receiving_app="HL7BRIDGE",
            receiving_facility="HUB",
            ts=self.local(at),
            include_offset=h.timestamps_include_offset,
            message_type=message_type,
            control_id=control,
            version=h.hl7_version,
        )
        return message(header, *body)

    def pid(self, s: _Study) -> str:
        return pid_segment(self.hospital, s.patient, s.mrn)

    def pv1(self, s: _Study, admitted: datetime | None) -> str:
        fields = ["PV1", "1", s.patient_class] + [""] * 42
        fields[19] = s.visit
        if admitted is not None:
            fields[44] = self.ts(admitted)
        return seg(*fields).rstrip("|")

    def order_fields(self, accession: str, placer: str) -> tuple[str, str, str, str]:
        """(ORC-2, ORC-3, OBR-2, OBR-3) with the accession where the
        profile reads it and the placer number in ORC-2 and OBR-2."""
        where = self.hospital.accession_field
        return (
            accession if where == "ORC-2" else placer,
            accession if where == "ORC-3" else "",
            accession if where == "OBR-2" else placer,
            accession if where == "OBR-3" else "",
        )

    def adt(self, s: _Study, event: str, at: datetime) -> str:
        trigger = event.split("^")[1]
        return self.finish(
            event,
            "ADT",
            at,
            s,
            seg("EVN", trigger, self.ts(at)),
            self.pid(s),
            self.pv1(s, s.encounter_start),
        )

    def _obr(self, s: _Study, obr2: str, obr3: str, **times: str) -> str:
        return obr(
            placer=obr2,
            filler=obr3,
            procedure_code=s.code,
            procedure_desc=s.code_text,
            code_system=s.code_system,
            priority=s.priority,
            modality=s.modality,
            **times,
        )

    def orm(self, s: _Study, accession: str, placer: str, at: datetime) -> str:
        orc2, orc3, obr2, obr3 = self.order_fields(accession, placer)
        return self.finish(
            "ORM^O01",
            "RIS",
            at,
            s,
            self.pid(s),
            self.pv1(s, None),
            seg("ORC", "NW", orc2, orc3, "", "", "", "", "", self.ts(at)),
            self._obr(s, obr2, obr3).rstrip("|"),
        )

    def oru(self, s: _Study, accession: str, placer: str, at: datetime, lines: list[str]) -> str:
        orc2, orc3, obr2, obr3 = self.order_fields(accession, placer)
        status = s.report_status
        obx = [
            seg("OBX", str(n), "TX", "RPT^Report Text", "", line, "", "", "", "", "", status)
            for n, line in enumerate(lines, start=1)
        ]
        return self.finish(
            "ORU^R01",
            "RIS",
            at,
            s,
            self.pid(s),
            self.pv1(s, None),
            seg("ORC", "RE", orc2, orc3),
            self._obr(
                s, obr2, obr3, observed=self.ts(s.started), result_ts=self.ts(at), status=status
            ),
            *obx,
        )


def _time(planner: _Planner, writer: _Writer) -> list[_Timed]:
    """Seeded times and report lines for each study, oldest exam first. A
    study whose times cannot be written in order is skipped."""
    timed: list[_Timed] = []
    ordered = sorted(planner.studies, key=lambda s: (s.started, s.source, s.ref, s.sort_index))
    for seq, s in enumerate(ordered):
        rng = random.Random(f"{planner.seed}|{s.mrn.value}|{s.ref}")
        lead = rng.randint(*ORDER_LEAD_MINUTES)
        delay = rng.randint(*REPORT_DELAY_MINUTES)
        findings = rng.choice(FINDINGS)
        impression = rng.choice(IMPRESSIONS)

        order_at = s.authored
        if order_at is None:
            order_at = s.started - timedelta(minutes=lead)
            if s.encounter_start is not None:
                order_at = max(order_at, s.encounter_start)
        report_at = s.report_issued or s.started + timedelta(minutes=delay)
        times = [t for t in (s.encounter_start, order_at, s.started, report_at) if t is not None]
        if not writer.hospital.timestamps_include_offset and any(
            writer.ambiguous(t) for t in times
        ):
            planner.skipped.append(Skip(s.source, s.ref, SKIP_REPEATED_HOUR))
            continue
        lines = s.report_lines or [f"EXAM: {s.code_text}", findings, impression]
        timed.append(_Timed(s, seq, order_at, report_at, [*lines, SYNTHETIC_LINE]))
    return timed


def _render(planner: _Planner, run: SyntheaRun) -> None:
    hospital = planner.hospital
    writer = _Writer(hospital, planner.seed)
    timed = _time(planner, writer)

    def too_large(*texts: str) -> bool:
        return any(len(text.encode("utf-8")) > MAX_MESSAGE_BYTES for text in texts)

    # Orders and reports first, so a study skipped for size gives no ADT time.
    rendered: list[tuple[_Timed, str, str, _Message, _Message]] = []
    for t in timed:
        s = t.study
        accession = "A" + _hash("accession", s.mrn.value, s.ref)[:15]
        placer = "P" + _hash("placer", s.mrn.value, s.ref)[:15]
        orm_text = writer.orm(s, accession, placer, t.order_at)
        oru_text = writer.oru(s, accession, placer, t.report_at, t.lines)
        if too_large(orm_text, oru_text, writer.adt(s, "ADT^A04", t.order_at)):
            planner.skipped.append(Skip(s.source, s.ref, SKIP_TOO_LARGE))
            continue
        orm = _Message(t.order_at, 1, t.seq, "ORM^O01", orm_text)
        oru = _Message(t.report_at, 2, t.seq, "ORU^R01", oru_text)
        rendered.append((t, accession, placer, orm, oru))
    # A visit's ADT comes before every order in it: the earliest of the
    # encounter start and the order times of all its written studies.
    visit_at: dict[str, datetime] = {}
    for t, *_ in rendered:
        first = min(x for x in (t.study.encounter_start, t.order_at) if x is not None)
        key = t.study.visit_key
        visit_at[key] = min(visit_at.get(key, first), first)

    messages: list[_Message] = []
    entries: list[tuple[dict[str, Any], _Message, _Message, str]] = []
    visits: dict[str, _Message] = {}
    for t, accession, _, orm, oru in rendered:
        s = t.study
        if s.visit_key not in visits:
            event = INPATIENT_EVENT if s.patient_class in _INPATIENT else "ADT^A04"
            at = visit_at[s.visit_key]
            adt = _Message(at, 0, t.seq, event, writer.adt(s, event, at))
            visits[s.visit_key] = adt
            messages.append(adt)
        messages += [orm, oru]
        entry = {
            "source": s.source,
            "imaging_study": s.ref,
            "study_uid": s.study_uid,
            "mrn": s.mrn.value,
            "accession": accession,
            "visit": s.visit,
            "modality": s.modality,
            "report_status": s.report_status,
            "report_text": "source" if s.report_lines else "generated",
        }
        entries.append((entry, orm, oru, s.visit_key))

    messages.sort(key=lambda m: (m.at, m.rank, m.seq))
    names: dict[int, str] = {}
    for n, m in enumerate(messages, start=1):
        name = f"{n:05d}_{m.kind.replace('^', '_').lower()}.hl7"
        names[id(m)] = name
        run.files[name] = m.text.encode("utf-8")
        run.counts[m.kind] += 1
    studies = []
    for entry, orm, oru, visit_key in entries:
        entry["adt_file"] = names[id(visits[visit_key])]
        entry["order_file"] = names[id(orm)]
        entry["report_file"] = names[id(oru)]
        studies.append(entry)
    run.skipped = planner.skipped
    run.index = {
        "generator": GENERATOR,
        "hospital": hospital.hospital_id,
        "seed": planner.seed,
        "bundles": run.bundles,
        "counts": dict(sorted(run.counts.items())),
        "studies": studies,
        "skipped": [
            {"source": k.source, "imaging_study": k.imaging_study, "reason": k.reason}
            for k in planner.skipped
        ],
    }
    run.files[INDEX_NAME] = (json.dumps(run.index, indent=2, sort_keys=True) + "\n").encode()


# -- the run -------------------------------------------------------------------------------


def _plain(value: str) -> bool:
    return not any(ch in value for ch in _SEPARATORS) and not any(
        unicodedata.category(ch) == "Cc" for ch in value
    )


def check_profile(hospital: HospitalConfig) -> None:
    """The profile can receive what this writes: the three message types,
    MSH-11 T in direct mode, and an MSH-4 and MSH-12 with no separator."""
    missing = [t for t in NEEDED_TYPES if t not in hospital.expected_message_types]
    if missing:
        raise UsageError(
            f"profile {hospital.hospital_id} does not expect {', '.join(missing)};"
            " the listener would refuse those messages.",
            hint="Add them to expected_message_types, or pick another --hospital.",
        )
    if PROCESSING_ID not in hospital.fhir.allowed_processing_ids:
        raise UsageError(
            f"profile {hospital.hospital_id} does not allow processing id {PROCESSING_ID};"
            " from-synthea writes MSH-11 T and the direct listener would refuse it.",
            hint="Add T to fhir.allowed_processing_ids, or pick another --hospital.",
        )
    if not (_plain(hospital.facility_codes[0]) and _plain(hospital.hl7_version)):
        raise UsageError(
            f"profile {hospital.hospital_id}: the first facility code or hl7_version holds"
            " an HL7 separator; it cannot go into MSH."
        )


def check_out(path: Path, out: Path) -> None:
    """``--out`` must not be inside PATH: the next run would read
    ``index.json`` as a Bundle."""
    if path.is_dir() and out.resolve().is_relative_to(path.resolve()):
        raise UsageError(f"--out {out} is inside {path}.", hint="Pick a folder outside PATH.")


def generate_from_synthea(path: Path, hospital: HospitalConfig, *, seed: int) -> SyntheaRun:
    """Read every Bundle under ``path`` and render the run. Writes nothing."""
    check_profile(hospital)
    files = bundle_files(path)
    planner = _Planner(hospital, seed)
    run = SyntheaRun(hospital_id=hospital.hospital_id, seed=seed)
    for n, file in enumerate(files, start=1):
        source = source_name(n)
        planner.read(load_bundle(file, source), source)
        run.bundles += 1
    if planner.total == 0:
        raise UsageError(f"no ImagingStudy in the Bundles under {path}; nothing to write.")
    run.studies = planner.total
    _render(planner, run)
    return run


def write_run(run: SyntheaRun, out: Path) -> None:
    """Write the run into ``out``, which must be missing or empty. Files
    are created exclusively, never replaced."""
    if out.exists() and not out.is_dir():
        raise UsageError(f"--out {out} exists and is not a folder.")
    if out.is_dir() and any(out.iterdir()):
        raise UsageError(
            f"--out {out} is not empty; from-synthea never mixes two runs.",
            hint="Pick a new folder.",
        )
    out.mkdir(parents=True, exist_ok=True)
    for name, data in run.files.items():
        with open(out / name, "xb") as handle:
            handle.write(data)


__all__ = [
    "INDEX_NAME",
    "MAX_BUNDLE_BYTES",
    "MAX_FILES",
    "MAX_MESSAGE_BYTES",
    "MAX_REPORT_LINES",
    "MAX_REPORT_TEXT_BYTES",
    "MAX_STUDIES",
    "Skip",
    "SyntheaRun",
    "bundle_files",
    "check_out",
    "check_profile",
    "generate_from_synthea",
    "load_bundle",
    "source_name",
    "write_run",
]
