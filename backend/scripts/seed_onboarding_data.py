"""Seed onboarding records so the Onboarding page has data to show.

Attaches onboarding to applications that are already approved -- the natural
next step for those candidates -- rather than inventing new people, so the
records line up with the rest of the pipeline.

Three candidates are staged at different points of the document workflow, so
the page exercises every state a recruiter actually sees: waiting on review,
a rejected document needing re-upload, and a fully verified joiner.

Idempotent: re-running updates the existing rows instead of duplicating them
(onboardings.application_id is unique).

    ./.venv/Scripts/python.exe -m backend.scripts.seed_onboarding_data
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from sqlalchemy import select

from backend.database.session import get_db_session
from backend.models.entities import (
    Application,
    ApplicationWorkflowStatus,
    Candidate,
    Job,
    Onboarding,
    OnboardingDocument,
    OnboardingDocumentRequirement,
    OnboardingDocumentStatus,
    OnboardingStatus,
)
from backend.scripts.services.onboarding_workflow_service import DEFAULT_DOCUMENT_TYPES

VERIFIER = "Priya Sharma"

# (application_id, onboarding status, joining offset in days, per-document plan)
#
# "plan" maps a document type to the state its upload should be left in. Types
# left out are simply not uploaded yet, which is what an incomplete pack looks
# like in the UI.
SEED_PLAN = [
    {
        "application_id": 29,
        "status": OnboardingStatus.documents_uploaded.value,
        "joining_in_days": 21,
        "ready": False,
        "documents": {
            "Government ID": OnboardingDocumentStatus.uploaded.value,
            "Address Proof": OnboardingDocumentStatus.uploaded.value,
            "Educational Certificates": OnboardingDocumentStatus.uploaded.value,
            "Offer Acceptance": OnboardingDocumentStatus.uploaded.value,
            "Passport Photograph": OnboardingDocumentStatus.uploaded.value,
        },
    },
    {
        "application_id": 41,
        "status": OnboardingStatus.under_review.value,
        "joining_in_days": 30,
        "ready": False,
        "documents": {
            "Government ID": OnboardingDocumentStatus.verified.value,
            "Address Proof": OnboardingDocumentStatus.rejected.value,
            "Educational Certificates": OnboardingDocumentStatus.verified.value,
            "Offer Acceptance": OnboardingDocumentStatus.under_review.value,
            # Passport photo deliberately absent -- an incomplete pack.
        },
    },
    {
        "application_id": 44,
        "status": OnboardingStatus.ready_for_onboarding.value,
        "joining_in_days": 10,
        "ready": True,
        "documents": {
            "Government ID": OnboardingDocumentStatus.verified.value,
            "Address Proof": OnboardingDocumentStatus.verified.value,
            "Educational Certificates": OnboardingDocumentStatus.verified.value,
            "Previous Employment Documents": OnboardingDocumentStatus.verified.value,
            "Offer Acceptance": OnboardingDocumentStatus.verified.value,
            "Tax or Payroll Documents": OnboardingDocumentStatus.verified.value,
            "Passport Photograph": OnboardingDocumentStatus.verified.value,
        },
    },
]

REJECTION_REASON = "The uploaded address proof is more than three months old. Please upload a recent copy."


async def _requirements_for(session, onboarding: Onboarding) -> dict[str, OnboardingDocumentRequirement]:
    """The document checklist for this onboarding, created on first run."""
    existing = (await session.execute(
        select(OnboardingDocumentRequirement).where(
            OnboardingDocumentRequirement.onboarding_id == onboarding.id
        )
    )).scalars().all()
    by_type = {req.document_type: req for req in existing}

    for doc_type, doc_name, required, order in DEFAULT_DOCUMENT_TYPES:
        if doc_type in by_type:
            continue
        req = OnboardingDocumentRequirement(
            onboarding_id=onboarding.id,
            document_type=doc_type,
            document_name=doc_name,
            required=required,
            display_order=order,
            is_custom=False,
        )
        session.add(req)
        await session.flush()
        by_type[doc_type] = req
    return by_type


async def seed() -> None:
    now = datetime.utcnow()

    async with get_db_session() as session:
        for entry in SEED_PLAN:
            application = (await session.execute(
                select(Application).where(Application.id == entry["application_id"])
            )).scalar_one_or_none()
            if not application:
                print(f"SKIP application {entry['application_id']}: not found")
                continue

            candidate = (await session.execute(
                select(Candidate).where(Candidate.id == application.candidate_id)
            )).scalar_one_or_none()
            job = (await session.execute(
                select(Job).where(Job.id == application.job_id)
            )).scalar_one_or_none()

            # An onboarding only exists for someone who was actually selected,
            # so move the application and candidate forward with it.
            application.status = ApplicationWorkflowStatus.hired.value
            application.final_decision = "Selected"
            application.final_decision_at = application.final_decision_at or now
            application.final_selected_by = application.final_selected_by or VERIFIER
            application.current_stage = "Document Verification"
            if candidate:
                candidate.status = "Hired"

            onboarding = (await session.execute(
                select(Onboarding).where(Onboarding.application_id == application.id)
            )).scalar_one_or_none()
            if not onboarding:
                onboarding = Onboarding(
                    candidate_id=application.candidate_id,
                    application_id=application.id,
                    job_id=application.job_id,
                )
                session.add(onboarding)
                await session.flush()

            onboarding.department = (job.department if job else "") or "Engineering"
            onboarding.designation = job.title if job else "New Hire"
            onboarding.joining_date = (now + timedelta(days=entry["joining_in_days"])).date().isoformat()
            onboarding.selected_at = onboarding.selected_at or now
            onboarding.status = entry["status"]
            onboarding.ready_for_onboarding = entry["ready"]
            onboarding.completed_at = None

            requirements = await _requirements_for(session, onboarding)

            for doc_type, doc_status in entry["documents"].items():
                requirement = requirements.get(doc_type)
                if requirement is None:
                    continue

                document = (await session.execute(
                    select(OnboardingDocument).where(
                        OnboardingDocument.requirement_id == requirement.id,
                        OnboardingDocument.is_current.is_(True),
                    )
                )).scalars().first()
                if document is None:
                    document = OnboardingDocument(
                        onboarding_id=onboarding.id,
                        requirement_id=requirement.id,
                        original_filename=f"{doc_type.lower().replace(' ', '_')}.pdf",
                        # Unique column -- key it by requirement so a re-run
                        # cannot collide with the row it already created.
                        stored_filename=f"seed_{requirement.id}_{doc_type.lower().replace(' ', '_')}.pdf",
                        storage_path=f"uploads/onboarding/seed_{requirement.id}.pdf",
                        mime_type="application/pdf",
                        file_size=248_000,
                        is_current=True,
                    )
                    session.add(document)

                document.status = doc_status
                document.uploaded_at = document.uploaded_at or now
                document.rejection_reason = ""
                document.verified_at = None
                document.verified_by = ""
                document.rejected_at = None
                document.rejected_by = ""

                if doc_status == OnboardingDocumentStatus.verified.value:
                    document.verified_at = now
                    document.verified_by = VERIFIER
                elif doc_status == OnboardingDocumentStatus.rejected.value:
                    document.rejected_at = now
                    document.rejected_by = VERIFIER
                    document.rejection_reason = REJECTION_REASON

            print(
                f"onboarding for application {application.id}: "
                f"{candidate.name if candidate else '?'} - {onboarding.designation} "
                f"[{onboarding.status}], joining {onboarding.joining_date}, "
                f"{len(entry['documents'])} documents"
            )

        await session.commit()


if __name__ == "__main__":
    asyncio.run(seed())
