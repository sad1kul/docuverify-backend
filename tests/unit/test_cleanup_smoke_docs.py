from uuid import uuid4

import pytest

from scripts.cleanup_smoke_docs import ALLOWED_DOCUMENTS, require_allowed_ids, safe_storage_path

DOCUMENT_IDS = tuple(ALLOWED_DOCUMENTS)


def test_cleanup_id_allowlist_rejects_nonexact_tuples():
    assert require_allowed_ids(DOCUMENT_IDS) is None
    invalid_tuples = (
        (uuid4(), DOCUMENT_IDS[1]),
        (*DOCUMENT_IDS, uuid4()),
        tuple(reversed(DOCUMENT_IDS)),
        DOCUMENT_IDS[:1],
    )
    for document_ids in invalid_tuples:
        with pytest.raises(ValueError, match="fixed smoke-document allowlist"):
            require_allowed_ids(document_ids)


def test_storage_path_accepts_relative_and_rejects_escapes(tmp_path):
    root = tmp_path / "documents"
    root.mkdir()
    relative_path = "ab/0123456789abcdef0123456789abcdef.csv"
    assert safe_storage_path(root, relative_path) == root.resolve() / relative_path
    for path in ("../outside.csv", "/etc/passwd", "."):
        with pytest.raises(ValueError, match="outside STORAGE_ROOT"):
            safe_storage_path(root, path)


def test_storage_path_rejects_symlink_escape(tmp_path):
    root = tmp_path / "documents"
    root.mkdir()
    outside = tmp_path / "outside.csv"
    outside.touch()
    (root / "link.csv").symlink_to(outside)
    with pytest.raises(ValueError, match="outside STORAGE_ROOT"):
        safe_storage_path(root, "link.csv")
