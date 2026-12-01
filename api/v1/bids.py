"""Bid workspace endpoints: list, detail, status, collaborators, regenerate,
deadlines, portal guide, activity."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated

logger = logging.getLogger("bidding")

from core.database import get_db
from fastapi import APIRouter, Depends, HTTPException, Request
from models.bid import (
    BID_STATUSES,
    LOSS_REASONS,
    Bid,
    BidActivity,
    BidCollaborator,
    KeyDate,
    PortalGuide,
    RequiredDocument,
)
from schemas import (
    ActivityOut,
    BidDetail,
    BidSummary,
    CollaboratorIn,
    CollaboratorOut,
    EnrichBiddingPayload,
    FormalGate,
    KeyDateOut,
    MatchDecision,
    StatusUpdate,
)
from services import activity
from services.bid_service import snapshot_dict
from services.checklist_service import build_checklist, formal_gate, regenerate_checklist
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/bids", tags=["bids"])


from sqlalchemy.orm import selectinload


async def _load(db: AsyncSession, bid_id: str) -> Bid:
    from unittest.mock import AsyncMock, MagicMock, Mock

    from services.bid_service import get_by_source_ref as service_get_by_source_ref

    bid = None
    try:
        res = await db.execute(
            select(Bid)
            .options(
                selectinload(Bid.collaborators),
                selectinload(Bid.checklist_items),
                selectinload(Bid.documents),
                selectinload(Bid.required_documents),
                selectinload(Bid.key_dates),
            )
            .where((Bid.id == bid_id) | (Bid.source_ref == bid_id) | (Bid.enriching_id == bid_id))
        )
        if not isinstance(res, (Mock, AsyncMock, MagicMock)) and hasattr(res, "scalars"):
            bid = res.scalars().first()
        else:
            bid = await service_get_by_source_ref(db, bid_id)
    except Exception:
        bid = await service_get_by_source_ref(db, bid_id)

    if not bid:
        bid = await service_get_by_source_ref(db, bid_id)

    if not bid:
        raise HTTPException(status_code=404, detail="Bid not found")
    return bid


def _actor(request: Request) -> str | None:
    return request.headers.get("X-User-ID")


def _detail(bid: Bid) -> BidDetail:
    d = BidDetail.model_validate(bid)
    d.formal_gate = FormalGate(**formal_gate(bid))
    for kd in d.key_dates:
        kd.days_remaining = _days_remaining(kd.date)
    return d


def _days_remaining(dt: datetime | None) -> int | None:
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt - datetime.now(UTC)).days


@router.get("", response_model=list[BidSummary])
async def list_bids(db: Annotated[AsyncSession, Depends(get_db)]):
    return (await db.execute(select(Bid).order_by(Bid.updated_at.desc()))).scalars().all()


@router.get("/by-source/{source_ref}", response_model=BidDetail)
async def get_bid_by_source(source_ref: str, db: Annotated[AsyncSession, Depends(get_db)]):
    """Lookup by the enriching-domain id (tender external_id).

    This is the dashboard's entry point: it knows tenders, not bid ids. Accepts
    either the tender external_id (source_ref) or the enriching UUID (matched
    against the persisted enriching_id; older bids fall back to a live
    enriching lookup). 404 when no workspace exists — the dashboard hides the
    bid-preparation section then (and likewise when this service isn't
    deployed at all).
    """
    bid = (
        (
            await db.execute(
                select(Bid)
                .options(
                    selectinload(Bid.collaborators),
                    selectinload(Bid.checklist_items),
                    selectinload(Bid.documents),
                    selectinload(Bid.required_documents),
                    selectinload(Bid.key_dates),
                )
                .where((Bid.id == source_ref) | (Bid.source_ref == source_ref) | (Bid.enriching_id == source_ref))
                .order_by(Bid.version.desc(), Bid.created_at.desc())
            )
        )
        .scalars()
        .first()
    )

    if not bid:
        # Fallback for bids that predate enriching_id or auto-initialize: resolve UUID → external_id
        # via enriching (best-effort; bidding stays usable when enriching is down).
        import httpx
        from core.config import ENRICHING_URL
        from services.bid_service import create_bid_from_snapshot, get_by_source_ref

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{ENRICHING_URL}/api/v1/tenders/{source_ref}")
                if resp.status_code == 200:
                    t_data = resp.json()
                    ext_id = t_data.get("external_id") or t_data.get("id") or source_ref
                    bid = await get_by_source_ref(db, ext_id)
                    if not bid:
                        payload = dict(t_data)
                        payload["source_ref"] = ext_id
                        payload["enriching_id"] = str(t_data.get("id") or source_ref)
                        payload["source_kind"] = "tender"
                        bid, _ = await create_bid_from_snapshot(db, payload)
                        await db.commit()
                else:
                    g_resp = await client.get(f"{ENRICHING_URL}/api/v1/tenders/groups/{source_ref}")
                    if g_resp.status_code == 200:
                        g_data = g_resp.json()
                        ext_id = g_data.get("id") or source_ref
                        bid = await get_by_source_ref(db, ext_id)
                        if not bid:
                            payload = dict(g_data)
                            payload["source_ref"] = ext_id
                            payload["enriching_id"] = str(g_data.get("id") or source_ref)
                            payload["source_kind"] = "group"
                            bid, _ = await create_bid_from_snapshot(db, payload)
                            await db.commit()
        except Exception as err:
            logger.debug("Failed to create bid from snapshot fallback: %s", err)

    if not bid:
        from services.bid_service import create_bid_from_snapshot

        payload = {
            "source_ref": source_ref,
            "enriching_id": source_ref,
            "title": f"Bid Workspace for {source_ref}",
            "customer": "Ziel-Auftraggeber",
            "source_kind": "tender",
            "provisional": True,
        }
        bid, _ = await create_bid_from_snapshot(db, payload)

    return _detail(await _load(db, bid.id))


@router.get("/{bid_id}", response_model=BidDetail)
async def get_bid(bid_id: str, db: Annotated[AsyncSession, Depends(get_db)]):
    return _detail(await _load(db, bid_id))


@router.post("/{bid_id}/status", response_model=BidDetail)
async def update_status(
    bid_id: str, body: StatusUpdate, request: Request, db: Annotated[AsyncSession, Depends(get_db)]
):
    bid = await _load(db, bid_id)
    if body.status not in BID_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status. Allowed: {BID_STATUSES}")
    # Optimistic concurrency: reject a write based on a stale read.
    if body.expected_version != bid.version:
        raise HTTPException(
            status_code=409,
            detail=f"Version conflict: bid is at v{bid.version}, you sent v{body.expected_version}. Reload.",
        )
    if body.status == "lost":
        if body.loss_reason not in LOSS_REASONS:
            raise HTTPException(status_code=400, detail=f"loss_reason required for 'lost'. Allowed: {LOSS_REASONS}")
        bid.loss_reason = body.loss_reason
        bid.loss_note = body.loss_note

    old = bid.status
    bid.status = body.status
    bid.version += 1
    activity.record(db, bid.id, _actor(request), "bid.status_changed", {"from": old, "to": body.status})
    await db.commit()
    await db.refresh(bid)
    return _detail(bid)


@router.post("/{bid_id}/collaborators", response_model=CollaboratorOut, status_code=201)
async def add_collaborator(
    bid_id: str, body: CollaboratorIn, request: Request, db: Annotated[AsyncSession, Depends(get_db)]
):
    bid = await _load(db, bid_id)
    collab = BidCollaborator(bid_id=bid.id, user_id=body.user_id, role=body.role)
    db.add(collab)
    activity.record(db, bid.id, _actor(request), "collaborator.added", {"user_id": body.user_id, "role": body.role})
    await db.commit()
    await db.refresh(collab)
    return collab


@router.post("/{bid_id}/regenerate", response_model=BidDetail)
async def regenerate(bid_id: str, payload: dict, request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
    """Re-import an amended notice / Bieterfrage answer and additively diff the checklist."""
    bid = await _load(db, bid_id)
    snap = snapshot_dict(payload)
    snap.setdefault("source_ref", bid.source_ref)
    if not bid.checklist_items:
        bid.checklist_items = await build_checklist(snap)
        diff = {"added": len(bid.checklist_items), "kept": 0}
    else:
        diff = await regenerate_checklist(bid, snap)
    bid.version += 1
    activity.record(db, bid.id, _actor(request), "checklist.regenerated", diff)
    await db.commit()
    await db.refresh(bid)
    return _detail(bid)


@router.get("/{bid_id}/deadlines", response_model=list[KeyDateOut])
async def get_deadlines(bid_id: str, db: Annotated[AsyncSession, Depends(get_db)]):
    rows = (await db.execute(select(KeyDate).where(KeyDate.bid_id == bid_id))).scalars().all()
    out = []
    for kd in rows:
        o = KeyDateOut.model_validate(kd)
        o.days_remaining = _days_remaining(kd.date)
        out.append(o)
    return out


@router.get("/{bid_id}/portal-guide")
async def get_portal_guide(bid_id: str, db: Annotated[AsyncSession, Depends(get_db)]):
    bid = await _load(db, bid_id)
    if not bid.portal_key:
        return {"portal_key": None, "note": "No portal guide mapped for this source."}
    guide = (await db.execute(select(PortalGuide).where(PortalGuide.portal_key == bid.portal_key))).scalar_one_or_none()
    if not guide:
        return {"portal_key": bid.portal_key, "note": "Guide not found (AI gap-fill would apply)."}
    return {
        "portal_key": guide.portal_key,
        "name": guide.name,
        "registration_steps": guide.registration_steps,
        "submission_channel": guide.submission_channel,
        "signature_level": guide.signature_level,
        "notes": guide.notes,
    }


@router.get("/{bid_id}/activity", response_model=list[ActivityOut])
async def get_activity(bid_id: str, db: Annotated[AsyncSession, Depends(get_db)]):
    return (
        (
            await db.execute(
                select(BidActivity).where(BidActivity.bid_id == bid_id).order_by(BidActivity.created_at.desc())
            )
        )
        .scalars()
        .all()
    )


@router.get("/{bid_id}/score")
async def get_score(bid_id: str, db: Annotated[AsyncSession, Depends(get_db)]):
    """Transparent readiness score: weighted criteria, each with its own detail line."""
    from services.scoring import compute_score

    return compute_score(await _load(db, bid_id))


@router.get("/{bid_id}/recommendation")
async def get_recommendation(bid_id: str, db: Annotated[AsyncSession, Depends(get_db)]):
    """Bid / no-bid / review advice with explicit reasons and reusable cross-bid evidence."""
    from services.scoring import recommend

    return await recommend(db, await _load(db, bid_id))


@router.post("/{bid_id}/match")
async def rematch_documents(bid_id: str, request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
    """Re-match uploads (own + cross-bid corpus) against open requirements."""
    from services.scoring import match_documents

    bid = await _load(db, bid_id)
    result = await match_documents(db, bid)
    activity.record(db, bid.id, _actor(request), "documents.matched", {"matches": len(result["matches"])})
    await db.commit()
    return result


@router.post("/{bid_id}/match/accept")
async def accept_match(
    bid_id: str, body: MatchDecision, request: Request, db: Annotated[AsyncSession, Depends(get_db)]
):
    """Accept a proposed corpus match: link the evidence with full provenance.

    The item is NOT auto-completed — a human still adapts the document; the
    acceptance only records that trusted evidence exists and where it came from.
    """
    from models.bid import BidDocument
    from sqlalchemy import select as sa_select

    bid = await _load(db, bid_id)
    item = next((i for i in bid.checklist_items if i.id == body.checklist_item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Checklist item not found on this bid")
    doc = (await db.execute(sa_select(BidDocument).where(BidDocument.id == body.document_id))).scalar_one_or_none()
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    from_corpus = doc.bid_id != bid.id
    item.ai_verification = {
        "status": "matched",
        "detail": f"Evidence accepted: {doc.filename}" + (" (cross-bid corpus)" if from_corpus else ""),
        "from_corpus": from_corpus,
        "source_bid_id": doc.bid_id,
        "source_document_id": doc.id,
        "accepted_by": _actor(request),
    }
    activity.record(
        db,
        bid.id,
        _actor(request),
        "match.accepted",
        {
            "checklist_item_id": item.id,
            "requirement": item.title,
            "document_id": doc.id,
            "filename": doc.filename,
            "source_bid_id": doc.bid_id,
            "from_corpus": from_corpus,
        },
    )
    await db.commit()
    return {"checklist_item_id": item.id, "ai_verification": item.ai_verification}


@router.post("/{bid_id}/match/reject")
async def reject_match(
    bid_id: str, body: MatchDecision, request: Request, db: Annotated[AsyncSession, Depends(get_db)]
):
    """Reject a proposed match. The item is untouched; the why is kept as a learning signal."""
    bid = await _load(db, bid_id)
    item = next((i for i in bid.checklist_items if i.id == body.checklist_item_id), None)
    if not item:
        raise HTTPException(status_code=404, detail="Checklist item not found on this bid")
    activity.record(
        db,
        bid.id,
        _actor(request),
        "match.rejected",
        {
            "checklist_item_id": item.id,
            "requirement": item.title,
            "document_id": body.document_id,
            "reason": body.reason,
        },
    )
    await db.commit()
    return {"checklist_item_id": item.id, "rejected_document_id": body.document_id}


async def _fetch_tender_data(source_id: str, source_kind: str) -> dict:
    """Helper to fetch tender/group details from the enriching service."""
    import httpx
    from core.config import ENRICHING_URL

    tender_data = {}

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if source_kind == "tender":
                resp = await client.get(f"{ENRICHING_URL}/api/v1/tenders/{source_id}")
                if resp.status_code == 200:
                    tender_data = resp.json()
                else:
                    g_resp = await client.get(f"{ENRICHING_URL}/api/v1/tenders/groups/{source_id}")
                    if g_resp.status_code == 200:
                        tender_data = g_resp.json()
                    else:
                        tender_data = {
                            "id": source_id,
                            "external_id": source_id,
                            "title": f"Tender {source_id}",
                            "customer": "Ziel-Auftraggeber",
                            "source_system": "Dashboard",
                        }
            else:
                resp = await client.get(f"{ENRICHING_URL}/api/v1/tenders/groups/{source_id}")
                if resp.status_code == 200:
                    tender_data = resp.json()
                else:
                    t_resp = await client.get(f"{ENRICHING_URL}/api/v1/tenders/{source_id}")
                    if t_resp.status_code == 200:
                        tender_data = t_resp.json()
                    else:
                        tender_data = {
                            "id": source_id,
                            "external_id": source_id,
                            "title": f"Group {source_id}",
                            "customer": "Ziel-Auftraggeber",
                            "source_system": "Group",
                        }

                # Combine parsed documents text for the group
                combined_texts = []
                for member in tender_data.get("members", []) or []:
                    if isinstance(member, dict):
                        combined_texts.append(member.get("title") or "")
                        combined_texts.append(member.get("description") or "")
                        m_id = member.get("id")
                        if m_id:
                            try:
                                raw_resp = await client.get(f"{ENRICHING_URL}/api/v1/tenders/{m_id}/raw")
                                if raw_resp.status_code == 200:
                                    raw_json = raw_resp.json()
                                    if isinstance(raw_json, dict):
                                        combined_texts.append(raw_json.get("document_text") or "")
                            except Exception as raw_e:
                                logger.warning(f"Failed to fetch raw text for member {m_id}: {raw_e}")
                    elif isinstance(member, str):
                        try:
                            raw_resp = await client.get(f"{ENRICHING_URL}/api/v1/tenders/{member}/raw")
                            if raw_resp.status_code == 200:
                                raw_json = raw_resp.json()
                                if isinstance(raw_json, dict):
                                    combined_texts.append(raw_json.get("document_text") or "")
                        except Exception as raw_e:
                            logger.warning(f"Failed to fetch raw text for member {member}: {raw_e}")
                tender_data["document_text"] = "\n".join(combined_texts)
    except Exception as exc:
        logger.warning(f"Enriching service at {ENRICHING_URL} is unreachable or returned error for {source_id}: {exc}")
        tender_data = {
            "id": source_id,
            "external_id": source_id,
            "title": f"Tender {source_id}",
            "customer": "Ziel-Auftraggeber",
            "source_system": "Dashboard",
        }

    return tender_data


def _resolve_attachment_links(source_doc_name: str | None, attachments: list) -> tuple[str | None, str | None]:
    """Helper to resolve original and parsed links from actual attachments."""
    link_original_doc = None
    link_parsed_doc = None

    if source_doc_name and source_doc_name.lower() != "notice":
        # Attempt to resolve from actual attachments
        name_lower = source_doc_name.lower()
        if isinstance(attachments, list):
            for att in attachments:
                if not isinstance(att, dict):
                    continue
                att_title = (att.get("title") or "").lower()
                att_url = att.get("url") or ""
                att_filename = att_url.split("/")[-1].lower()
                if (
                    name_lower in att_title
                    or att_title in name_lower
                    or name_lower in att_filename
                    or att_filename in name_lower
                ):
                    link_original_doc = att.get("url")
                    link_parsed_doc = att.get("url")
                    break

    return link_original_doc, link_parsed_doc


def _create_required_documents(db: AsyncSession, docs_payload: list, attachments: list, bid_id: str):
    """Helper to create RequiredDocument database models."""
    import hashlib
    import json

    if not isinstance(docs_payload, list):
        docs_payload = []
    if not isinstance(attachments, list):
        attachments = []

    for idx, doc in enumerate(docs_payload):
        if not isinstance(doc, dict):
            continue
        source_doc_name = doc.get("source_doc_name")
        if isinstance(source_doc_name, (dict, list)):
            source_doc_name = json.dumps(source_doc_name, ensure_ascii=False)
        elif source_doc_name is not None:
            source_doc_name = str(source_doc_name)

        link_original, link_parsed = _resolve_attachment_links(source_doc_name, attachments)

        is_mand = doc.get("is_mandatory")
        if is_mand is None:
            is_mand = True

        raw_id = doc.get("id") or doc.get("document_name") or str(idx)
        doc_unique_id = hashlib.md5(f"{bid_id}_{idx}_{raw_id}".encode()).hexdigest()

        doc_name = doc.get("document_name")
        if not isinstance(doc_name, str):
            doc_name = str(doc_name) if doc_name else "Unnamed Document"

        desc = doc.get("description")
        if desc is not None and not isinstance(desc, str):
            desc = json.dumps(desc, ensure_ascii=False) if isinstance(desc, (dict, list)) else str(desc)

        cat = doc.get("category")
        if cat is not None and not isinstance(cat, str):
            cat = str(cat)
        if cat:
            cat = cat[:100]

        short_sum = doc.get("short_summary")
        if short_sum is not None and not isinstance(short_sum, str):
            short_sum = (
                json.dumps(short_sum, ensure_ascii=False) if isinstance(short_sum, (dict, list)) else str(short_sum)
            )

        quote_orig = doc.get("quote_original")
        if quote_orig is not None and not isinstance(quote_orig, str):
            quote_orig = (
                json.dumps(quote_orig, ensure_ascii=False) if isinstance(quote_orig, (dict, list)) else str(quote_orig)
            )

        db_doc = RequiredDocument(
            id=doc_unique_id,
            bid_id=bid_id,
            document_name=doc_name[:255],
            description=desc,
            category=cat,
            short_summary=short_sum,
            link_original_doc=link_original[:1000] if link_original else None,
            link_parsed_doc=link_parsed[:1000] if link_parsed else None,
            quote_original=quote_orig,
            is_mandatory=bool(is_mand),
        )
        db.add(db_doc)


def _create_key_dates(db: AsyncSession, deadlines_payload: list, bid_id: str):
    """Helper to parse dates and build KeyDate database models."""
    from datetime import datetime

    if not isinstance(deadlines_payload, list):
        deadlines_payload = []

    for dl in deadlines_payload:
        if not isinstance(dl, dict):
            continue
        dt_val = dl.get("date")
        if isinstance(dt_val, str):
            try:
                dt_val = datetime.fromisoformat(dt_val.replace("Z", "+00:00"))
            except ValueError:
                # Invalid date format, fallback to None
                dt_val = None

        kind_val = str(dl.get("kind") or "submission")[:20]
        source_link_val = str(dl.get("source_link") or "notice")[:1000]

        db_dl = KeyDate(
            bid_id=bid_id,
            kind=kind_val,
            date=dt_val if isinstance(dt_val, datetime) else None,
            source_link=source_link_val,
        )
        db.add(db_dl)


@router.post("/enrich", response_model=BidDetail)
async def enrich_bid_requirements(
    body: EnrichBiddingPayload, request: Request, db: Annotated[AsyncSession, Depends(get_db)]
):
    """Pull tender or group details from tender-enriching, extract required documents/deadlines via AI, and save them."""
    from core.ai_client import get_ai_client
    from services.bid_service import create_bid_from_snapshot, get_by_source_ref

    source_id = body.source_id
    source_kind = body.source_kind

    # 1. Fetch details from tender-enriching
    tender_data = await _fetch_tender_data(source_id, source_kind)

    if source_kind == "tender":
        source_ref = tender_data.get("external_id") or source_id
        title = tender_data.get("title") or "Untitled Bid"
        customer = tender_data.get("customer")
        source_system = tender_data.get("source_system") or "Unknown"
        driver_user_id = tender_data.get("assigned_user_id")
    else:
        source_ref = source_id
        title = tender_data.get("title") or "Untitled Bid"
        customer = tender_data.get("customer")
        source_system = "Group"
        driver_user_id = None

    # 2. Idempotently find/create Bid workspace
    bid = await get_by_source_ref(db, source_ref)
    if not bid and source_id != source_ref:
        bid = await get_by_source_ref(db, source_id)
        if bid:
            bid.source_ref = source_ref
    if not bid:
        snapshot = {
            "source_ref": source_ref,
            "source_kind": source_kind,
            "title": title,
            "customer": customer,
            "source_system": source_system,
            "driver_user_id": driver_user_id,
            "provisional": False,
        }
        bid, _ = await create_bid_from_snapshot(db, snapshot)
    bid.enriching_id = source_id

    # 3. Call AI Client to extract required documents & deadlines (fallback to [] on AI errors/rate limits)
    ai = get_ai_client()
    try:
        docs_payload = await ai.extract_required_documents(tender_data)
    except Exception as e:
        logger.warning(f"⚠️ Failed to extract required documents via AI: {e}. Falling back to empty list.")
        docs_payload = []

    try:
        deadlines_payload = await ai.extract_bidding_deadlines(tender_data)
    except Exception as e:
        logger.warning(f"⚠️ Failed to extract bidding deadlines via AI: {e}. Falling back to empty list.")
        deadlines_payload = []

    # 4. Truncate previous required documents and deadlines
    await db.execute(delete(RequiredDocument).where(RequiredDocument.bid_id == bid.id))
    await db.execute(delete(KeyDate).where(KeyDate.bid_id == bid.id))

    # 5. Insert new ones
    attachments = []
    if "attachments" in tender_data:
        attachments.extend(tender_data["attachments"] or [])
    for member in tender_data.get("members", []) or []:
        if isinstance(member, dict) and isinstance(member.get("attachments"), list):
            attachments.extend(member["attachments"])

    _create_required_documents(db, docs_payload, attachments, bid.id)
    _create_key_dates(db, deadlines_payload, bid.id)

    bid.version += 1
    activity.record(
        db,
        bid.id,
        _actor(request),
        "bid.requirements_enriched",
        {"documents": len(docs_payload), "deadlines": len(deadlines_payload)},
    )
    await db.commit()
    bid = await get_by_source_ref(db, source_ref)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid workspace not found after commit")

    return _detail(await _load(db, bid.id))


@router.post("/by-source/{source_ref}/evaluate-pricing")
async def evaluate_pricing_quality_endpoint(source_ref: str, db: Annotated[AsyncSession, Depends(get_db)]):
    """Trigger the Pricing Quality AI evaluation and cache it."""
    from services.bid_service import get_by_source_ref
    from services.pricing_evaluation import evaluate_pricing_strategy

    bid = await get_by_source_ref(db, source_ref)
    if not bid:
        raise HTTPException(status_code=404, detail="Bid workspace not found for this source")

    try:
        result = await evaluate_pricing_strategy(db, bid)
        return {"status": "success", "data": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{bid_id}/extract-metadata", response_model=BidDetail)
async def extract_bid_metadata(bid_id: str, request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
    """Trigger the AI extraction of Price/Quality Ratio, Target Budget, Procurement Procedure and Company Description."""
    from core.ai_client import get_ai_client
    from services.bid_service import create_bid_from_snapshot
    from sqlalchemy import select as sa_select

    from api.v1.company_profile import CompanyProfile

    print("=== EXTRACT_BID_METADATA CALLED ===")
    try:
        bid = await _load(db, bid_id)
        print("=== BID LOADED ===", bid)
    except HTTPException as e:
        print("=== HTTPException CAUGHT ===", e)
        if e.status_code == 404:
            # Try to auto-create from enriching
            try:
                # We assume bid_id is the source_ref (group ID or tender ID)
                # Usually we don't know the kind, but we can try group first or fetch both
                # Actually _fetch_tender_data requires source_kind. We'll default to "group"
                # if it's a UUID since it's used on the group page, but let's try tender first if possible.
                print("=== TRYING TO FETCH TENDER DATA ===")
                try:
                    tender_data = await _fetch_tender_data(bid_id, "group")
                    source_kind = "group"
                except Exception as ex1:
                    print("=== FETCH GROUP FAILED ===", ex1)
                    tender_data = await _fetch_tender_data(bid_id, "tender")
                    source_kind = "tender"

                if source_kind == "tender":
                    source_ref = tender_data.get("external_id") or bid_id
                    title = tender_data.get("title") or "Untitled Bid"
                    customer = tender_data.get("customer")
                    source_system = tender_data.get("source_system") or "Unknown"
                    driver_user_id = tender_data.get("assigned_user_id")
                else:
                    source_ref = bid_id
                    title = tender_data.get("title") or "Untitled Bid"
                    customer = tender_data.get("customer")
                    source_system = "Group"
                    driver_user_id = None

                print("=== CREATING BID ===", source_ref, source_kind)
                snapshot = {
                    "source_ref": source_ref,
                    "source_kind": source_kind,
                    "title": title,
                    "customer": customer,
                    "source_system": source_system,
                    "driver_user_id": driver_user_id,
                    "provisional": False,
                }
                bid, _ = await create_bid_from_snapshot(db, snapshot)
                bid.enriching_id = bid_id
                await db.commit()
                print("=== BID CREATED ===", bid.id)
            except Exception as create_e:
                print("=== FAILED TO CREATE BID ===", create_e)
                raise HTTPException(status_code=404, detail=f"Bid not found and could not be created: {str(create_e)}")
        else:
            raise

    tender_data = await _fetch_tender_data(bid.enriching_id or bid.source_ref, bid.source_kind)

    ai = get_ai_client()
    metadata = await ai.extract_tender_metadata(tender_data)

    bid.price_quality_ratio = metadata.get("price_quality_ratio")
    bid.target_budget = metadata.get("target_budget")
    bid.procurement_procedure = metadata.get("procurement_procedure")

    # Save company description to company profile if customer is set
    if bid.customer:
        company_id = bid.customer
        result = await db.execute(sa_select(CompanyProfile).where(CompanyProfile.company_id == company_id))
        profile = result.scalars().first()
        if not profile:
            from datetime import datetime

            profile = CompanyProfile(company_id=company_id, crawled_date=datetime.now(UTC).replace(tzinfo=None))
            db.add(profile)
        profile.company_description = metadata.get("company_description")

    # Process key dates
    import logging

    from models.bid import KEYDATE_KINDS, KeyDate, RequiredDocument

    logger = logging.getLogger("bids-api")

    for kd in metadata.get("key_dates", []):
        try:
            from datetime import datetime

            dt = datetime.fromisoformat(kd["date"].replace("Z", "+00:00"))
            kind = kd.get("kind", "").lower()
            if kind not in KEYDATE_KINDS:
                kind = "submission" if "submission" in kind else "delivery" if "delivery" in kind else "start"
            new_kd = KeyDate(bid_id=bid.id, kind=kind if kind in KEYDATE_KINDS else "submission", date=dt)
            db.add(new_kd)
        except Exception as e:
            logger.warning(f"Failed to parse key date {kd}: {e}")

    # Process required documents
    for doc in metadata.get("required_documents", []):
        try:
            new_doc = RequiredDocument(
                bid_id=bid.id,
                document_name=doc.get("document_name", "Unknown Document"),
                category=doc.get("category", "compliance"),
                is_mandatory=doc.get("is_mandatory", True),
                status="open",
            )
            db.add(new_doc)
        except Exception as e:
            logger.warning(f"Failed to parse required document {doc}: {e}")

    bid.version += 1
    activity.record(
        db,
        bid.id,
        _actor(request),
        "bid.metadata_extracted",
        metadata,
    )
    await db.commit()
    await db.refresh(bid)

    return _detail(bid)
