"""Stored, person-confirmed structure of a conditions-of-contract file.

:mod:`document_structure` proposes which pages of a file are the General
Conditions, which are a part of the Special Conditions, and what each Special
Conditions item does to a General Conditions clause. :mod:`precedence` holds a
contract's order of priority. Neither stores or decides anything.

This service is where a person's decision is recorded and takes effect:

* a proposal is stored for one document and changes no clause record;
* a Super Admin confirms the section map (as proposed or corrected), with a
  reason. Only then does every clause record of the document receive its
  section, and cover and contents lines are shut out of AI use;
* each Special Conditions item is kept as its own record, with both its own
  wording and source pages, and counts as evidence only once a person has
  verified the reading of it;
* a project's order of priority and its rule for which part of the Special
  Conditions a kind of work reads are configuration per project, confirmed by
  a person. Nothing about any one contract is written into the code.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ...core.permissions import Permissions
from .document_structure import (
    ModificationEffect,
    SectionKind,
    parse_special_condition_items,
    propose_sections,
    sequence_gaps,
)
from .precedence import (
    DisciplineRule,
    Modification,
    PrecedenceEntry,
    PrecedenceError,
    PrecedenceProfile,
    clean_profile_fields,
)

#: Sections whose lines are not contractual provisions.
NON_PROVISION_SECTIONS = (SectionKind.COVER.value, SectionKind.CONTENTS.value)

_SECTION_FIELDS = (
    "kind",
    "page_start",
    "page_end",
    "heading",
    "part",
    "part_scope",
    "parent_kind",
    "parent_part",
    "label",
)


class ContractStructureError(ValueError):
    """The request cannot be carried out, and says why."""


class ContractStructureNotFound(LookupError):
    """No stored structure, item or profile answers to that identifier."""


def _value(item: Any) -> Any:
    return getattr(item, "value", item)


def normalise_sections(sections: Iterable[Dict[str, Any]], page_count: int) -> List[Dict[str, Any]]:
    """Validate a section map: known kinds, real pages, no page claimed twice."""
    kinds = {kind.value for kind in SectionKind}
    cleaned: List[Dict[str, Any]] = []
    for raw in sections:
        kind = str(_value(raw.get("kind")) or "").strip()
        if kind not in kinds:
            raise ContractStructureError(f"unknown section kind {kind!r}")
        try:
            start, end = int(raw["page_start"]), int(raw["page_end"])
        except (KeyError, TypeError, ValueError):
            raise ContractStructureError("every section needs a first and a last page") from None
        if start < 1 or end < start or (page_count and end > page_count):
            raise ContractStructureError(f"section pages {start}-{end} are outside the document")
        part = str(raw.get("part") or "").strip() or None
        parent_kind = str(_value(raw.get("parent_kind")) or "").strip() or None
        if parent_kind and parent_kind not in kinds:
            raise ContractStructureError(f"unknown parent section kind {parent_kind!r}")
        cleaned.append(
            {
                "kind": kind,
                "page_start": start,
                "page_end": end,
                "heading": str(raw.get("heading") or "").strip(),
                "part": part,
                "part_scope": str(raw.get("part_scope") or "").strip() or None,
                "parent_kind": parent_kind,
                "parent_part": str(raw.get("parent_part") or "").strip() or None,
                "label": str(raw.get("label") or "").strip() or None,
            }
        )
    cleaned.sort(key=lambda section: section["page_start"])
    for earlier, later in zip(cleaned, cleaned[1:]):
        if later["page_start"] <= earlier["page_end"]:
            raise ContractStructureError(
                f"page {later['page_start']} is placed in two sections; a page belongs to one"
            )
    if not cleaned:
        raise ContractStructureError("a section map needs at least one section")
    return cleaned


def section_for_page(sections: Sequence[Dict[str, Any]], page: Optional[int]) -> Optional[Dict[str, Any]]:
    if not page:
        return None
    for section in sections:
        if section["page_start"] <= int(page) <= section["page_end"]:
            return section
    return None


def clause_section_fields(section: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """What a clause record carries about the part of the file it stands in."""
    if section is None:
        return {
            "contract_section": SectionKind.UNCLASSIFIED.value,
            "special_conditions_part": None,
            "section_label": None,
            "excluded_from_ai": False,
        }
    kind = section["kind"]
    part = section.get("part") if kind == SectionKind.SPECIAL_CONDITIONS.value else None
    if part is None and section.get("parent_kind") == SectionKind.SPECIAL_CONDITIONS.value:
        part = section.get("parent_part")
    return {
        "contract_section": kind,
        "special_conditions_part": part,
        "section_label": section.get("label"),
        "excluded_from_ai": kind in NON_PROVISION_SECTIONS,
    }


def modification_from_record(record: Dict[str, Any], base_clause_no: Optional[str] = None) -> Modification:
    try:
        effect = ModificationEffect(str(record.get("effect") or ""))
    except ValueError:
        effect = ModificationEffect.UNSTATED
    return Modification(
        part=record.get("special_conditions_part"),
        item_no=str(record.get("item_no") or ""),
        base_clause_no=str(base_clause_no or record.get("base_clause_no") or ""),
        effect=effect,
        effect_phrase=str(record.get("effect_phrase") or ""),
        text=str(record.get("text") or ""),
        page_start=int(record.get("page_start") or 0),
        page_end=int(record.get("page_end") or 0),
        verified=bool(record.get("verified")),
    )


#: The seven ways a reviewer classifies a Special Conditions provision, and the
#: effect each has when the amended clause is worked out (see precedence.py).
AMENDMENT_CLASSIFICATIONS: Dict[str, str] = {
    "supplement": ModificationEffect.SUPPLEMENTS.value,
    "partial_modification": ModificationEffect.PARTIALLY_MODIFIES.value,
    "full_substitution": ModificationEffect.SUBSTITUTES.value,
    "deletion": ModificationEffect.DELETES.value,
    "new_independent_provision": ModificationEffect.ADDITIONAL.value,
    "clarification": ModificationEffect.READ_WITH.value,
    # The reviewer cannot say without a contractual reading: stays unverified.
    "applicability_requires_review": ModificationEffect.UNSTATED.value,
}
#: What the reader's own reading suggests, for a person to confirm or change.
#: An item the reader read as replacing a clause is proposed as a full
#: substitution only because the reader found words saying so; it is still
#: a proposal, and the express words must be given to verify it.
PROPOSED_CLASSIFICATION: Dict[str, Optional[str]] = {
    ModificationEffect.SUPPLEMENTS.value: "supplement",
    ModificationEffect.PARTIALLY_MODIFIES.value: "partial_modification",
    ModificationEffect.SUBSTITUTES.value: "full_substitution",
    ModificationEffect.DELETES.value: "deletion",
    ModificationEffect.ADDITIONAL.value: "new_independent_provision",
    ModificationEffect.READ_WITH.value: "clarification",
    ModificationEffect.DISAPPLIES.value: "applicability_requires_review",
    ModificationEffect.UNSTATED.value: "applicability_requires_review",
    ModificationEffect.PREAMBLE.value: None,
    ModificationEffect.NOT_USED.value: None,
}
#: A whole clause is replaced or removed only where the Special Conditions say so.
WHOLE_CLAUSE_CLASSIFICATIONS = ("full_substitution", "deletion")
TARGET_SCOPES = ("clause", "sub_clause", "paragraph", "sentence", "sub_item", "table", "other")
ITEM_REVISIONS = "contract_clause_revisions"


def _squash(text: Optional[str]) -> str:
    import re

    return re.sub(r"\s+", " ", text or "").strip().lower()


def item_order(item_no: Any) -> tuple:
    """Printed order of item numbers. A split item has a label such as ``35(b)``: it follows 35."""
    label = str(item_no or "").strip()
    number = re.match(r"\d+", label)
    if number is None:
        return (1, 0, label)
    return (0, int(number.group()), label[number.end():])


def clean_targets(targets: Optional[Iterable[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """The exact General Conditions clause, paragraph or sentence an item touches."""
    cleaned: List[Dict[str, Any]] = []
    for raw in targets or []:
        number = str(raw.get("base_clause_no") or "").strip()
        if not number:
            raise ContractStructureError("Every target names a General Conditions clause")
        scope = str(raw.get("scope") or "clause").strip()
        if scope not in TARGET_SCOPES:
            raise ContractStructureError(f"unknown target scope {scope!r}")
        locator = str(raw.get("locator") or "").strip()[:300]
        affected = str(raw.get("affected_text") or "").strip()[:4000]
        if scope != "clause" and not (locator or affected):
            raise ContractStructureError(
                f"Say which {scope.replace('_', ' ')} of the clause is affected, or quote its wording"
            )
        cleaned.append({"base_clause_no": number[:40], "scope": scope, "locator": locator, "affected_text": affected})
    return cleaned


class ContractStructureService:
    STRUCTURES = "contract_document_structures"
    MODIFICATIONS = "contract_clause_modifications"
    PROFILES = "contract_precedence_profiles"
    CLAUSES = "contract_clauses"

    def __init__(self, db: Any, policy_service: Any = None) -> None:
        self.db = db
        self.policy_service = policy_service

    # ------------------------------------------------------------------ #
    async def _authorize(self, current_user, permission, org_id, project_id) -> None:
        if self.policy_service is None:
            return
        await self.policy_service.authorize(
            current_user,
            permission,
            resource_type="contract_clause",
            organization_id=org_id,
            project_id=project_id,
        )

    def _require_superadmin(self, current_user, what: str) -> None:
        from ..scope_service import ScopeService

        if not ScopeService(self.db).is_superadmin(current_user):
            raise ContractStructureError(f"Only a Super Admin can {what}")

    @staticmethod
    def _reason(reason: Optional[str]) -> str:
        cleaned = (reason or "").strip()
        if len(cleaned) < 10:
            raise ContractStructureError("State the reason (at least 10 characters)")
        return cleaned

    async def _audit(self, action: str, current_user, scope: Dict[str, str], resource_type: str,
                     resource_id: str, reason: Optional[str], after: Dict[str, Any]) -> None:
        from ..audit_event_service import AuditEventService

        await AuditEventService(self.db).emit(
            action=action,
            actor_id=getattr(current_user, "id", None),
            resource_type=resource_type,
            resource_id=resource_id,
            organization_id=scope["org_id"],
            project_id=scope["project_id"],
            reason=reason,
            after=after,
        )

    async def _pages(self, document_id: str) -> List[tuple]:
        rows = await self.db.contract_ocr_pages.find({"document_id": str(document_id)}).to_list(length=None)
        by_page: Dict[int, str] = {}
        for row in rows:
            number = int(row.get("page_number") or 0)
            if number > 0:
                by_page[number] = str(row.get("cleaned_text") or row.get("text") or "")
        return [(number, by_page[number]) for number in sorted(by_page)]

    @staticmethod
    def _public(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if doc is None:
            return None
        out = {key: value for key, value in doc.items() if key != "_id"}
        for key, value in list(out.items()):
            if isinstance(value, datetime):
                out[key] = value.isoformat()
        return out

    def _item_records(self, document_id: str, scope: Dict[str, str], sections: Sequence[Dict[str, Any]],
                      pages: Sequence[tuple], now: datetime,
                      gaps: Optional[Dict[str, List[int]]] = None) -> List[Dict[str, Any]]:
        records: List[Dict[str, Any]] = []
        for section in sections:
            if section["kind"] != SectionKind.SPECIAL_CONDITIONS.value:
                continue
            own = [(n, t) for n, t in pages if section["page_start"] <= n <= section["page_end"]]
            part = section.get("part")
            parsed = parse_special_condition_items(own)
            if gaps is not None:
                gaps[str(part or "none")] = sequence_gaps(parsed)
            for item in parsed:
                records.append(
                    {
                        "modification_id": f"{document_id}:scc:{part or 'none'}:{item.item_no}",
                        "document_id": document_id,
                        **scope,
                        "special_conditions_part": part,
                        "part_scope": section.get("part_scope"),
                        "item_no": item.item_no,
                        "base_clause_no": item.base_clause_no,
                        "title": item.title,
                        "effect": item.effect.value,
                        "effect_phrase": item.effect_phrase,
                        "further_effects": [
                            {"base_clause_no": other, "effect": effect.value, "effect_phrase": phrase}
                            for other, effect, phrase in item.further_effects
                        ],
                        "text": item.text,
                        "page_start": item.page_start,
                        "page_end": item.page_end,
                        "amendment_classification": None,
                        "proposed_classification": PROPOSED_CLASSIFICATION.get(item.effect.value),
                        "verified": False,
                        "verified_by": None,
                        "verified_at": None,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
        return records

    # ------------------------------------------------------------------ #
    # Structure of one document
    # ------------------------------------------------------------------ #
    async def propose(self, current_user, *, document_id: str, org_id: str, project_id: str,
                      contract_id: str) -> Dict[str, Any]:
        """Read the stored page text and keep a proposal. Changes no clause record."""
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_CREATE, org_id, project_id)
        await self._authorize(current_user, Permissions.AI_CONTRACT_PROCESSING_RUN, org_id, project_id)
        existing = await self.db[self.STRUCTURES].find_one({"document_id": document_id})
        if existing and existing.get("status") == "confirmed":
            raise ContractStructureError(
                "This document's structure is confirmed; correct it by confirming a corrected section map"
            )
        pages = await self._pages(document_id)
        if not pages:
            raise ContractStructureError("This document has no stored page text to read")
        sections = [
            {field: _value(getattr(section, field)) for field in _SECTION_FIELDS}
            for section in propose_sections(pages)
        ]
        now = datetime.utcnow()
        scope = {"org_id": org_id, "project_id": project_id, "contract_id": contract_id}
        gaps: Dict[str, List[int]] = {}
        items = self._item_records(document_id, scope, sections, pages, now, gaps)
        record = {
            "document_id": document_id,
            **scope,
            "status": "proposed",
            "page_count": len(pages),
            "sections": sections,
            # Item numbers the text does not show, per part: for a person to
            # check against the printed document. Reported, never filled.
            "item_numbers_not_found": gaps,
            "proposed_items": [
                {key: item[key] for key in ("special_conditions_part", "item_no", "base_clause_no", "title",
                                            "effect", "effect_phrase", "page_start", "page_end")}
                for item in items
            ],
            "proposed_by": getattr(current_user, "id", None),
            "proposed_at": now,
            "confirmed_by": None,
            "confirmed_at": None,
            "updated_at": now,
        }
        await self.db[self.STRUCTURES].update_one(
            {"document_id": document_id}, {"$set": record}, upsert=True
        )
        return self._public(record) or {}

    async def get(self, current_user, *, document_id: str, org_id: str, project_id: str) -> Dict[str, Any]:
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_READ, org_id, project_id)
        structure = await self.db[self.STRUCTURES].find_one({"document_id": document_id})
        items = await self.db[self.MODIFICATIONS].find({"document_id": document_id}).to_list(length=None)
        items.sort(key=lambda item: (str(item.get("special_conditions_part") or ""), item_order(item.get("item_no"))))
        counts: Dict[str, int] = {}
        async for row in self.db[self.CLAUSES].find(
            {"document_id": document_id}, {"contract_section": 1, "special_conditions_part": 1}
        ):
            key = str(row.get("contract_section") or "not_classified")
            if row.get("special_conditions_part"):
                key = f"{key}:{row['special_conditions_part']}"
            counts[key] = counts.get(key, 0) + 1
        return {
            "document_id": document_id,
            "structure": self._public(structure),
            "special_condition_items": [self._public(item) for item in items],
            "clause_records_by_section": counts,
        }

    async def confirm(self, current_user, *, document_id: str, org_id: str, project_id: str,
                      contract_id: str, reason: str,
                      sections: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """A Super Admin's decision that this is how the file divides.

        Every clause record of the document then receives its section. Cover
        and contents lines are shut out of AI use and lose any authorisation.
        The Special Conditions items are read again from the confirmed pages
        and kept unverified: confirming where a part begins is not confirming
        what each of its items does.
        """
        reason = self._reason(reason)
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_CREATE, org_id, project_id)
        self._require_superadmin(current_user, "confirm a contract document's structure")
        existing = await self.db[self.STRUCTURES].find_one({"document_id": document_id})
        if sections is None:
            if not existing:
                raise ContractStructureNotFound("No proposal is stored for this document; propose first")
            sections = list(existing.get("sections") or [])
        pages = await self._pages(document_id)
        if not pages:
            raise ContractStructureError("This document has no stored page text to read")
        confirmed = normalise_sections(sections, page_count=max(n for n, _ in pages))
        now = datetime.utcnow()
        scope = {"org_id": org_id, "project_id": project_id, "contract_id": contract_id}
        actor_id = getattr(current_user, "id", None)

        # Items: keep a person's earlier verification only where the item is
        # unchanged in part, number, clause and wording.
        earlier = {
            item["modification_id"]: item
            async for item in self.db[self.MODIFICATIONS].find({"document_id": document_id})
        }
        gaps: Dict[str, List[int]] = {}
        items = self._item_records(document_id, scope, confirmed, pages, now, gaps)
        kept_ids: set = set()
        for index, item in enumerate(items):
            before = earlier.get(item["modification_id"])
            if before and before.get("corrected_by_person"):
                # A person corrected this item against the printed page: their
                # record stands whole, whatever the reader makes of the text now.
                items[index] = {key: value for key, value in before.items() if key != "_id"}
                kept_ids.add(item["modification_id"])
                continue
            if before and before.get("verified") and before.get("text") == item["text"]:
                for key in ("verified", "verified_by", "verified_at", "verification_reason", "effect",
                            "effect_phrase", "base_clause_no", "created_at", "amendment_classification",
                            "targets", "express_basis", "disciplines", "effective_text", "record_revision",
                            "verified_label", "effect_set_by_person"):
                    if key in before:
                        item[key] = before[key]
        # An item a person added because the reader did not find it is kept.
        present = {item["modification_id"] for item in items}
        for modification_id, before in earlier.items():
            if modification_id not in present and before.get("origin") == "added_by_person":
                items.append({key: value for key, value in before.items() if key != "_id"})
        await self.db[self.MODIFICATIONS].delete_many({"document_id": document_id})
        if items:
            await self.db[self.MODIFICATIONS].insert_many([dict(item) for item in items])

        counts, withdrawn = await apply_sections_to_clauses(self.db, document_id, confirmed, now)

        revision = int((existing or {}).get("revision") or 0) + 1
        record = {
            "document_id": document_id,
            **scope,
            "status": "confirmed",
            "page_count": len(pages),
            "sections": confirmed,
            "revision": revision,
            "confirmed_by": actor_id,
            "confirmed_at": now,
            "confirmation_reason": reason,
            "item_numbers_not_found": gaps,
            "updated_at": now,
        }
        await self.db[self.STRUCTURES].update_one(
            {"document_id": document_id},
            {"$set": record, "$unset": {"proposed_items": ""}, "$setOnInsert": {"proposed_at": now}},
            upsert=True,
        )
        summary = {
            "document_id": document_id,
            "revision": revision,
            "sections": len(confirmed),
            "clause_records_by_section": counts,
            "clause_records_excluded_from_ai": sum(counts.get(kind, 0) for kind in NON_PROVISION_SECTIONS),
            "authorisations_withdrawn": withdrawn,
            "special_condition_items": len(items),
            "special_condition_items_unverified": sum(1 for item in items if not item["verified"]),
            "item_numbers_not_found": gaps,
        }
        from .authority_graph import reconcile_after_change

        summary["authority_graph"] = await reconcile_after_change(self.db, [document_id])
        await self._audit("contract_structure.confirmed", current_user, scope, "contract_document",
                          document_id, reason, summary)
        return summary

    async def rebuild_general_conditions(self, current_user, *, document_id: str, org_id: str,
                                         project_id: str, contract_id: str, reason: str,
                                         word_source: Any = None) -> Dict[str, Any]:
        """A Super Admin has the General Conditions clause records rebuilt
        from the page layout of the stored PDF (margin titles kept apart from
        the wording). Needs a confirmed structure. Earlier records of those
        pages are retired, not deleted; nothing is authorised for AI."""
        from .agent import ClauseChunkingAgent
        from .general_conditions_rebuild import (
            GeneralConditionsRebuildError,
            apply_rebuild,
            general_conditions_ranges,
            plan_rebuild,
            stored_pdf_words,
        )

        reason = self._reason(reason)
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_CREATE, org_id, project_id)
        self._require_superadmin(current_user, "rebuild the General Conditions clause records")
        structure = await self.db[self.STRUCTURES].find_one({"document_id": document_id})
        if not structure or structure.get("status") != "confirmed":
            raise ContractStructureError("Confirm the document's structure first")
        sections = list(structure.get("sections") or [])
        document = await _find_document(self.db, document_id)
        if not document:
            raise ContractStructureNotFound("Contract document not found")
        try:
            ranges = general_conditions_ranges(sections)
            if not ranges:
                raise GeneralConditionsRebuildError("The confirmed structure has no General Conditions section")
            page_words = await (word_source or stored_pdf_words)(document, ranges)
            plan = plan_rebuild(sections, page_words)
            agent = ClauseChunkingAgent(self.db, policy_service=self.policy_service)
            scope = agent.scope_for_document(document, document_id)
            now = datetime.utcnow()
            summary = await apply_rebuild(self.db, agent, scope, sections, plan, now=now)
        except GeneralConditionsRebuildError as exc:
            raise ContractStructureError(str(exc)) from exc
        actor_id = getattr(current_user, "id", None)
        await self.db[self.STRUCTURES].update_one(
            {"document_id": document_id},
            {"$set": {
                "general_conditions_rebuild": {
                    "reader": summary["reader"],
                    "rebuilt_by": actor_id,
                    "rebuilt_at": now,
                    "reason": reason,
                    "clauses_read": summary["clauses_read"],
                    "clauses_needing_start_review": summary["clauses_needing_start_review"],
                },
                "updated_at": now,
            }},
        )
        summary["document_id"] = document_id
        from .authority_graph import reconcile_after_change

        summary["authority_graph"] = await reconcile_after_change(self.db, [document_id])
        await self._audit(
            "contract_structure.general_conditions_rebuilt", current_user,
            {"org_id": org_id, "project_id": project_id, "contract_id": contract_id},
            "contract_document", document_id, reason, summary,
        )
        return summary

    async def verify_item(self, current_user, *, modification_id: str, reason: str,
                          effect: Optional[str] = None, base_clause_no: Optional[str] = None,
                          verified: bool = True, selection: Any = None) -> Dict[str, Any]:
        """A person confirms, or corrects, what one Special Conditions item does."""
        reason = self._reason(reason)
        item = await self.db[self.MODIFICATIONS].find_one({"modification_id": modification_id})
        if not item:
            raise ContractStructureNotFound(modification_id)
        scope = {key: str(item.get(key) or "") for key in ("org_id", "project_id", "contract_id")}
        if selection is not None:
            # The item is held to the navbar selection, like its document.
            await selection.require_record(
                {"organization_id": scope["org_id"], "project_id": scope["project_id"]}
            )
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_CREATE, scope["org_id"], scope["project_id"])
        self._require_superadmin(current_user, "verify a Special Conditions item")
        updates: Dict[str, Any] = {}
        if effect is not None:
            try:
                updates["effect"] = ModificationEffect(effect).value
            except ValueError:
                raise ContractStructureError(f"unknown effect {effect!r}") from None
            if updates["effect"] != item.get("effect"):
                updates["effect_phrase"] = ""
                updates["effect_set_by_person"] = True
        if base_clause_no is not None:
            updates["base_clause_no"] = base_clause_no.strip() or None
        final_effect = updates.get("effect", item.get("effect"))
        final_base = updates.get("base_clause_no", item.get("base_clause_no"))
        if verified and final_effect == ModificationEffect.UNSTATED.value:
            raise ContractStructureError(
                "State what this item does to the clause before verifying it; the document does not say"
            )
        no_base_needed = (ModificationEffect.ADDITIONAL.value, ModificationEffect.PREAMBLE.value,
                          ModificationEffect.NOT_USED.value)
        if verified and final_effect not in no_base_needed and not final_base:
            raise ContractStructureError("Name the General Conditions clause this item concerns")
        whole = (ModificationEffect.SUBSTITUTES.value, ModificationEffect.DELETES.value)
        phrase = updates.get("effect_phrase", item.get("effect_phrase")) or item.get("express_basis")
        if verified and final_effect in whole and not phrase:
            # Never assumed: a whole clause is replaced or deleted only where
            # the Special Conditions say so, in words that can be pointed to.
            raise ContractStructureError(
                "The document's words for replacing or deleting the whole clause are not recorded; "
                "classify this provision and quote them"
            )
        now = datetime.utcnow()
        updates.update(
            verified=bool(verified),
            verified_by=getattr(current_user, "id", None) if verified else None,
            verified_at=now if verified else None,
            verification_reason=reason,
            updated_at=now,
        )
        if "effect" in updates and updates["effect"] != item.get("effect"):
            # The older statement of effect is kept in step with the classification.
            updates["amendment_classification"] = PROPOSED_CLASSIFICATION.get(updates["effect"])
        updates.pop("updated_at", None)
        merged = await self._write_item(item, action="verified" if verified else "verification_withdrawn",
                                        reason=reason, current_user=current_user, updates=updates,
                                        expected_revision=None, now=now)
        updates = {key: merged[key] for key in merged if merged.get(key) != item.get(key)}
        after = {key: updates.get(key, item.get(key)) for key in
                 ("special_conditions_part", "item_no", "base_clause_no", "effect", "verified")}
        await self._audit("contract_structure.item_verified", current_user, scope,
                          "contract_clause_modification", modification_id, reason, after)
        return self._public({**item, **updates}) or {}

    # ------------------------------------------------------------------ #
    # Special Conditions items: classification, correction, history
    # ------------------------------------------------------------------ #
    async def _held_item(self, current_user, modification_id: str, selection: Any,
                         permissions: Sequence[str]) -> Dict[str, Any]:
        item = await self.db[self.MODIFICATIONS].find_one({"modification_id": modification_id})
        if not item:
            raise ContractStructureNotFound(modification_id)
        if selection is not None:
            await selection.require_record(
                {"organization_id": str(item.get("org_id") or ""), "project_id": str(item.get("project_id") or "")}
            )
        for permission in permissions:
            await self._authorize(current_user, permission, str(item.get("org_id") or ""),
                                  str(item.get("project_id") or ""))
        return item

    async def _write_item(self, item: Dict[str, Any], *, action: str, reason: str, current_user,
                          updates: Dict[str, Any], expected_revision: Optional[int], now: datetime,
                          correction: bool = False) -> Dict[str, Any]:
        """One guarded write to an item and its history row. A stale write changes nothing."""
        from .correction_service import ClauseCorrectionService, ClauseRevisionConflict, _actor_label

        await ClauseCorrectionService(self.db).ensure_indexes()
        modification_id = str(item["modification_id"])
        current = int(item.get("record_revision") or 0)
        if expected_revision is not None and int(expected_revision) != current:
            raise ClauseRevisionConflict(modification_id, current)
        fields = {key: value for key, value in updates.items() if item.get(key) != value}
        if correction:
            fields["corrected_by_person"] = True
            if "original_extraction" not in item:
                fields["original_extraction"] = {
                    key: item.get(key) for key in ("item_no", "base_clause_no", "title", "text", "page_start",
                                                   "page_end", "effect", "effect_phrase", "special_conditions_part")
                }
                fields["original_extraction"]["captured_at"] = now
        fields["record_revision"] = current + 1
        fields["updated_at"] = now
        guard = {"modification_id": modification_id,
                 "record_revision": current if current else {"$in": [None, 0]}}
        result = await self.db[self.MODIFICATIONS].update_one(guard, {"$set": fields})
        if not getattr(result, "matched_count", 0):
            latest = await self.db[self.MODIFICATIONS].find_one({"modification_id": modification_id})
            raise ClauseRevisionConflict(modification_id, int((latest or {}).get("record_revision") or 0))
        keys = [key for key in fields if key not in ("updated_at", "original_extraction")]
        await self.db[ITEM_REVISIONS].insert_one({
            "resource_type": "scc_item",
            "resource_id": modification_id,
            "revision": current + 1,
            "org_id": item.get("org_id"),
            "project_id": item.get("project_id"),
            "contract_id": item.get("contract_id"),
            "document_id": item.get("document_id"),
            "action": action,
            "material": bool(correction),
            "reason": reason,
            "actor_id": getattr(current_user, "id", None),
            "actor_label": _actor_label(current_user),
            "at": now,
            "before": {key: item.get(key) for key in keys},
            "after": {key: fields[key] for key in keys},
        })
        from .authority_graph import reconcile_after_change

        # A verified item is an amendment link in the authority graph; one
        # whose verification was withdrawn or whose target changed is not.
        await reconcile_after_change(self.db, [item.get("document_id")])
        return {**item, **fields}

    async def classify_item(self, current_user, *, modification_id: str, classification: str, reason: str,
                            targets: Optional[List[Dict[str, Any]]] = None, express_basis: Optional[str] = None,
                            disciplines: Optional[List[str]] = None, effective_text: Optional[str] = None,
                            verified: bool = True, expected_revision: Optional[int] = None,
                            selection: Any = None) -> Dict[str, Any]:
        """A Super Admin states what a Special Conditions provision does, and to what.

        A whole clause is recorded as replaced or deleted only when the words
        of the item that say so are given and are found in the item. Each
        part's item is its own record: nothing here joins Part 1 with Part 2.
        """
        reason = self._reason(reason)
        if classification not in AMENDMENT_CLASSIFICATIONS:
            raise ContractStructureError(f"unknown amendment classification {classification!r}")
        item = await self._held_item(current_user, modification_id, selection, [Permissions.CONTRACT_CLAUSE_CREATE])
        self._require_superadmin(current_user, "classify a Special Conditions provision")
        cleaned = clean_targets(targets)
        basis = (express_basis or "").strip()[:1000]
        needs_review = classification == "applicability_requires_review"
        if classification == "new_independent_provision":
            if cleaned:
                raise ContractStructureError(
                    "A new independent provision amends no General Conditions clause; "
                    "list related clauses on the clause record instead"
                )
        elif not cleaned and not needs_review:
            raise ContractStructureError("Name the General Conditions clause this provision affects")
        if classification in WHOLE_CLAUSE_CLASSIFICATIONS:
            if any(target["scope"] != "clause" for target in cleaned):
                raise ContractStructureError(
                    "A provision that replaces or deletes part of a clause is a partial modification, "
                    "not a full substitution or deletion"
                )
            if not basis:
                raise ContractStructureError(
                    "Quote the words of the Special Conditions that expressly replace or delete the whole clause"
                )
            if _squash(basis) not in _squash(str(item.get("text") or "") + " " + str(item.get("title") or "")):
                raise ContractStructureError(
                    "Those words are not in this provision as stored; quote it exactly, or correct its wording first"
                )
        now = datetime.utcnow()
        actor_id = getattr(current_user, "id", None)
        is_verified = bool(verified) and not needs_review
        from .correction_service import _actor_label

        updates: Dict[str, Any] = {
            "amendment_classification": classification,
            "effect": AMENDMENT_CLASSIFICATIONS[classification],
            "effect_set_by_person": True,
            "targets": cleaned,
            "base_clause_no": cleaned[0]["base_clause_no"] if cleaned else None,
            "further_effects": [
                {"base_clause_no": target["base_clause_no"], "effect": AMENDMENT_CLASSIFICATIONS[classification],
                 "effect_phrase": target["locator"]}
                for target in cleaned[1:]
            ],
            "express_basis": basis,
            "requires_contractual_review": needs_review,
            "verified": is_verified,
            "verified_by": actor_id if is_verified else None,
            "verified_at": now if is_verified else None,
            "verified_label": _actor_label(current_user) if is_verified else None,
            "verification_reason": reason,
            "classified_by": actor_id,
            "classified_at": now,
        }
        if basis:
            updates["effect_phrase"] = basis
        if disciplines is not None:
            updates["disciplines"] = [d for d in dict.fromkeys(str(x).strip().lower() for x in disciplines) if d]
        if effective_text is not None:
            wording = effective_text.strip()[:20000]
            updates["effective_text"] = wording or None
            updates["effective_text_recorded_by"] = actor_id if wording else None
            updates["effective_text_recorded_at"] = now if wording else None
        after = await self._write_item(item, action="classified", reason=reason, current_user=current_user,
                                       updates=updates, expected_revision=expected_revision, now=now)
        scope = {key: str(item.get(key) or "") for key in ("org_id", "project_id", "contract_id")}
        await self._audit("contract_structure.item_classified", current_user, scope,
                          "contract_clause_modification", modification_id, reason,
                          {key: after.get(key) for key in ("special_conditions_part", "item_no", "base_clause_no",
                                                            "amendment_classification", "targets", "verified",
                                                            "requires_contractual_review", "record_revision")})
        return self._public(after) or {}

    async def correct_item(self, current_user, *, modification_id: str, changes: Dict[str, Any], reason: str,
                           expected_revision: Optional[int] = None, selection: Any = None) -> Dict[str, Any]:
        """Correct the stored wording, heading, number or pages of one item.

        The correction withdraws the item's verification: what was verified
        was the earlier reading. What the reader extracted is kept.
        """
        reason = self._reason(reason)
        item = await self._held_item(current_user, modification_id, selection,
                                     [Permissions.CONTRACT_CLAUSE_CREATE, Permissions.CONTRACT_UPDATE])
        allowed = {"text", "title", "item_no", "page_start", "page_end", "source_note"}
        if set(changes) - allowed:
            raise ContractStructureError(f"cannot correct {sorted(set(changes) - allowed)}")
        updates: Dict[str, Any] = {}
        if "text" in changes:
            text = str(changes["text"] or "").replace("\r\n", "\n").strip()
            if not text:
                raise ContractStructureError("A provision cannot be left without wording")
            updates["text"] = text
        if "title" in changes:
            updates["title"] = str(changes["title"] or "").strip()[:300]
        if "item_no" in changes:
            number = str(changes["item_no"] or "").strip()
            if not number:
                raise ContractStructureError("An item needs its number")
            clash = await self.db[self.MODIFICATIONS].find_one({
                "document_id": item.get("document_id"),
                "special_conditions_part": item.get("special_conditions_part"),
                "item_no": number, "modification_id": {"$ne": modification_id},
            })
            if clash:
                raise ContractStructureError(f"This part already has an item {number}")
            updates["item_no"] = number
        if "page_start" in changes or "page_end" in changes:
            try:
                start = int(changes.get("page_start", item.get("page_start")) or 0)
                end = int(changes.get("page_end", item.get("page_end")) or start)
            except (TypeError, ValueError):
                raise ContractStructureError("Pages are whole numbers") from None
            if start < 1 or end < start:
                raise ContractStructureError(f"Pages {start}-{end} are not a page range")
            updates.update(page_start=start, page_end=end)
        if "source_note" in changes:
            # What the print itself says wrongly (a misprint) is kept as printed
            # and noted here; the note changes no wording.
            updates["source_note"] = str(changes["source_note"] or "").strip()[:1000] or None
        changed = {key for key, value in updates.items() if item.get(key) != value}
        if not changed:
            raise ContractStructureError("Nothing was changed")
        if changed - {"source_note"}:
            updates.update(verified=False, verified_by=None, verified_at=None, verified_label=None)
        now = datetime.utcnow()
        after = await self._write_item(item, action="corrected", reason=reason, current_user=current_user,
                                       updates=updates, expected_revision=expected_revision, now=now,
                                       correction=True)
        scope = {key: str(item.get(key) or "") for key in ("org_id", "project_id", "contract_id")}
        await self._audit("contract_structure.item_corrected", current_user, scope,
                          "contract_clause_modification", modification_id, reason,
                          {"item_no": after.get("item_no"), "special_conditions_part": after.get("special_conditions_part"),
                           "fields": sorted(key for key in updates if not key.startswith("verified")),
                           "record_revision": after.get("record_revision")})
        return self._public(after) or {}

    async def add_item(self, current_user, *, document_id: str, org_id: str, project_id: str, contract_id: str,
                       special_conditions_part: Optional[str], item_no: str, title: str, text: str,
                       page_start: int, page_end: Optional[int], reason: str) -> Dict[str, Any]:
        """Record a Special Conditions item the reader did not find, as printed."""
        reason = self._reason(reason)
        for permission in (Permissions.CONTRACT_CLAUSE_CREATE, Permissions.CONTRACT_UPDATE):
            await self._authorize(current_user, permission, org_id, project_id)
        structure = await self.db[self.STRUCTURES].find_one({"document_id": document_id})
        if not structure or structure.get("status") != "confirmed":
            raise ContractStructureError("Confirm the document's structure first")
        part = str(special_conditions_part or "").strip() or None
        number = str(item_no or "").strip()
        wording = str(text or "").replace("\r\n", "\n").strip()
        if not number or not wording:
            raise ContractStructureError("An item needs its number and its wording, as printed")
        section = next(
            (s for s in structure.get("sections") or []
             if s.get("kind") == SectionKind.SPECIAL_CONDITIONS.value and (s.get("part") or None) == part),
            None,
        )
        if section is None:
            raise ContractStructureError("The confirmed structure has no such part of the Special Conditions")
        start, end = int(page_start), int(page_end or page_start)
        if not (section["page_start"] <= start <= end <= section["page_end"]):
            raise ContractStructureError(
                f"Pages {start}-{end} are outside that part (pages {section['page_start']}-{section['page_end']})"
            )
        modification_id = f"{document_id}:scc:{part or 'none'}:{number}"
        if await self.db[self.MODIFICATIONS].find_one({"modification_id": modification_id}):
            raise ContractStructureError(f"This part already has an item {number}; correct that one")
        now = datetime.utcnow()
        from .correction_service import ClauseCorrectionService, _actor_label

        await ClauseCorrectionService(self.db).ensure_indexes()
        actor_id = getattr(current_user, "id", None)
        record = {
            "modification_id": modification_id, "document_id": document_id, "org_id": org_id,
            "project_id": project_id, "contract_id": contract_id, "special_conditions_part": part,
            "part_scope": section.get("part_scope"), "item_no": number, "base_clause_no": None,
            "title": str(title or "").strip()[:300], "effect": ModificationEffect.UNSTATED.value,
            "effect_phrase": "", "further_effects": [], "text": wording, "page_start": start, "page_end": end,
            "amendment_classification": None, "proposed_classification": None, "verified": False,
            "verified_by": None, "verified_at": None, "origin": "added_by_person", "corrected_by_person": True,
            "record_revision": 1, "created_by": actor_id, "created_at": now, "updated_at": now,
        }
        await self.db[self.MODIFICATIONS].insert_one(dict(record))
        await self.db[ITEM_REVISIONS].insert_one({
            "resource_type": "scc_item", "resource_id": modification_id, "revision": 1, "org_id": org_id,
            "project_id": project_id, "contract_id": contract_id, "document_id": document_id, "action": "added",
            "material": True, "reason": reason, "actor_id": actor_id, "actor_label": _actor_label(current_user),
            "at": now, "before": {},
            "after": {key: record[key] for key in ("item_no", "title", "text", "page_start", "page_end",
                                                    "special_conditions_part")},
        })
        await self._audit("contract_structure.item_added", current_user,
                          {"org_id": org_id, "project_id": project_id, "contract_id": contract_id},
                          "contract_clause_modification", modification_id, reason,
                          {"item_no": number, "special_conditions_part": part, "page_start": start, "page_end": end})
        return self._public(record) or {}

    async def split_item(self, current_user, *, modification_id: str, split_at: int, new_item_no: str,
                         new_title: str = "", new_page_start: Optional[int] = None, reason: str,
                         expected_revision: Optional[int] = None, selection: Any = None) -> Dict[str, Any]:
        """Divide one stored item that holds more than one provision.

        The wording from ``split_at`` onwards becomes a new item of the same
        part, to be classified on its own; the first item keeps what stands
        before it. No word is added or dropped. Both stand unverified.
        """
        reason = self._reason(reason)
        item = await self._held_item(current_user, modification_id, selection,
                                     [Permissions.CONTRACT_CLAUSE_CREATE, Permissions.CONTRACT_UPDATE])
        text = str(item.get("text") or "")
        first, second = text[: int(split_at)].rstrip(), text[int(split_at):].strip()
        if not first.strip() or not second:
            raise ContractStructureError("Split inside the wording: each provision needs wording of its own")
        number = str(new_item_no or "").strip()
        if not number:
            raise ContractStructureError("The second provision needs a number or label, for example 35(b)")
        document_id = str(item.get("document_id") or "")
        part = item.get("special_conditions_part") or None
        new_id = f"{document_id}:scc:{part or 'none'}:{number}"
        if number == str(item.get("item_no")) or await self.db[self.MODIFICATIONS].find_one({"modification_id": new_id}):
            raise ContractStructureError(f"This part already has an item {number}")
        start = int(item.get("page_start") or 0)
        end = int(item.get("page_end") or start)
        second_start = int(new_page_start or start)
        if not (start <= second_start <= end):
            raise ContractStructureError(f"The second provision starts on a page of this item ({start}-{end})")
        now = datetime.utcnow()
        after = await self._write_item(
            item, action="split", reason=reason, current_user=current_user,
            updates={"text": first, "page_end": second_start, "verified": False, "verified_by": None,
                     "verified_at": None, "verified_label": None},
            expected_revision=expected_revision, now=now, correction=True,
        )
        from .correction_service import _actor_label

        actor_id = getattr(current_user, "id", None)
        scope = {key: str(item.get(key) or "") for key in ("org_id", "project_id", "contract_id")}
        record: Dict[str, Any] = {
            "modification_id": new_id, "document_id": document_id, **scope, "special_conditions_part": part,
            "part_scope": item.get("part_scope"), "item_no": number, "base_clause_no": None,
            "title": str(new_title or "").strip()[:300], "effect": ModificationEffect.UNSTATED.value,
            "effect_phrase": "", "further_effects": [], "text": second, "page_start": second_start,
            "page_end": end, "amendment_classification": None, "proposed_classification": None,
            "verified": False, "verified_by": None, "verified_at": None, "origin": "added_by_person",
            "split_from": modification_id, "corrected_by_person": True, "record_revision": 1,
            "created_by": actor_id, "created_at": now, "updated_at": now,
        }
        await self.db[self.MODIFICATIONS].insert_one(dict(record))
        await self.db[ITEM_REVISIONS].insert_one({
            "resource_type": "scc_item", "resource_id": new_id, "revision": 1, **scope,
            "document_id": document_id, "action": "split_from", "material": True, "reason": reason,
            "actor_id": actor_id, "actor_label": _actor_label(current_user), "at": now,
            "before": {"split_from": modification_id},
            "after": {key: record[key] for key in ("item_no", "title", "text", "page_start", "page_end",
                                                    "special_conditions_part")},
        })
        await self._audit("contract_structure.item_split", current_user, scope,
                          "contract_clause_modification", modification_id, reason,
                          {"item_no": after.get("item_no"), "new_item_no": number, "special_conditions_part": part,
                           "record_revision": after.get("record_revision")})
        return {"first": self._public(after) or {}, "second": self._public(record) or {}}

    async def item_history(self, current_user, *, modification_id: str, selection: Any = None) -> List[Dict[str, Any]]:
        await self._held_item(current_user, modification_id, selection, [Permissions.CONTRACT_CLAUSE_READ])
        from .correction_service import public

        rows = [public(row) async for row in self.db[ITEM_REVISIONS].find(
            {"resource_type": "scc_item", "resource_id": modification_id})]
        rows.sort(key=lambda row: int((row or {}).get("revision") or 0), reverse=True)
        return [row for row in rows if row]

    # ------------------------------------------------------------------ #
    # Project configuration: order of priority and discipline rules
    # ------------------------------------------------------------------ #
    async def get_profile(self, current_user, *, org_id: str, project_id: str,
                          contract_id: str) -> Optional[Dict[str, Any]]:
        await self._authorize(current_user, Permissions.CONTRACT_CLAUSE_READ, org_id, project_id)
        return self._public(
            await self.db[self.PROFILES].find_one(
                {"org_id": org_id, "project_id": project_id, "contract_id": contract_id}
            )
        )

    async def put_profile(self, current_user, *, org_id: str, project_id: str, contract_id: str,
                          source_reference: str, entries: List[Dict[str, Any]],
                          discrepancy_rule: str = "", discipline_rules: Optional[List[Dict[str, Any]]] = None,
                          confirmed: bool = False, reason: str = "") -> Dict[str, Any]:
        """Record a project's order of priority exactly as its contract states it."""
        reason = self._reason(reason)
        await self._authorize(current_user, Permissions.CONTRACT_MASTER_MANAGE, org_id, project_id)
        self._require_superadmin(current_user, "set a project's order of priority")
        try:
            clean = clean_profile_fields(
                organization_id=org_id, project_id=project_id, contract_id=contract_id,
                source_reference=source_reference, entries=entries, discrepancy_rule=discrepancy_rule,
                discipline_rules=discipline_rules,
            )
        except PrecedenceError as exc:
            raise ContractStructureError(str(exc)) from None
        clean_entries: List[Dict[str, Any]] = clean["entries"]
        rules: List[Dict[str, Any]] = clean["discipline_rules"]
        now = datetime.utcnow()
        key = {"org_id": org_id, "project_id": project_id, "contract_id": contract_id}
        existing = await self.db[self.PROFILES].find_one(key)
        if existing and existing.get("confirmed"):
            # A confirmed order is in force for search and drafting. It is
            # changed only through a proposal that a reviewer approves.
            raise ContractStructureError(
                "This project's order of priority is confirmed and in force. "
                "Propose a change to it; the change takes effect when it is reviewed and approved."
            )
        record = {
            **key,
            "source_reference": source_reference.strip(),
            "entries": clean_entries,
            "discrepancy_rule": (discrepancy_rule or "").strip(),
            "discipline_rules": rules,
            "confirmed": bool(confirmed),
            "confirmed_by": getattr(current_user, "id", None) if confirmed else None,
            "confirmed_at": now if confirmed else None,
            "revision": int((existing or {}).get("revision") or 0) + 1,
            "updated_by": getattr(current_user, "id", None),
            "updated_at": now,
        }
        await self.db[self.PROFILES].update_one(key, {"$set": record}, upsert=True)
        from .precedence_governance import record_history

        await record_history(
            self.db, key, event="order_confirmed" if confirmed else "order_recorded", actor=current_user,
            reason=reason, profile=record,
        )
        await self._audit("contract_structure.precedence_profile_saved", current_user, key,
                          "contract_precedence_profile", f"{project_id}:{contract_id}", reason,
                          {"revision": record["revision"], "confirmed": record["confirmed"],
                           "entries": [e["label"] for e in clean_entries],
                           "discipline_rules": [f"{r['discipline']}={r['special_conditions_part']}" for r in rules]})
        return self._public(record) or {}


# ---------------------------------------------------------------------- #
# Read side for the clause check and drafting (no actor: callers hold the
# project scope already and pass the documents they may read).
# ---------------------------------------------------------------------- #
def profile_from_record(record: Dict[str, Any]) -> PrecedenceProfile:
    return PrecedenceProfile(
        organization_id=str(record.get("org_id") or ""),
        project_id=str(record.get("project_id") or ""),
        contract_id=str(record.get("contract_id") or ""),
        source_reference=str(record.get("source_reference") or ""),
        entries=tuple(
            PrecedenceEntry(str(e.get("label")), str(e.get("name")), tuple(e.get("document_classes") or ()))
            for e in record.get("entries") or []
        ),
        discrepancy_rule=str(record.get("discrepancy_rule") or ""),
        confirmed=bool(record.get("confirmed")),
    )


def discipline_rules_from_record(record: Dict[str, Any]) -> List[DisciplineRule]:
    return [
        DisciplineRule(str(r.get("discipline")), str(r.get("special_conditions_part")), str(r.get("description") or ""))
        for r in record.get("discipline_rules") or []
    ]


async def apply_sections_to_clauses(db: Any, document_id: str, sections: Sequence[Dict[str, Any]],
                                    now: Optional[datetime] = None) -> tuple:
    """Write each clause record's section from the page it starts on.

    Returns (records per section, authorisations withdrawn). A record on a
    cover or contents page is shut out of AI use and loses any authorisation.
    """
    now = now or datetime.utcnow()
    clauses = db[ContractStructureService.CLAUSES]
    counts: Dict[str, int] = {}
    withdrawn = 0
    projection = {"page_start": 1, "is_authorised_for_ai": 1, "classification_set_by_person": 1,
                  "contract_section": 1}
    async for row in clauses.find({"document_id": document_id}, projection):
        if row.get("classification_set_by_person"):
            # A person classified this record on the review screen: it stands.
            key = str(row.get("contract_section") or SectionKind.UNCLASSIFIED.value)
            counts[key] = counts.get(key, 0) + 1
            continue
        fields = clause_section_fields(section_for_page(sections, row.get("page_start")))
        update: Dict[str, Any] = {**fields, "updated_at": now}
        if fields["excluded_from_ai"] and row.get("is_authorised_for_ai"):
            update["is_authorised_for_ai"] = False
            withdrawn += 1
        await clauses.update_one({"_id": row["_id"]}, {"$set": update})
        counts[fields["contract_section"]] = counts.get(fields["contract_section"], 0) + 1
    return counts, withdrawn


async def confirmed_structure_for(db: Any, document_id: str) -> Optional[Dict[str, Any]]:
    """The confirmed structure record of a document, or None."""
    if db is None:
        return None
    return await db[ContractStructureService.STRUCTURES].find_one(
        {"document_id": str(document_id), "status": "confirmed"}
    )


async def reapply_confirmed_structure(db: Any, document_id: str) -> Optional[Dict[str, int]]:
    """After a re-index: put a confirmed structure's sections back on the records."""
    if db is None:
        return None
    structure = await db[ContractStructureService.STRUCTURES].find_one(
        {"document_id": str(document_id), "status": "confirmed"}
    )
    if not structure:
        return None
    counts, _ = await apply_sections_to_clauses(db, str(document_id), structure.get("sections") or [])
    return counts


async def _find_document(db: Any, document_id: str) -> Optional[Dict[str, Any]]:
    from bson import ObjectId

    keys: List[Any] = [document_id]
    try:
        keys.append(ObjectId(document_id))
    except Exception:
        pass
    for key in keys:
        document = await db.documents.find_one({"_id": key})
        if document:
            return document
    return None


async def rebuilt_general_conditions_ranges(db: Any, document_id: str) -> List[tuple]:
    """Page ranges whose clause records come from the page-layout rebuild."""
    if db is None:
        return []
    structure = await db[ContractStructureService.STRUCTURES].find_one(
        {"document_id": str(document_id), "status": "confirmed"}
    )
    if not structure or not structure.get("general_conditions_rebuild"):
        return []
    from .general_conditions_rebuild import general_conditions_ranges

    return general_conditions_ranges(list(structure.get("sections") or []))


async def rerun_general_conditions_rebuild(db: Any, agent: Any, document: Dict[str, Any],
                                           scope: Any) -> Optional[Dict[str, Any]]:
    """After a re-index: rebuild again where a person had asked for it."""
    if db is None:
        return None
    structure = await db[ContractStructureService.STRUCTURES].find_one(
        {"document_id": str(scope.document_id), "status": "confirmed"}
    )
    if not structure or not structure.get("general_conditions_rebuild"):
        return None
    from .general_conditions_rebuild import (
        apply_rebuild,
        general_conditions_ranges,
        plan_rebuild,
        stored_pdf_words,
    )

    sections = list(structure.get("sections") or [])
    page_words = await stored_pdf_words(document, general_conditions_ranges(sections))
    plan = plan_rebuild(sections, page_words)
    return await apply_rebuild(db, agent, scope, sections, plan)


async def load_project_profile(db: Any, org_id: str, project_id: str) -> tuple:
    """(profile record or None, problem or None). More than one is not chosen between."""
    records = [
        record
        async for record in db[ContractStructureService.PROFILES]
        .find({"org_id": org_id, "project_id": project_id})
        .limit(5)
    ]
    if not records:
        return None, "no order of priority is configured for this project"
    if len(records) > 1:
        return None, "more than one order of priority is configured for this project"
    if not records[0].get("confirmed"):
        return records[0], "the project's order of priority has not been confirmed"
    return records[0], None


async def load_modifications(db: Any, org_id: str, project_id: str, clause_numbers: Sequence[str],
                             document_ids: Optional[Sequence[str]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Special Conditions items touching the given clauses, from confirmed structures only.

    Keyed by the clause number asked for. An item is returned for the clause
    its heading names and for any clause its body names as modified.
    """
    numbers = [n for n in dict.fromkeys(clause_numbers) if n]
    if not numbers:
        return {}
    structure_query: Dict[str, Any] = {"org_id": org_id, "project_id": project_id, "status": "confirmed"}
    if document_ids is not None:
        structure_query["document_id"] = {"$in": list(document_ids)}
    confirmed_docs = [
        str(row["document_id"])
        async for row in db[ContractStructureService.STRUCTURES].find(structure_query)
    ]
    if not confirmed_docs:
        return {}
    cursor = db[ContractStructureService.MODIFICATIONS].find(
        {
            "org_id": org_id,
            "project_id": project_id,
            "document_id": {"$in": confirmed_docs},
            "$or": [
                {"base_clause_no": {"$in": numbers}},
                {"further_effects.base_clause_no": {"$in": numbers}},
            ],
        }
    ).limit(500)
    rows = [row async for row in cursor]
    found: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        row.pop("_id", None)
        if row.get("base_clause_no") in numbers:
            found.setdefault(row["base_clause_no"], []).append(row)
        for further in row.get("further_effects") or []:
            number = further.get("base_clause_no")
            if number in numbers and number != row.get("base_clause_no"):
                # The body names another clause: reported for that clause with
                # the effect read beside the reference, never as verified for it.
                stated = bool(row.get("targets"))
                found.setdefault(number, []).append(
                    {**row, "base_clause_no": number, "effect": further.get("effect"),
                     "effect_phrase": further.get("effect_phrase"), "named_in_body": not stated,
                     # A target a reviewer stated carries that review; one the
                     # reader met in the body is never verified for that clause.
                     "verified": bool(row.get("verified")) if stated else False}
                )
    return found


#: The effects that leave nothing of a clause, so nothing of its sub-clauses either.
_WHOLE_CLAUSE_EFFECTS = frozenset(
    effect.value
    for effect in (ModificationEffect.SUBSTITUTES, ModificationEffect.DELETES, ModificationEffect.DISAPPLIES)
)


def parent_clauses(number: str) -> List[str]:
    """The clauses a sub-clause stands in, nearest first: 11.3.1 gives 11.3 and 11."""
    steps = str(number or "").strip().split(".")
    return [".".join(steps[:end]) for end in range(len(steps) - 1, 0, -1) if all(steps[:end])]


async def load_standing_modifications(db: Any, org_id: str, project_id: str, clause_numbers: Sequence[str],
                                      document_ids: Optional[Sequence[str]] = None) -> Dict[str, List[Dict[str, Any]]]:
    """``load_modifications``, with the items that replace, delete or disapply a clause each number stands in.

    "Clause 11.3: not applicable" leaves nothing of 11.3.1. An item carried
    down names its own clause in ``stated_for_clause``. One that only adds to or
    changes part of the parent is not carried: which sub-clause it changes is a
    reading.
    """
    numbers = [n for n in dict.fromkeys(clause_numbers) if n]
    asked = list(dict.fromkeys([*numbers, *(parent for n in numbers for parent in parent_clauses(n))]))
    found = await load_modifications(db, org_id, project_id, asked, document_ids=document_ids)
    result: Dict[str, List[Dict[str, Any]]] = {}
    for number in numbers:
        items = list(found.get(number) or [])
        named = {item.get("modification_id") for item in items}
        for parent in parent_clauses(number):
            items.extend(
                {**item, "base_clause_no": number, "stated_for_clause": parent}
                for item in found.get(parent) or []
                if str(item.get("effect") or "") in _WHOLE_CLAUSE_EFFECTS and item.get("modification_id") not in named
            )
        if items:
            result[number] = items
    return result


__all__ = [
    "AMENDMENT_CLASSIFICATIONS",
    "PROPOSED_CLASSIFICATION",
    "TARGET_SCOPES",
    "clean_targets",
    "ContractStructureError",
    "ContractStructureNotFound",
    "ContractStructureService",
    "NON_PROVISION_SECTIONS",
    "apply_sections_to_clauses",
    "reapply_confirmed_structure",
    "clause_section_fields",
    "discipline_rules_from_record",
    "load_modifications",
    "load_project_profile",
    "load_standing_modifications",
    "modification_from_record",
    "normalise_sections",
    "parent_clauses",
    "profile_from_record",
    "section_for_page",
]
