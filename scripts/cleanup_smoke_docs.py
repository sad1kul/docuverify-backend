"""Review and optionally remove the two approved production smoke documents."""

from __future__ import annotations

import argparse
from pathlib import Path
from uuid import UUID

from sqlalchemy import create_engine, text

from app.core.config import Settings, postgres_url

ALLOWED_DOCUMENTS = {
    UUID("daf48e32-fe44-45b6-bbbc-7cd3390e0951"): "smoke.csv",
    UUID("3de47010-a587-424e-9468-efb734ba00e5"): "smoke_scan.pdf",
}

COUNT_SQL = {
    "documents": text("SELECT count(*) FROM documents WHERE id = :document_id"),
    "document_pages": text("SELECT count(*) FROM document_pages WHERE document_id = :document_id"),
    "processing_jobs": text(
        "SELECT count(*) FROM processing_jobs WHERE document_id = :document_id"
    ),
}


def require_allowed_ids(document_ids: tuple[UUID, ...]) -> None:
    if document_ids != tuple(ALLOWED_DOCUMENTS):
        raise ValueError("Cleanup IDs do not match the fixed smoke-document allowlist")


def safe_storage_path(storage_root: Path, relative_path: str) -> Path:
    root = storage_root.resolve()
    candidate = (root / relative_path).resolve()
    if candidate == root or not candidate.is_relative_to(root):
        raise ValueError("Stored file path resolves outside STORAGE_ROOT")
    return candidate


def fetch_documents(connection, ids: tuple[UUID, ...], storage_root: Path):
    rows = (
        connection.execute(
            text(
                "SELECT id, original_filename, storage_path FROM documents "
                "WHERE id IN (:first_id, :second_id) ORDER BY id"
            ),
            {"first_id": ids[0], "second_id": ids[1]},
        )
        .mappings()
        .all()
    )
    found = {row["id"]: row for row in rows}
    if set(found) != set(ids):
        raise RuntimeError("The database does not contain exactly the two approved documents")

    documents = []
    for document_id in ids:
        row = found[document_id]
        if row["original_filename"] != ALLOWED_DOCUMENTS[document_id]:
            raise RuntimeError("A document ID does not match its expected filename")
        documents.append(
            {
                "id": document_id,
                "filename": row["original_filename"],
                "storage_path": row["storage_path"],
                "file_path": safe_storage_path(storage_root, row["storage_path"]),
                "pages": connection.execute(
                    COUNT_SQL["document_pages"], {"document_id": document_id}
                ).scalar_one(),
                "jobs": connection.execute(
                    COUNT_SQL["processing_jobs"], {"document_id": document_id}
                ).scalar_one(),
            }
        )
    return documents


def print_plan(documents, apply: bool) -> None:
    if apply:
        print("APPLY: deleting the rows and files listed below")
    else:
        print("DRY RUN: no rows or files were changed")
    print(f"documents: {len(documents)}")
    for document in documents:
        print(
            f"{document['id']} {document['filename']}: documents=1, "
            f"document_pages={document['pages']}, processing_jobs={document['jobs']}, "
            f"storage_path={document['file_path']}"
        )


def delete_rows(engine, ids: tuple[UUID, ...], documents) -> None:
    expected_pages = sum(doc["pages"] for doc in documents)
    expected_jobs = sum(doc["jobs"] for doc in documents)
    with engine.begin() as connection:
        for table, expected in (
            ("document_pages", expected_pages),
            ("processing_jobs", expected_jobs),
        ):
            result = connection.execute(
                text(f"DELETE FROM {table} WHERE document_id IN (:first_id, :second_id)"),
                {"first_id": ids[0], "second_id": ids[1]},
            )
            if result.rowcount != expected:
                raise RuntimeError(f"Deleted {result.rowcount} {table} rows; expected {expected}")

        result = connection.execute(
            text("DELETE FROM documents WHERE id IN (:first_id, :second_id)"),
            {"first_id": ids[0], "second_id": ids[1]},
        )
        if result.rowcount != len(ids):
            raise RuntimeError(f"Deleted {result.rowcount} document rows; expected {len(ids)}")


def remaining_counts(engine, ids: tuple[UUID, ...]) -> None:
    with engine.connect() as connection:
        for document_id in ids:
            counts = {
                name: connection.execute(query, {"document_id": document_id}).scalar_one()
                for name, query in COUNT_SQL.items()
            }
            print(
                f"{document_id}: documents={counts['documents']}, "
                f"document_pages={counts['document_pages']}, "
                f"processing_jobs={counts['processing_jobs']}"
            )
            if any(counts.values()):
                raise RuntimeError("Cleanup verification found residual database rows")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="delete the approved smoke documents")
    args = parser.parse_args()

    ids = tuple(ALLOWED_DOCUMENTS)
    require_allowed_ids(ids)
    settings = Settings()
    url = postgres_url(settings.database_url)
    if url.username != "docuverify_app" or url.database != "docuverify":
        raise RuntimeError("Cleanup requires the runtime role on the docuverify database")

    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 8})
    try:
        with engine.connect() as connection:
            documents = fetch_documents(connection, ids, settings.storage_root)
        print_plan(documents, args.apply)
        if not args.apply:
            return

        delete_rows(engine, ids, documents)
        print("Database rows committed for deletion; removing stored files")
        for document in documents:
            file_path = safe_storage_path(settings.storage_root, document["storage_path"])
            file_path.unlink(missing_ok=True)
            print(f"Removed stored file: {file_path}")
        remaining_counts(engine, ids)
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
