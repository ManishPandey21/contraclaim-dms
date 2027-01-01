"""Records of the Master Contractual Event Register.

One register holds four records that build on each other, and the contractual
provisions they are measured against:

* ``chronology_assertions``      one thing one document says, at one place on
                                 one page of one revision (a Source Assertion);
* ``event_developments``         one assertion read as a step in one event;
* ``contractual_events``         the event itself, with a permanent identifier;
* ``contractual_issues``         a subject that groups events;
* ``contract_provision_entries`` an obligation, right, notice requirement or
                                 time limit derived from ONE authorised clause;
* ``obligation_instances``       one occurrence of such an entry in the project;
* ``potential_claims``           an early-warning assessment prepared for the
                                 represented party, never a shared record;
* ``project_party_roles``        who is the Employer, the Engineer and the
                                 Contractor under the Contract;
* ``register_revisions``         every change to any of the above;
* ``register_runs``              one processing of one revision of one document;
* ``register_snapshots``         a frozen list of records and their revisions.

What is stored and what is not (owner's rule of 26 December 2026: people can
verify evidence and correct its extraction, they cannot manufacture factual or
adjudicated status by selecting it):

* stored: where a record came from (``origin``: a rule, an AI model or a
  person), who reviewed it and who verified it, and attributed values such as
  the time a party claims or a named assessor assessed;
* never stored: that something is established, proven, a breach, time-barred,
  caused by a party or an entitlement. Those words are not fields of any model
  here (``FORBIDDEN_STORED_FIELDS`` and ``assert_storable`` keep it so). What a
  reader is shown is computed when the record is read:
  ``services/event_register/views.py``.

Nothing in this module reads or writes a database.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Any, Dict, FrozenSet, List, Mapping, Optional

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "FORBIDDEN_STORED_FIELDS",
    "AssertionKind",
    "AttributedValue",
    "ChronologyAssertion",
    "ContractProvisionEntry",
    "ContractualEvent",
    "ContractualIssue",
    "DateMention",
    "DevelopmentKind",
    "EventDevelopment",
    "ObligationInstance",
    "Origin",
    "PartyAppointment",
    "PartyRef",
    "PartyRepresentative",
    "PartyRole",
    "PotentialClaim",
    "PotentialClaimPerspective",
    "ProjectPartyRole",
    "ProvisionKind",
    "RecordState",
    "RegisterRevision",
    "RegisterRun",
    "RegisterSnapshot",
    "ReviewState",
    "RunStatus",
    "SourceCitation",
    "Stance",
    "TimeLimit",
    "TimeUnit",
    "assert_storable",
]

#: Words that describe a conclusion. No record of the register has a field
#: named with any of them, at any depth.
FORBIDDEN_STORED_FIELDS: FrozenSet[str] = frozenset(
    {
        "standing",
        "established",
        "is_established",
        "proven",
        "is_proven",
        "admitted_fact",
        "breach",
        "is_breach",
        "in_breach",
        "time_barred",
        "is_time_barred",
        "entitled",
        "entitlement_established",
        "caused_by",
        "responsible_party_determined",
        "liability",
        "compliance_state",
        "obligation_state",
        "lifecycle_stage",
    }
)


def assert_storable(document: Any, _path: str = "") -> None:
    """Refuse a document that would store a conclusion. Raises ``ValueError``."""
    if isinstance(document, Mapping):
        for key, value in document.items():
            if str(key) in FORBIDDEN_STORED_FIELDS:
                raise ValueError(
                    f"'{_path}{key}' is a conclusion and is not stored in the event register; it is computed at read"
                )
            assert_storable(value, f"{_path}{key}.")
    elif isinstance(document, (list, tuple)):
        for item in document:
            assert_storable(item, _path)


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=True)


# --------------------------------------------------------------------------- #
# Shared vocabulary
# --------------------------------------------------------------------------- #
class Origin(str, Enum):
    """Who or what first produced a record."""

    RULE = "rule"
    AI_MODEL = "ai_model"
    PERSON = "person"


class ReviewState(str, Enum):
    """How far people have checked a record against its source.

    ``reviewed``: one authorised person compared it with the source.
    ``verified``: a second, different person confirmed that. Neither makes the
    statement true; both say only that the record matches the document.
    """

    UNREVIEWED = "unreviewed"
    REVIEWED = "reviewed"
    VERIFIED = "verified"
    REJECTED = "rejected"


class RecordState(str, Enum):
    ACTIVE = "active"
    #: The source page or revision changed after the record was made.
    STALE = "stale"
    SUPERSEDED = "superseded"
    WITHDRAWN = "withdrawn"
    #: An event merged into another; its identifier still resolves.
    MERGED = "merged"


class PartyRole(str, Enum):
    """The role under the Contract. Not the party the user represents."""

    EMPLOYER = "employer"
    ENGINEER = "engineer"
    #: A person or firm the Engineer has delegated authority to. What it may do
    #: is what the delegation says, which is why it is not the same value as
    #: ``engineer``.
    ENGINEERS_REPRESENTATIVE = "engineers_representative"
    #: The consultant's appointment. Whether it is also the Engineer or the
    #: Engineer's Representative is a separate appointment of the same party.
    GENERAL_CONSULTANT = "general_consultant"
    PROJECT_MANAGEMENT_CONSULTANT = "project_management_consultant"
    CONTRACTOR = "contractor"
    SUBCONTRACTOR = "subcontractor"
    DESIGNER = "designer"
    AUTHORITY = "authority"
    OTHER = "other"
    UNIDENTIFIED = "unidentified"


class PartyRef(_Record):
    party_role: PartyRole = PartyRole.UNIDENTIFIED
    party_label: Optional[str] = Field(default=None, max_length=300)
    party_key: Optional[str] = Field(default=None, max_length=200)


class SourceCitation(_Record):
    """Where in the source a statement was read: document, revision, page, span."""

    document_id: str = Field(..., min_length=1, max_length=120)
    canonical_revision: int = Field(..., ge=0)
    canonical_sha256: Optional[str] = Field(default=None, max_length=64)
    page_number: int = Field(..., ge=1)
    start: int = Field(..., ge=0)
    end: int = Field(..., ge=0)
    page_content_sha256: Optional[str] = Field(default=None, max_length=64)
    quote_sha256: Optional[str] = Field(default=None, max_length=64)
    quote_len: Optional[int] = Field(default=None, ge=0)


class AttributedValue(_Record):
    """A quantity someone stated, with who stated it and where.

    Used for time and cost a party claims and for what a named person assessed.
    There is no field for an established or approved quantity: that is read
    from a verified decision document when the event is shown.
    """

    value: float
    unit: str = Field(..., min_length=1, max_length=40)
    stated_by: PartyRef
    #: ``claimed`` (a party's statement) or ``assessed`` (a named assessment).
    basis: str = Field(..., pattern="^(claimed|assessed)$")
    assertion_id: Optional[str] = Field(default=None, max_length=64)
    entered_by: Optional[str] = Field(default=None, max_length=120)
    entered_at: Optional[datetime] = None
    note: Optional[str] = Field(default=None, max_length=1000)


# --------------------------------------------------------------------------- #
# Source Assertion
# --------------------------------------------------------------------------- #
class AssertionKind(str, Enum):
    #: A contemporaneous record of something that happened.
    RECORD = "record"
    #: What a party says, asks, alleges, denies or reserves.
    POSITION = "position"
    #: A record signed or issued by more than one party.
    JOINT_RECORD = "joint_record"


class Stance(str, Enum):
    ALLEGES = "alleges"
    ADMITS = "admits"
    DENIES = "denies"
    DISPUTES = "disputes"
    RESERVES = "reserves"
    REQUESTS = "requests"
    INSTRUCTS = "instructs"
    UNDERTAKES = "undertakes"
    NOTIFIES = "notifies"


class DateMention(_Record):
    """One date found in a statement, with what kind of date it is."""

    #: ``occurrence`` (when the thing happened), ``document`` (date of the
    #: letter), ``notified``, ``received``, ``due`` or ``period_start`` / ``period_end``.
    date_type: str = Field(
        ..., pattern="^(occurrence|document|notified|received|due|period_start|period_end)$"
    )
    value: Optional[date] = None
    text_as_written: Optional[str] = Field(default=None, max_length=120)
    #: ``exact``, ``month``, ``approximate`` or ``not_stated``.
    precision: str = Field(default="exact", pattern="^(exact|month|approximate|not_stated)$")


class ChronologyAssertion(_Record):
    """One thing one document says, at one place. Shape: design of 11 Oct 2026, section 6.1."""

    assertion_id: str = Field(..., min_length=16, max_length=64)
    organization_id: str
    project_id: str
    citation: SourceCitation
    kind: AssertionKind
    event_type: Optional[str] = Field(default=None, max_length=80)
    dates: List[DateMention] = Field(default_factory=list)
    asserted_by: PartyRef = Field(default_factory=PartyRef)
    actor: Optional[PartyRef] = None
    affected_party: Optional[PartyRef] = None
    stance: Optional[Stance] = None
    #: A short restatement of the span. Never shown as the source's own words.
    proposition: str = Field(..., min_length=1, max_length=300)
    references: List[Dict[str, Any]] = Field(default_factory=list)
    amounts: List[Dict[str, Any]] = Field(default_factory=list)
    #: Clauses as the letter writes them. Text only: a citation to an authorised
    #: clause is a separate reviewed link, never made from this list.
    clause_mentions: List[Dict[str, Any]] = Field(default_factory=list)
    issue_codes: List[str] = Field(default_factory=list)
    origin: Origin
    extraction: Dict[str, Any] = Field(default_factory=dict)
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    review_state: ReviewState = ReviewState.UNREVIEWED
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    verified_by: Optional[str] = None
    verified_at: Optional[datetime] = None
    review_flags: List[str] = Field(default_factory=list)
    state: RecordState = RecordState.ACTIVE
    superseded_by_assertion_id: Optional[str] = None
    #: The version of the rules whose reading of the same revision took this statement's place.
    replaced_by_extractor: Optional[str] = None
    #: The statement of an earlier revision whose review this one carries (unchanged page).
    review_carried_from: Optional[str] = None
    run_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class PartyAppointment(_Record):
    """One role a party holds under the Contract of the project, and from when to when.

    A party may hold more than one: the General Consultant may also be
    appointed the Engineer's Representative, with the authority the delegation
    gives and no more. ``authority`` is that delegation in the Contract's or
    the appointing letter's words; it is a record of what was delegated, not a
    reading of whether an act was within it.
    """

    appointment_id: str = Field(..., min_length=1, max_length=64)
    role: PartyRole
    effective_from: Optional[date] = None
    effective_to: Optional[date] = None
    authority: Optional[str] = Field(default=None, max_length=2000)
    #: Documents of the project that record the appointment or the delegation.
    document_ids: List[str] = Field(default_factory=list, max_length=50)
    active: bool = True


class PartyRepresentative(_Record):
    """A named person who signs or acts for a party. Not a ContraClaim user account."""

    representative_id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=200)
    designation: Optional[str] = Field(default=None, max_length=200)
    email: Optional[str] = Field(default=None, max_length=255)
    #: What this person may do for the party, as the appointment or delegation says.
    authority: Optional[str] = Field(default=None, max_length=2000)
    effective_from: Optional[date] = None
    effective_to: Optional[date] = None
    document_ids: List[str] = Field(default_factory=list, max_length=50)
    active: bool = True


class ProjectPartyRole(_Record):
    """A contractual party of one project: who it is, under which names, and its roles.

    The record of the project's Contractual Parties. ``party_key`` is the
    party's permanent identifier within the project; every spelling in
    ``aliases`` resolves to it. ``party_label`` is the official name and
    ``party_role`` the primary role, which is what readers that know one role
    per party use. The same organisation is a separate record, with its own
    role, in every project it takes part in.
    """

    organization_id: str
    project_id: str
    party_key: str = Field(..., min_length=1, max_length=200)
    party_label: str = Field(..., min_length=1, max_length=300)
    party_role: PartyRole
    aliases: List[str] = Field(default_factory=list)
    short_name: Optional[str] = Field(default=None, max_length=120)
    abbreviation: Optional[str] = Field(default=None, max_length=40)
    email_domains: List[str] = Field(default_factory=list, max_length=20)
    letter_number_prefixes: List[str] = Field(default_factory=list, max_length=20)
    appointments: List[PartyAppointment] = Field(default_factory=list, max_length=20)
    representatives: List[PartyRepresentative] = Field(default_factory=list, max_length=100)
    #: ``None`` on records written before the field existed; read as active.
    active: Optional[bool] = None
    #: The organisation's entry in the Parties Involved address book, if any. Contact details live there.
    address_book_party_id: Optional[str] = Field(default=None, max_length=120)
    origin: Origin
    review_state: ReviewState = ReviewState.UNREVIEWED
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


# --------------------------------------------------------------------------- #
# Event Development, Contractual Event, Contractual Issue
# --------------------------------------------------------------------------- #
class DevelopmentKind(str, Enum):
    """What step in the life of an event a statement records."""

    OCCURRENCE = "occurrence"
    INSTRUCTION = "instruction"
    NOTICE = "notice"
    RESPONSE = "response"
    CONTINUING_IMPACT = "continuing_impact"
    CLAIM_SUBMISSION = "claim_submission"
    ASSESSMENT = "assessment"
    #: A party reports or relies on a determination. The determination itself
    #: counts only through a verified decision document (``decision_id``).
    DETERMINATION = "determination"
    RESOLUTION = "resolution"
    OTHER = "other"


class EventDevelopment(_Record):
    """One assertion read as a step in one event. Statement-to-event, never letter-to-event."""

    development_id: str = Field(..., min_length=16, max_length=64)
    organization_id: str
    project_id: str
    event_uuid: str
    #: The statement this development rests on. A development made by a person
    #: without a statement has none and can never reach the evidence-grade view.
    assertion_id: Optional[str] = None
    citation: Optional[SourceCitation] = None
    kind: DevelopmentKind
    development_date: Optional[date] = None
    date_type: Optional[str] = None
    document_date: Optional[date] = None
    summary: str = Field(..., min_length=1, max_length=1000)
    asserted_by: PartyRef = Field(default_factory=PartyRef)
    stance: Optional[Stance] = None
    #: Set when the step is a decision held as a decision document.
    decision_id: Optional[str] = None
    origin: Origin
    match: Dict[str, Any] = Field(default_factory=dict)
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    review_state: ReviewState = ReviewState.UNREVIEWED
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    verified_by: Optional[str] = None
    verified_at: Optional[datetime] = None
    review_flags: List[str] = Field(default_factory=list)
    state: RecordState = RecordState.ACTIVE
    superseded_at: Optional[datetime] = None
    #: Fields a person has edited; an automatic write leaves them alone.
    human_edited_fields: List[str] = Field(default_factory=list)
    #: The development of an earlier revision this one continues (same statement, unchanged page).
    carried_from_development_id: Optional[str] = None
    #: Set when a person rejects the development: it leaves every reading and stays on record.
    withdrawn_by: Optional[str] = None
    withdrawn_at: Optional[datetime] = None
    withdrawal_reason: Optional[str] = Field(default=None, max_length=2000)
    #: The event a person moved it from (move or split), and the one it came from at a merge.
    moved_from_event_uuid: Optional[str] = None
    merged_from_event_uuid: Optional[str] = None
    set_aside_by_merge_into: Optional[str] = None
    run_id: Optional[str] = None
    recorded_at: datetime
    updated_at: datetime


class ContractualEvent(_Record):
    """One event of the project. ``event_uuid`` and ``event_code`` never change and are never reused."""

    event_uuid: str = Field(..., min_length=32, max_length=32)
    event_code: str = Field(..., pattern=r"^EVT-[A-Z0-9]{1,16}-\d{6}$")
    organization_id: str
    project_id: str
    package_id: Optional[str] = None
    title: str = Field(..., min_length=1, max_length=300)
    description: Optional[str] = Field(default=None, max_length=4000)
    category: Optional[str] = Field(default=None, max_length=80)
    asset_type: Optional[str] = Field(default=None, max_length=120)
    location: Optional[str] = Field(default=None, max_length=300)
    work_type: Optional[str] = Field(default=None, max_length=120)
    issue_nature: Optional[str] = Field(default=None, max_length=120)
    issue_uuids: List[str] = Field(default_factory=list)
    originating_party: PartyRef = Field(default_factory=PartyRef)
    #: Claimed and assessed quantities, each attributed. Never summed.
    time_impact: List[AttributedValue] = Field(default_factory=list)
    cost_impact: List[AttributedValue] = Field(default_factory=list)
    origin: Origin
    review_state: ReviewState = ReviewState.UNREVIEWED
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    verified_by: Optional[str] = None
    verified_at: Optional[datetime] = None
    #: Fields a person set; an automatic run never overwrites them.
    human_edited_fields: List[str] = Field(default_factory=list)
    #: Open points for a reviewer, such as ``possible_duplicate``.
    review_flags: List[str] = Field(default_factory=list)
    #: The statement the event was opened for, when a run opened it.
    seed_assertion_id: Optional[str] = None
    state: RecordState = RecordState.ACTIVE
    merged_into_event_uuid: Optional[str] = None
    #: The event this one was opened from by a person's split.
    split_from_event_uuid: Optional[str] = None
    revision: int = Field(default=1, ge=1)
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class ContractualIssue(_Record):
    issue_uuid: str = Field(..., min_length=32, max_length=32)
    organization_id: str
    project_id: str
    title: str = Field(..., min_length=1, max_length=300)
    description: Optional[str] = Field(default=None, max_length=4000)
    issue_codes: List[str] = Field(default_factory=list)
    origin: Origin
    review_state: ReviewState = ReviewState.UNREVIEWED
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    state: RecordState = RecordState.ACTIVE
    revision: int = Field(default=1, ge=1)
    created_by: Optional[str] = None
    created_at: datetime
    updated_at: datetime


# --------------------------------------------------------------------------- #
# Contractual provisions and their occurrences
# --------------------------------------------------------------------------- #
class ProvisionKind(str, Enum):
    """Owner's list of 26 December 2026."""

    OBLIGATION = "obligation"
    RIGHT_OR_ENTITLEMENT = "right_or_entitlement"
    RESPONSIBILITY = "responsibility"
    POWER_OR_AUTHORITY = "power_or_authority"
    CONDITION_PRECEDENT = "condition_precedent"
    NOTICE_REQUIREMENT = "notice_requirement"
    TIME_LIMIT = "time_limit"
    EXCEPTION_OR_EXCLUSION = "exception_or_exclusion"
    REMEDY = "remedy"
    FINANCIAL_CONSEQUENCE = "financial_consequence"
    DEPENDENCY = "dependency"


class TimeUnit(str, Enum):
    DAYS = "days"
    WEEKS = "weeks"
    MONTHS = "months"
    YEARS = "years"
    #: Needs the project's working calendar, which the register does not hold.
    WORKING_DAYS = "working_days"


class TimeLimit(_Record):
    number: int = Field(..., ge=0, le=10000)
    unit: TimeUnit
    counted_from: str = Field(..., min_length=2, max_length=300)


class ContractProvisionEntry(_Record):
    """What ONE authorised clause provides. It has no authority beyond that clause."""

    entry_id: str = Field(..., min_length=32, max_length=32)
    organization_id: str
    project_id: str
    #: ``authority_graph.clause_key`` of the one clause this entry is derived from.
    clause_key: str = Field(..., min_length=5, max_length=600)
    source_document_id: str
    clause_no: str = Field(..., min_length=1, max_length=60)
    kind: ProvisionKind
    responsible_party: PartyRole = PartyRole.UNIDENTIFIED
    beneficiary: PartyRole = PartyRole.UNIDENTIFIED
    required_action: Optional[str] = Field(default=None, max_length=1000)
    triggering_event: Optional[str] = Field(default=None, max_length=1000)
    conditions: Optional[str] = Field(default=None, max_length=2000)
    time_limit: Optional[TimeLimit] = None
    exceptions: Optional[str] = Field(default=None, max_length=2000)
    consequence_of_non_compliance: Optional[str] = Field(default=None, max_length=2000)
    applicable_scc_amendment: Optional[str] = Field(default=None, max_length=300)
    discipline: Optional[str] = Field(default=None, max_length=120)
    document_precedence: Optional[str] = Field(default=None, max_length=300)
    origin: Origin
    proposed_by: Optional[str] = None
    review_state: ReviewState = ReviewState.UNREVIEWED
    verified_by: Optional[str] = None
    verified_at: Optional[datetime] = None
    #: Fingerprint of the clause's wording, revision and amending items at the
    #: moment of verification. A different fingerprint at read withholds the entry.
    verified_clause_fingerprint: Optional[str] = Field(default=None, max_length=64)
    #: Set when the clause was corrected, amended, superseded or deauthorised
    #: after verification. The entry is kept and withheld until reviewed again.
    reassessment_required: bool = False
    reassessment_reason: Optional[str] = Field(default=None, max_length=1000)
    state: RecordState = RecordState.ACTIVE
    revision: int = Field(default=1, ge=1)
    created_at: datetime
    updated_at: datetime


class ObligationInstance(_Record):
    """One occurrence of a provision entry in the project.

    What is stored is the occurrence: which entry, what triggered it and when,
    and which document answered it. Whether it is pending, met, met late or
    missed is computed when it is read (``lifecycle.obligation_state``).
    """

    instance_id: str = Field(..., min_length=16, max_length=64)
    organization_id: str
    project_id: str
    entry_id: str
    event_uuid: Optional[str] = None
    trigger_development_id: Optional[str] = None
    trigger_date: Optional[date] = None
    #: ``occurrence``, ``document``, ``notified`` or ``received``: which date the trigger date is.
    trigger_date_type: Optional[str] = None
    responding_development_id: Optional[str] = None
    responding_document_id: Optional[str] = None
    response_date: Optional[date] = None
    origin: Origin
    review_state: ReviewState = ReviewState.UNREVIEWED
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    state: RecordState = RecordState.ACTIVE
    created_at: datetime
    updated_at: datetime


# --------------------------------------------------------------------------- #
# Potential Claims Register
# --------------------------------------------------------------------------- #
class PotentialClaimPerspective(str, Enum):
    CONTRACTOR_CLAIM = "contractor_claim"
    EMPLOYER_COUNTERCLAIM = "employer_counterclaim"


class PotentialClaim(_Record):
    """An early-warning assessment prepared for the represented party.

    It is an assessment with an author. It is distinct from a submitted,
    determined, settled or adjudicated claim and is never part of the shared
    reading of an event.
    """

    potential_claim_uuid: str = Field(..., min_length=32, max_length=32)
    organization_id: str
    project_id: str
    perspective: PotentialClaimPerspective
    #: Revision of the project's represented-party record this was prepared under.
    represented_party_revision: Optional[int] = None
    title: str = Field(..., min_length=1, max_length=300)
    event_uuids: List[str] = Field(default_factory=list)
    issue_uuids: List[str] = Field(default_factory=list)
    provision_entry_ids: List[str] = Field(default_factory=list)
    obligation_instance_ids: List[str] = Field(default_factory=list)
    potential_time_exposure: List[AttributedValue] = Field(default_factory=list)
    potential_cost_exposure: List[AttributedValue] = Field(default_factory=list)
    supporting_development_ids: List[str] = Field(default_factory=list)
    contrary_development_ids: List[str] = Field(default_factory=list)
    evidence_gaps: List[str] = Field(default_factory=list)
    recommended_actions: List[str] = Field(default_factory=list)
    #: Set only by linking a claim that was actually submitted.
    linked_claim_id: Optional[str] = None
    origin: Origin
    assessed_by: Optional[str] = None
    review_state: ReviewState = ReviewState.UNREVIEWED
    reviewed_by: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    state: RecordState = RecordState.ACTIVE
    revision: int = Field(default=1, ge=1)
    created_at: datetime
    updated_at: datetime


# --------------------------------------------------------------------------- #
# History, runs, snapshots
# --------------------------------------------------------------------------- #
class RegisterRevision(_Record):
    revision_id: str
    organization_id: str
    project_id: str
    record_kind: str = Field(
        ...,
        pattern="^(assertion|development|event|issue|provision_entry|obligation_instance|potential_claim|party_role)$",
    )
    record_id: str
    revision: int = Field(..., ge=1)
    action: str = Field(..., min_length=2, max_length=60)
    actor_id: Optional[str] = None
    origin: Origin
    reason: Optional[str] = Field(default=None, max_length=2000)
    before: Optional[Dict[str, Any]] = None
    after: Optional[Dict[str, Any]] = None
    at: datetime


class RunStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SUPERSEDED = "superseded"


class RegisterRun(_Record):
    """One processing of one revision of one document by one extractor version."""

    run_id: str = Field(..., min_length=16, max_length=64)
    organization_id: str
    project_id: str
    document_id: str
    canonical_revision: int = Field(..., ge=0)
    extractor: str = Field(..., min_length=3, max_length=120)
    trigger: str = Field(..., pattern="^(upload|revision|metadata_correction|manual|historical)$")
    status: RunStatus = RunStatus.QUEUED
    attempts: int = Field(default=0, ge=0)
    lease_owner: Optional[str] = None
    lease_expires_at: Optional[datetime] = None
    counts: Dict[str, int] = Field(default_factory=dict)
    #: A dry run reads and reports what it would write, and writes nothing.
    dry_run: bool = False
    error: Optional[str] = Field(default=None, max_length=2000)
    created_at: datetime
    updated_at: datetime


class RegisterSnapshot(_Record):
    """A frozen list of records and their revisions, for an evidence freeze or an export."""

    snapshot_id: str
    organization_id: str
    project_id: str
    purpose: str = Field(..., pattern="^(evidence_freeze|export|as_of)$")
    view: str = Field(..., pattern="^(live_working|reviewed|evidence_grade)$")
    as_of: datetime
    #: ``[{"kind": ..., "id": ..., "revision": ...}]`` in a stable order.
    members: List[Dict[str, Any]] = Field(default_factory=list)
    digest: str = Field(..., min_length=64, max_length=64)
    created_by: Optional[str] = None
    created_at: datetime
