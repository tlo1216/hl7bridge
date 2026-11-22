"""Radiology HL7 v2 messages from Synthea FHIR R4 Bundles, offline.

``hl7bridge from-synthea PATH --hospital ID --out DIR`` reads Synthea
output (one Bundle file, or a folder of them) and writes, for every
ImagingStudy, the feed a radiology system would send: an ADT^A04 (A01 for
an inpatient encounter) once per encounter, an ORM^O01 new order and an
ORU^R01 report. Only message types hl7bridge already accepts are written.
``index.json`` maps each study to its MRN, accession, visit and files.

PID is rendered by ``fromfhir.pid_segment``, so the MRN rules are those of
``from-fhir``: only an identifier under the profile's MRN systems, escaped,
and a Patient with none is refused. Accession, placer and visit numbers
are short hashes of the MRN and the source resource, so they do not move
when the seed changes. The seed picks the order lead time, the report
delay and the boilerplate report lines, from a generator of its own per
study, so adding a patient changes no other patient's messages.

No clock, no network: the same input, seed and profile give the same
bytes. Everything is rendered in memory and checked before ``write_run``
writes a file, so a usage error leaves nothing behind. A study that cannot
be rendered is skipped with a fixed reason (never a value), and the run
reports it.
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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..config import HospitalConfig
from ..errors import UsageError
from ..fromfhir import Mrn, escape, mrn_systems, pick_mrn, pid_segment
from ..hl7time import format_hl7_ts
from ..msgfiles import display_key
from ..v2fhir.common import TOKEN_SPECIALS

MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_FILES = 20_000
MAX_STUDIES = 10_000
MAX_REPORT_TEXT_BYTES = 32 * 1024
INDEX_NAME = "index.json"
GENERATOR = "hl7bridge from-synthea"
PROCESSING_ID = "T"
NEEDED_TYPES = ("ADT^A04", "ORM^O01", "ORU^R01")
INPATIENT_EVENT = "ADT^A01"

SKIP_NO_PATIENT = "the ImagingStudy names no Patient in its Bundle"
SKIP_UNSAFE_MRN = "the Patient's MRN holds a character a FHIR search key cannot"
SKIP_DUPLICATE = "the same ImagingStudy for the same MRN was already read"
SKIP_STARTED = "ImagingStudy.started is not a date and time with a UTC offset"
SKIP_MODALITY = "the ImagingStudy has no DICOM modality code"
SKIP_TIME = "a linked resource's time is not a date and time with a UTC offset"
SKIP_ORDER = "the times are out of order (encounter, order, exam, report)"
SKIP_CLASS = "the Encounter class has no HL7 table 0004 patient class"
SKIP_INPATIENT = "an inpatient Encounter, and the profile does not expect ADT^A01"
SKIP_REPORT_STATUS = "the linked DiagnosticReport's status has no ORU result status"
SKIP_REPORT_COUNT = "more than one DiagnosticReport names the ImagingStudy"
SKIP_REPORT_TEXT = "the linked DiagnosticReport's text is unreadable or over 32 KiB"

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
    procedure: str
    procedure_text: str
    priority: str
    study_uid: str | None
    visit_key: str
    visit: str | None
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
    """``path`` itself when it is a file, else every ``*.json`` below it,
    sorted by relative path."""
    if path.is_file():
        return [path]
    if not path.exists():
        raise UsageError(f"{path} does not exist.", hint="Point PATH at Synthea's output/fhir.")
    files = sorted(path.rglob("*.json"), key=lambda p: p.relative_to(path).as_posix())
    files = [p for p in files if p.is_file()]
    if not files:
        raise UsageError(f"no *.json files under {path}.", hint="Point PATH at output/fhir.")
    if len(files) > MAX_FILES:
        raise UsageError(
            f"{len(files)} files under {path}; the limit is {MAX_FILES}.",
            hint="Split the input into smaller folders.",
        )
    return files


def load_bundle(path: Path, source: str) -> dict[str, Any]:
    """One Bundle, read whole. Over MAX_BUNDLE_BYTES, not UTF-8 JSON, or not a
    Bundle with a list of entries is a usage error naming the file."""
    if path.stat().st_size > MAX_BUNDLE_BYTES:
        raise UsageError(f"{source} is larger than {MAX_BUNDLE_BYTES} bytes.")
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError):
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
            self.resources.append((_str(entry.get("fullUrl")), resource))
            full_url = _str(entry.get("fullUrl"))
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


def _when(value: Any) -> datetime:
    """A FHIR dateTime with a time and an offset, else _StudySkipped."""
    text = _str(value)
    if not _FHIR_DATETIME.fullmatch(text):
        raise _StudySkipped(SKIP_TIME)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise _StudySkipped(SKIP_TIME) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _StudySkipped(SKIP_TIME)
    return parsed


def _optional_when(value: Any) -> datetime | None:
    return None if value is None else _when(value)


def _coding(concept: Any) -> dict[str, Any]:
    return _obj(next(iter(_list(_obj(concept).get("coding"))), {}))


def _procedure(concept: Any, modality: str) -> tuple[str, str]:
    """(OBR-4 as code^text^system, the text), every part escaped."""
    coding = _coding(concept)
    code = escape(coding.get("code", ""))
    text = escape(coding.get("display") or _obj(concept).get("text") or "")
    if not code and not text:
        text = f"{modality} imaging study"
    system = _CODE_SYSTEMS.get(_str(coding.get("system")), LOCAL_CODE_SYSTEM) if code else ""
    return "^".join([code, text, system]).rstrip("^"), text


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
    lines = [escape(line) for line in text.splitlines()]
    return [line for line in lines if line]


def _unsafe_key(value: str) -> bool:
    return any(ch in value for ch in TOKEN_SPECIALS) or any(
        unicodedata.category(ch) == "Cc" for ch in value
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
            ref = f"ImagingStudy/{rid}" if rid else full_url or f"entry {n + 1}"
            try:
                self.studies.append(self._plan(refs, reports, study, source, ref))
            except _StudySkipped as skip:
                self.skipped.append(Skip(source, ref, skip.reason))

    def _patient(
        self, refs: _Refs, study: dict[str, Any], source: str
    ) -> tuple[dict[str, Any], Mrn]:
        patient = refs.get(study.get("subject"), "Patient")
        if patient is None:
            raise _StudySkipped(SKIP_NO_PATIENT)
        try:
            mrn = pick_mrn(patient, self.systems)
            pid_segment(self.hospital, patient, mrn)  # the PID refusals, before any file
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
        self.seen.add((mrn.value, ref))
        try:
            started = _when(study.get("started"))
        except _StudySkipped:
            raise _StudySkipped(SKIP_STARTED) from None
        modality = _modality(study)

        encounter = refs.get(study.get("encounter"), "Encounter")
        patient_class = "O"
        encounter_start = None
        # No Encounter: the study is its own outpatient visit. The direct
        # listener writes nothing for an ADT with no PV1-19 and answers AE.
        visit_key = f"study|{mrn.value}|{ref}"
        visit = "V" + _hash("visit", mrn.value, ref)[:15]
        if encounter is not None:
            enc_ref = study["encounter"]["reference"]
            code = _str(_obj(encounter.get("class")).get("code"))
            if code not in _PATIENT_CLASS:
                raise _StudySkipped(SKIP_CLASS)
            patient_class = _PATIENT_CLASS[code]
            if patient_class in _INPATIENT and (
                INPATIENT_EVENT not in self.hospital.expected_message_types
            ):
                raise _StudySkipped(SKIP_INPATIENT)
            encounter_start = _optional_when(_obj(encounter.get("period")).get("start"))
            visit_key = f"encounter|{mrn.value}|{enc_ref}"
            visit = "V" + _hash("visit", mrn.value, enc_ref)[:15]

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
            if _list(_obj(order.get("code")).get("coding")) or _obj(order.get("code")).get("text"):
                concept = order["code"]
            priority = _PRIORITY.get(_str(order.get("priority")), "")
            authored = _optional_when(order.get("authoredOn"))
            linked += [r for r in reports.get(id(order), []) if r not in linked]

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
        procedure, procedure_text = _procedure(concept, modality)
        return _Study(
            source=source,
            ref=ref,
            sort_index=len(self.studies),
            patient=patient,
            mrn=mrn,
            started=started,
            modality=modality,
            procedure=procedure,
            procedure_text=procedure_text,
            priority=priority,
            study_uid=_study_uid(study),
            visit_key=visit_key,
            visit=visit,
            patient_class=patient_class,
            encounter_start=encounter_start,
            authored=authored,
            report_status=status,
            report_issued=issued,
            report_lines=lines,
        )


# -- rendering -----------------------------------------------------------------------------


class _Writer:
    def __init__(self, hospital: HospitalConfig, seed: int) -> None:
        self.hospital = hospital
        self.seed = seed

    def ts(self, at: datetime) -> str:
        h = self.hospital
        return format_hl7_ts(at.astimezone(h.tzinfo), include_offset=h.timestamps_include_offset)

    def msh(self, message_type: str, control_id: str, at: datetime, app: str) -> str:
        h = self.hospital
        return "|".join(
            [
                "MSH",
                "^~\\&",
                app,
                h.facility_codes[0],
                "HL7BRIDGE",
                "HUB",
                self.ts(at),
                "",
                message_type,
                control_id,
                PROCESSING_ID,
                h.hl7_version,
            ]
        )

    def control_id(self, kind: str, s: _Study) -> str:
        return "S" + _hash(str(self.seed), kind, s.mrn.value, s.ref)[:19]

    def pv1(self, s: _Study, admitted: datetime | None) -> str:
        fields = ["PV1", "1", s.patient_class] + [""] * 42
        fields[19] = s.visit or ""
        if admitted is not None:
            fields[44] = self.ts(admitted)
        return "|".join(fields).rstrip("|")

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
        return _segments(
            self.msh(event, self.control_id(trigger, s), at, "ADT"),
            f"EVN|{trigger}|{self.ts(at)}",
            pid_segment(self.hospital, s.patient, s.mrn),
            self.pv1(s, s.encounter_start),
        )

    def orm(self, s: _Study, accession: str, placer: str, at: datetime) -> str:
        orc2, orc3, obr2, obr3 = self.order_fields(accession, placer)
        obr = ["OBR", "1", obr2, obr3, s.procedure, s.priority] + [""] * 19
        obr[24] = s.modality
        return _segments(
            self.msh("ORM^O01", self.control_id("O01", s), at, "RIS"),
            pid_segment(self.hospital, s.patient, s.mrn),
            self.pv1(s, None),
            f"ORC|NW|{orc2}|{orc3}||||||{self.ts(at)}",
            "|".join(obr),
        )

    def oru(self, s: _Study, accession: str, placer: str, at: datetime, lines: list[str]) -> str:
        orc2, orc3, obr2, obr3 = self.order_fields(accession, placer)
        obr = ["OBR", "1", obr2, obr3, s.procedure, s.priority] + [""] * 20
        obr[7] = self.ts(s.started)
        obr[22] = self.ts(at)
        obr[24] = s.modality
        obr[25] = s.report_status
        obx = [
            f"OBX|{n}|TX|RPT^Report Text||{line}||||||{s.report_status}"
            for n, line in enumerate(lines, start=1)
        ]
        return _segments(
            self.msh("ORU^R01", self.control_id("R01", s), at, "RIS"),
            pid_segment(self.hospital, s.patient, s.mrn),
            self.pv1(s, None),
            f"ORC|RE|{orc2}|{orc3}",
            "|".join(obr),
            *obx,
        )


def _segments(*segments: str) -> str:
    return "\r".join(segments) + "\r"


def _render(planner: _Planner, run: SyntheaRun) -> None:
    hospital = planner.hospital
    writer = _Writer(hospital, planner.seed)
    messages: list[_Message] = []
    entries: list[tuple[_Study, dict[str, Any], list[_Message], _Message | None]] = []
    visits: dict[str, _Message] = {}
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
        lines = s.report_lines or [
            f"EXAM: {s.procedure_text}",
            findings,
            impression,
        ]
        lines = [*lines, SYNTHETIC_LINE]

        accession = "A" + _hash("accession", s.mrn.value, s.ref)[:15]
        placer = "P" + _hash("placer", s.mrn.value, s.ref)[:15]
        adt = None
        if s.visit_key not in visits:
            event = INPATIENT_EVENT if s.patient_class in _INPATIENT else "ADT^A04"
            adt_at = min(x for x in (s.encounter_start, order_at) if x is not None)
            adt = _Message(adt_at, 0, seq, event, writer.adt(s, event, adt_at))
            visits[s.visit_key] = adt
            messages.append(adt)
        orm = _Message(order_at, 1, seq, "ORM^O01", writer.orm(s, accession, placer, order_at))
        oru = _Message(
            report_at, 2, seq, "ORU^R01", writer.oru(s, accession, placer, report_at, lines)
        )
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
        entries.append((s, entry, [orm, oru], visits[s.visit_key]))

    messages.sort(key=lambda m: (m.at, m.rank, m.seq))
    names: dict[int, str] = {}
    for n, m in enumerate(messages, start=1):
        name = f"{n:05d}_{m.kind.replace('^', '_').lower()}.hl7"
        names[id(m)] = name
        run.files[name] = m.text.encode("utf-8")
        run.counts[m.kind] += 1
    studies = []
    for _, entry, (orm, oru), adt in entries:
        entry["adt_file"] = names[id(adt)] if adt else None
        entry["order_file"] = names[id(orm)]
        entry["report_file"] = names[id(oru)]
        studies.append(entry)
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


def check_profile(hospital: HospitalConfig) -> None:
    missing = [t for t in NEEDED_TYPES if t not in hospital.expected_message_types]
    if missing:
        raise UsageError(
            f"profile {hospital.hospital_id} does not expect {', '.join(missing)};"
            " the listener would refuse those messages.",
            hint="Add them to expected_message_types, or pick another --hospital.",
        )


def generate_from_synthea(path: Path, hospital: HospitalConfig, *, seed: int) -> SyntheaRun:
    """Read every Bundle under ``path`` and render the run. Writes nothing."""
    check_profile(hospital)
    files = bundle_files(path)
    planner = _Planner(hospital, seed)
    run = SyntheaRun(hospital_id=hospital.hospital_id, seed=seed)
    for file in files:
        source = display_key(file, path)
        planner.read(load_bundle(file, source), source)
        run.bundles += 1
    if planner.total == 0:
        raise UsageError(f"no ImagingStudy in the Bundles under {path}; nothing to write.")
    run.studies = planner.total
    run.skipped = planner.skipped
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
    "MAX_REPORT_TEXT_BYTES",
    "MAX_STUDIES",
    "Skip",
    "SyntheaRun",
    "bundle_files",
    "check_profile",
    "generate_from_synthea",
    "load_bundle",
    "write_run",
]
