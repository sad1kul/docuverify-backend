"""Versioned segments, extraction results, manual correction and retry API."""

import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, exists, func, select
from sqlalchemy.orm import Session

from app.models import Document, DocumentPage, InvoiceExtraction, InvoiceSegment, ValidationIssue
from app.schemas.extractions import (
    AiSuggestionsResponse,
    DocumentExtractionList,
    ExtractionDetail,
    ExtractionList,
    ExtractionResponse,
    IssueResponse,
    RetryJobResponse,
    SegmentResponse,
)
from app.services.additional_fields import AdditionalFieldError, apply_additional_fields_patch
from app.services.ai_suggestions import generate_ai_suggestions
from app.services.field_jobs import retry_field_extraction
from app.services.storage import IngestionError
from app.services.structured_extraction import normalize_invoice_number, normalize_supplier
from app.services.suggestions import build_suggestions
from app.services.validation import apply_manual_patch

router = APIRouter(prefix="/api/v1", tags=["extractions"])
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=1000000)]
AMOUNT = re.compile(r"^-?\d+(?:\.\d+)?$")


class PatchBody(BaseModel):
    model_config = ConfigDict(extra="allow")


def _document(session: Session, document_id: UUID):
    if session.get(Document, document_id) is None:
        raise IngestionError("document_not_found", 404)


def _extraction(session: Session, extraction_id: UUID, lock: bool = False):
    statement = select(InvoiceExtraction).where(InvoiceExtraction.id == extraction_id)
    if lock:
        statement = statement.with_for_update()
    row = session.scalar(statement)
    if row is None:
        raise IngestionError("extraction_not_found", 404)
    return row


def _detail(session: Session, row: InvoiceExtraction):
    issues = session.scalars(
        select(ValidationIssue)
        .where(ValidationIssue.extraction_id == row.id)
        .order_by(ValidationIssue.created_at, ValidationIssue.id)
    )
    document_outcome = session.scalar(
        select(Document.processing_outcome)
        .join(InvoiceSegment, InvoiceSegment.document_id == Document.id)
        .where(InvoiceSegment.id == row.segment_id)
    )
    return ExtractionDetail.model_validate(
        {
            **_row_payload(row),
            "issues": [IssueResponse.model_validate(issue) for issue in issues],
            "suggestions": build_suggestions(
                status=row.status,
                source=row.source,
                fields=row.fields,
                additional_fields=row.additional_fields,
                document_outcome=document_outcome,
            ),
        }
    )


def _row_payload(row):
    return {
        **{column.name: getattr(row, column.name) for column in row.__table__.columns},
        "total_amount": str(row.total_amount) if row.total_amount is not None else None,
    }


@router.get("/documents/{document_id}/segments", response_model=list[SegmentResponse])
def list_segments(document_id: UUID, request: Request, limit: Limit = 20, offset: Offset = 0):
    with Session(request.app.state.document_engine) as session:
        _document(session, document_id)
        segments = session.scalars(
            select(InvoiceSegment)
            .where(InvoiceSegment.document_id == document_id)
            .order_by(InvoiceSegment.segment_index)
            .offset(offset)
            .limit(limit)
        )
        return [SegmentResponse.model_validate(segment) for segment in segments]


def _document_rows(session, document_id, limit, offset):
    query = (
        select(InvoiceExtraction)
        .join(InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id)
        .where(InvoiceSegment.document_id == document_id)
    )
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = session.scalars(
        query.order_by(InvoiceSegment.segment_index, InvoiceExtraction.record_index)
        .offset(offset)
        .limit(limit)
    )
    return total, [ExtractionResponse.model_validate(_row_payload(row)) for row in rows]


@router.get("/documents/{document_id}/extractions", response_model=DocumentExtractionList)
def list_document_extractions(
    document_id: UUID, request: Request, limit: Limit = 20, offset: Offset = 0
):
    with Session(request.app.state.document_engine) as session:
        _document(session, document_id)
        total, items = _document_rows(session, document_id, limit, offset)
        summary = {status: 0 for status in ("pending", "completed", "failed", "skipped")}
        counts = session.execute(
            select(InvoiceExtraction.status, func.count())
            .join(InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id)
            .where(InvoiceSegment.document_id == document_id)
            .group_by(InvoiceExtraction.status)
        )
        summary.update({status: count for status, count in counts})
        return DocumentExtractionList(
            items=items, total=total, limit=limit, offset=offset, summary=summary
        )


@router.get("/extractions", response_model=ExtractionList)
def list_extractions(
    request: Request,
    limit: Limit = 20,
    offset: Offset = 0,
    supplier: str | None = None,
    invoice_number: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    currency: str | None = None,
    total_min: Decimal | None = None,
    total_max: Decimal | None = None,
    review_status: str | None = None,
    has_errors: bool | None = None,
    document_id: UUID | None = None,
    q: str | None = None,
):
    with Session(request.app.state.document_engine) as session:
        query = select(InvoiceExtraction).join(
            InvoiceSegment, InvoiceExtraction.segment_id == InvoiceSegment.id
        )
        conditions = []
        if supplier:
            conditions.append(
                InvoiceExtraction.supplier_name_norm.startswith(normalize_supplier(supplier))
            )
        if invoice_number:
            conditions.append(
                InvoiceExtraction.invoice_number_norm.startswith(
                    normalize_invoice_number(invoice_number)
                )
            )
        if date_from:
            conditions.append(InvoiceExtraction.invoice_date >= date_from)
        if date_to:
            conditions.append(InvoiceExtraction.invoice_date <= date_to)
        if currency:
            conditions.append(InvoiceExtraction.currency == currency)
        if total_min is not None:
            conditions.append(InvoiceExtraction.total_amount >= total_min)
        if total_max is not None:
            conditions.append(InvoiceExtraction.total_amount <= total_max)
        if review_status:
            if review_status not in {"valid", "needs_review"}:
                raise IngestionError("invalid_review_status", 422)
            conditions.append(InvoiceExtraction.review_status == review_status)
        if has_errors is not None:
            error_exists = exists(
                select(1).where(
                    ValidationIssue.extraction_id == InvoiceExtraction.id,
                    ValidationIssue.severity == "error",
                )
            )
            conditions.append(error_exists if has_errors else ~error_exists)
        if document_id:
            conditions.append(InvoiceSegment.document_id == document_id)
        if q:
            prefix = normalize_supplier(q)
            number_prefix = normalize_invoice_number(q)
            conditions.append(
                (InvoiceExtraction.supplier_name_norm.startswith(prefix))
                | (InvoiceExtraction.invoice_number_norm.startswith(number_prefix))
            )
        if conditions:
            query = query.where(and_(*conditions))
        total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows = session.scalars(
            query.order_by(InvoiceExtraction.created_at.desc(), InvoiceExtraction.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return ExtractionList(
            items=[ExtractionResponse.model_validate(_row_payload(row)) for row in rows],
            total=total,
            limit=limit,
            offset=offset,
        )


@router.get("/extractions/{extraction_id}", response_model=ExtractionDetail)
def get_extraction(extraction_id: UUID, request: Request):
    with Session(request.app.state.document_engine) as session:
        return _detail(session, _extraction(session, extraction_id))


@router.patch("/extractions/{extraction_id}", response_model=ExtractionDetail)
def patch_extraction(extraction_id: UUID, body: PatchBody, request: Request):
    patch: dict[str, Any] = body.model_dump(exclude_unset=True)
    additional_patch = patch.pop("additional_fields", None)
    if not patch and additional_patch is None:
        raise IngestionError("empty_patch", 422)
    writable = {
        "invoice_number",
        "invoice_date",
        "supplier_name",
        "customer_name",
        "subtotal",
        "tax",
        "total",
        "currency",
        "line_items",
    }
    if set(patch) - writable:
        raise IngestionError("invalid_patch", 422)
    if "line_items" in patch and not isinstance(patch["line_items"], list):
        raise IngestionError("invalid_patch", 422)
    for name in ("invoice_number", "supplier_name", "customer_name"):
        if name in patch and patch[name] is not None and not isinstance(patch[name], str):
            raise IngestionError("invalid_patch", 422)
    for name in ("subtotal", "tax", "total"):
        value = patch.get(name)
        if value is not None and (not isinstance(value, str) or not AMOUNT.fullmatch(value)):
            raise IngestionError("invalid_patch", 422)
    if "currency" in patch and patch["currency"] is not None:
        if not isinstance(patch["currency"], str) or not re.fullmatch(
            r"[A-Z]{3}", patch["currency"]
        ):
            raise IngestionError("invalid_patch", 422)
    if "invoice_date" in patch and patch["invoice_date"] is not None:
        value = patch["invoice_date"]
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise IngestionError("invalid_patch", 422)
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            raise IngestionError("invalid_patch", 422) from None
        if not 1900 <= parsed.year <= 2100:
            raise IngestionError("invalid_patch", 422)
    if "line_items" in patch and patch["line_items"] is not None:
        for line in patch["line_items"]:
            if not isinstance(line, dict):
                raise IngestionError("invalid_patch", 422)
            for name in ("quantity", "unit_price", "amount"):
                value = line.get(name)
                if value is not None and (
                    not isinstance(value, str) or not AMOUNT.fullmatch(value)
                ):
                    raise IngestionError("invalid_patch", 422)
    with Session(request.app.state.document_engine) as session, session.begin():
        extraction = _extraction(session, extraction_id, lock=True)
        additional_fields = None
        if additional_patch is not None:
            try:
                additional_fields = apply_additional_fields_patch(
                    extraction.additional_fields, additional_patch
                )
            except AdditionalFieldError as error:
                raise IngestionError(str(error), 422) from None
        apply_manual_patch(session, extraction, patch, additional_fields)
    with Session(request.app.state.document_engine) as session:
        return _detail(session, _extraction(session, extraction_id))


@router.post(
    "/extractions/{extraction_id}/ai-suggestions",
    response_model=AiSuggestionsResponse,
)
def post_ai_suggestions(extraction_id: UUID, request: Request):
    with Session(request.app.state.document_engine) as session:
        row = _extraction(session, extraction_id)
        segment = session.get(InvoiceSegment, row.segment_id)
        document_outcome = (
            session.scalar(
                select(Document.processing_outcome).where(Document.id == segment.document_id)
            )
            if segment is not None
            else None
        )
        document_text = ""
        if segment is not None:
            pages = session.scalars(
                select(DocumentPage)
                .where(
                    DocumentPage.document_id == segment.document_id,
                    DocumentPage.page_number >= segment.page_start,
                    DocumentPage.page_number <= segment.page_end,
                )
                .order_by(DocumentPage.page_number)
            )
            document_text = "\n".join(page.text or "" for page in pages)
        fields = dict(row.fields or {})
        additional_fields = dict(row.additional_fields or {})
        status = row.status
        source = row.source

    transport = getattr(request.app.state, "ai_suggestions_transport", None)
    result = generate_ai_suggestions(
        config=request.app.state.settings,
        extraction_id=extraction_id,
        status=status,
        source=source,
        fields=fields,
        additional_fields=additional_fields,
        document_text=document_text,
        document_outcome=document_outcome,
        transport=transport,
    )
    return AiSuggestionsResponse.model_validate(result)


@router.post(
    "/documents/{document_id}/extraction/retry",
    response_model=RetryJobResponse,
    status_code=202,
)
def retry_extraction(document_id: UUID, request: Request):
    job = retry_field_extraction(
        request.app.state.document_engine, request.app.state.settings, document_id
    )
    return RetryJobResponse.model_validate(job)
