import os
import time
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

from docx import Document
from fastapi.testclient import TestClient

os.environ["APP_ENV"]="development"
from app import app

def make_docx(text):
    doc=Document(); doc.add_paragraph(text)
    output=BytesIO(); doc.save(output)
    return output.getvalue()

def test_parallel_batch_is_isolated():
    with TestClient(app) as client:
        payload=make_docx("设计压力为 0.8 MPa")
        def submit(index):
            response=client.post("/api/v1/review-tasks",headers={"Authorization":"Bearer dev-reviewer"},
                data={"scope":"{}"},files={"file":(f"batch-{index}.docx",payload,"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
            assert response.status_code==202,response.text
            return response.json()["task_id"]
        with ThreadPoolExecutor(max_workers=6) as pool:
            ids=list(pool.map(submit,range(12)))
        assert len(set(ids))==12
        deadline=time.monotonic()+25
        while time.monotonic()<deadline:
            states=[client.get(f"/api/v1/review-tasks/{tid}",headers={"Authorization":"Bearer dev-reviewer"}).json()["status"] for tid in ids]
            if all(x in {"completed","failed"} for x in states):
                break
            time.sleep(.1)
        assert states==["completed"]*12,states
        for tid in ids:
            detail=client.get(f"/api/v1/review-tasks/{tid}",headers={"Authorization":"Bearer dev-reviewer"}).json()
            assert detail["review_summary"]=="needs_review"
            assert detail["finding_count"]==1
