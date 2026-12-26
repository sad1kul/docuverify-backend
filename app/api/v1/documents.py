from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.models import Document, DocumentPage, ProcessingJob
from app.schemas.documents import (
    DocumentList,
    DocumentResponse,
    ErrorResponse,
    JobResponse,
    PageList,
    PageResponse,
    StatusResponse,
    UploadOutcome,
    UploadResponse,
)
from app.services.documents import ingest
from app.services.jobs import rescan_document, retry_document
from app.services.storage import IngestionError, receive_files

router = APIRouter(
    prefix="/api/v1/documents",
    tags=["documents"],
    responses={
        400: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        413: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
Limit = Annotated[int, Query(ge=1, le=100)]
Offset = Annotated[int, Query(ge=0, le=1000000)]


def require_document(session, document_id):
    document = session.get(Document, document_id)
    if document is None:
        raise IngestionError("Document not found", 404)
    return document


@router.post(
    "",
    response_model=UploadResponse,
    status_code=202,
    responses={
        409: {"model": UploadResponse},
        413: {"model": UploadResponse | ErrorResponse},
        422: {"model": UploadResponse | ErrorResponse},
        503: {"model": UploadResponse | ErrorResponse},
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["files"],
                        "properties": {
                            "files": {
                                "type": "array",
                                "minItems": 1,
                                "items": {"type": "string", "format": "binary"},
                            }
                        },
                    }
                }
            },
        }
    },
)
async def upload(request: Request):
    results = []
    async with receive_files(request, request.app.state.settings) as files:
        for file in files:
            try:
                result = await run_in_threadpool(
                    ingest, request.app.state.document_engine, request.app.state.settings, file
                )
            except (SQLAlchemyError, OSError):
                result = UploadOutcome(
                    filename=file.filename,
                    outcome="rejected",
                    http_status=503,
                    error="Document storage is unavailable; retry later",
                )
            results.append(result)
    code = 202
    if not any(r.outcome == "accepted" for r in results):
        codes = {r.http_status for r in results}
        code = next(c for c in (503, 413, 422, 409) if c in codes)
    return JSONResponse(UploadResponse(results=results).model_dump(mode="json"), status_code=code)


@router.get("", response_model=DocumentList)
def list_documents(request: Request, limit: Limit = 20, offset: Offset = 0):
    with Session(request.app.state.document_engine) as session:
        total = session.scalar(select(func.count()).select_from(Document))
        documents = session.scalars(
            select(Document)
            .order_by(Document.created_at.desc(), Document.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return DocumentList(
            items=[DocumentResponse.model_validate(d) for d in documents],
            total=total,
            limit=limit,
            offset=offset,
        )


@router.get("/{document_id}", response_model=DocumentResponse)
def get_document(document_id: UUID, request: Request):
    with Session(request.app.state.document_engine) as session:
        return DocumentResponse.model_validate(require_document(session, document_id))


@router.get("/{document_id}/status", response_model=StatusResponse)
def get_status(document_id: UUID, request: Request):
    with Session(request.app.state.document_engine) as session:
        document = require_document(session, document_id)
        job = session.scalar(
            select(ProcessingJob)
            .where(ProcessingJob.document_id == document_id)
            .order_by(ProcessingJob.created_at.desc(), ProcessingJob.id.desc())
            .limit(1)
        )
        return StatusResponse(
            document_id=document.id,
            status=document.status,
            processing_outcome=document.processing_outcome,
            active_stage=document.active_stage,
            job=JobResponse.model_validate(job) if job else None,
            total_pages=session.scalar(
                select(func.count())
                .select_from(DocumentPage)
                .where(DocumentPage.document_id == document_id)
            )
            or 0,
            succeeded_pages=session.scalar(
                select(func.count())
                .select_from(DocumentPage)
                .where(DocumentPage.document_id == document_id, DocumentPage.status == "extracted")
            )
            or 0,
            failed_pages=session.scalar(
                select(func.count())
                .select_from(DocumentPage)
                .where(DocumentPage.document_id == document_id, DocumentPage.status == "failed")
            )
            or 0,
            pending_pages=session.scalar(
                select(func.count())
                .select_from(DocumentPage)
                .where(DocumentPage.document_id == document_id, DocumentPage.status == "pending")
            )
            or 0,
            processing_pages=session.scalar(
                select(func.count())
                .select_from(DocumentPage)
                .where(DocumentPage.document_id == document_id, DocumentPage.status == "extracting")
            )
            or 0,
        )


@router.post("/{document_id}/retry", response_model=JobResponse, status_code=202)
def retry(document_id: UUID, request: Request):
    job = retry_document(request.app.state.document_engine, request.app.state.settings, document_id)
    return JobResponse.model_validate(job)


@router.post("/{document_id}/rescan", response_model=JobResponse, status_code=202)
def rescan(document_id: UUID, request: Request):
    job = rescan_document(
        request.app.state.document_engine, request.app.state.settings, document_id
    )
    return JobResponse.model_validate(job)


@router.get("/{document_id}/pages", response_model=PageList)
def list_pages(
    document_id: UUID,
    request: Request,
    limit: Limit = 20,
    offset: Offset = 0,
    include_text: bool = False,
):
    with Session(request.app.state.document_engine) as session:
        require_document(session, document_id)
        total = session.scalar(
            select(func.count())
            .select_from(DocumentPage)
            .where(DocumentPage.document_id == document_id)
        )
        pages = session.scalars(
            select(DocumentPage)
            .where(DocumentPage.document_id == document_id)
            .order_by(DocumentPage.page_number)
            .offset(offset)
            .limit(limit)
        )
        items = [PageResponse.model_validate(p) for p in pages]
        if not include_text:
            for item in items:
                item.text = None
        return PageList(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
        )
