import json
import threading
from time import perf_counter
from uuid import UUID

import psutil
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import DocumentPage
from tests.integration.test_ingestion import execute, upload
from tests.synthetic import pdf_bytes


def test_thousand_page_inspection(runtime):
    engine, config, client = runtime
    response = upload(client, pdf_bytes(1000), "synthetic-1000.pdf")
    assert response.status_code == 202
    document_id = UUID(response.json()["results"][0]["document_id"])
    process = psutil.Process()
    baseline = process.memory_info().rss
    samples = [baseline]
    stop = threading.Event()

    def sample():
        while not stop.wait(0.01):
            samples.append(process.memory_info().rss)

    sampler = threading.Thread(target=sample)
    sampler.start()
    started = perf_counter()
    try:
        job = execute(engine, config, document_id)
    finally:
        elapsed = perf_counter() - started
        stop.set()
        sampler.join()
    assert job.status == "completed" and job.pages_total == job.pages_done == 1000
    with Session(engine) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(DocumentPage)
                .where(DocumentPage.document_id == document_id)
            )
            == 1000
        )
    result = {
        "inspection_seconds": round(elapsed, 3),
        "pages": 1000,
        "process_peak_rss_mib": round(max(samples) / 1048576, 2),
        "process_rss_growth_mib": round((max(samples) - baseline) / 1048576, 2),
        "scope": "inspection and database writes, pytest process sampled every 10ms",
    }
    print("\nINSPECTION_MEASUREMENT=" + json.dumps(result))
