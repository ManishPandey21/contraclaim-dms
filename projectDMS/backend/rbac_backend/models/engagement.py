"""The represented party of an engagement, and the conflict-of-interest review of staff allocations.

An *engagement* is one organisation's work on one of its project records. Its
represented-party record says which contractual party that work is done for.
It is stated by an authorised person and never worked out from a job title, an
organisation's name or a system role; until someone states it, it is "not set".

It decides the perspective of advice, analysis and drafting. It is not part of
either knowledge graph, changes no contractual record and grants no access.
"""

from __future__ import annotations

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator


class ContractualParty(str, Enum):
    CONTRACTOR = "contractor"
    EMPLOYER = "employer"
    ENGINEER = "engineer"  # the Engineer or General Consultant under the Contract
    SUBCONTRACTOR = "subcontractor"
    OTHER = "other"


class ActingAs(str, Enum):
    #: The organisation using ContraClaim is itself the contractual party.
    THE_PARTY = "the_party"
    #: The organisation advises or acts for that party (a contract management
    #: or claims consultancy, for example) and is not itself party to the Contract.
    ADVISER_TO_THE_PARTY = "adviser_to_the_party"


def _clean(value: Optional[str]) -> Optional[str]:
    text = " ".join(str(value).split()) if value is not None else ""
    return text or None


class RepresentedPartyRequest(BaseModel):
    organization_id: str = Field(..., min_length=1, max_length=120)
    project_id: str = Field(..., min_length=1, max_length=120)
    represented_party: ContractualParty
    #: The party's name as the Contract gives it.
    represented_party_name: str = Field(..., min_length=2, max_length=300)
    acting_as: ActingAs
    #: The capacity in which the represented party acts under the Contract, in
    #: the person's own words ("Lead member of the joint venture", "Engineer
    #: appointed under Sub-Clause 3.1").
    capacity: str = Field(..., min_length=3, max_length=500)
    #: Who correspondence is normally written by and to. A starting point for a
    #: letter; each letter still names its own author and recipient.
    correspondence_author: Optional[str] = Field(default=None, max_length=300)
    correspondence_recipient_party: Optional[ContractualParty] = None
    correspondence_recipient: Optional[str] = Field(default=None, max_length=300)
    #: Required to change a record that is already set.
    reason: Optional[str] = Field(default=None, max_length=1000)
    #: The revision the caller read; a change against an older one is refused.
    expected_revision: Optional[int] = Field(default=None, ge=0)

    @field_validator("represented_party_name", "capacity", "correspondence_author",
                     "correspondence_recipient", "reason", mode="before")
    @classmethod
    def _tidy(cls, value: Optional[str]) -> Optional[str]:
        return _clean(value)


class ProjectRef(BaseModel):
    organization_id: str = Field(..., min_length=1, max_length=120)
    project_id: str = Field(..., min_length=1, max_length=120)


class ProjectLinkRelation(str, Enum):
    #: The two records are one organisation's and another's record of the same real project.
    SAME = "same_real_project"
    #: The two records look alike (same contract or project code) and are not the same project.
    DISTINCT = "not_the_same_project"


class ProjectLinkRequest(BaseModel):
    projects: List[ProjectRef] = Field(..., min_length=2, max_length=2)
    relation: ProjectLinkRelation = ProjectLinkRelation.SAME
    reason: str = Field(..., min_length=10, max_length=1000)

    @field_validator("reason", mode="before")
    @classmethod
    def _tidy(cls, value: Optional[str]) -> Optional[str]:
        return _clean(value)


class RemoveProjectLinkRequest(BaseModel):
    reason: str = Field(..., min_length=10, max_length=1000)


class ConflictDecision(str, Enum):
    APPROVE = "approve"
    REJECT = "reject"


class ConflictDecisionRequest(BaseModel):
    decision: ConflictDecision
    #: Why the engagement is allowed or refused. Required either way.
    reason: str = Field(..., min_length=20, max_length=4000)
    #: The confidentiality safeguards that apply (separate teams, no shared
    #: files, ...). Required to approve.
    safeguards: Optional[str] = Field(default=None, max_length=4000)
    #: What consent the clients have given, or why none is needed. Required to approve.
    client_consent: Optional[str] = Field(default=None, max_length=4000)

    @field_validator("reason", "safeguards", "client_consent", mode="before")
    @classmethod
    def _tidy(cls, value: Optional[str]) -> Optional[str]:
        return _clean(value)
