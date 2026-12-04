import io
import os
import time
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from docx import Document
from fastapi.testclient import TestClient
os.environ["APP_ENV"]="development"
import app as service
from app import app
from PIL import Image, ImageDraw

ADMIN={"Authorization":"Bearer dev-admin"}
REVIEWER={"Authorization":"Bearer dev-reviewer"}

def docx(text):
    doc=Document()
    doc.add_paragraph(text)
    out=io.BytesIO()
    doc.save(out)
    return out.getvalue()

def until(client,path,headers,expected,timeout=15):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        response=client.get(path,headers=headers)
        assert response.status_code==200,response.text
        value=response.json()
        status=value.get("parse_status",value.get("status"))
        if status in expected:
            return value
        time.sleep(.1)
    raise AssertionError(f"never reached {expected}: {value}")

def test_reference_review_history_and_permissions():
    with TestClient(app) as client:
        stamp=str(time.time_ns())
        ref=client.post("/api/v1/reference-documents",headers=ADMIN,
            data={"title":"测试标准"+stamp,"category":"standard","version":"1.0",
                  "scope":'{"project":"smoke-'+stamp+'"}',"effective_at":"2020-01-01T00:00:00+08:00"},
            files={"file":("standard.docx",docx("测试项目设计压力不得低于 1.0 MPa"),"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
        assert ref.status_code==202,ref.text
        ref=ref.json()
        ready=until(client,f"/api/v1/reference-documents/{ref['reference_id']}/versions/{ref['version_id']}",ADMIN,{"ready","failed"})
        assert ready["parse_status"]=="ready",ready
        task=client.post("/api/v1/review-tasks",headers=REVIEWER,
            data={"scope":'{"project":"smoke-'+stamp+'"}'},
            files={"file":("review.docx",docx("测试项目设计压力为 0.8 MPa"),"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
        assert task.status_code==202,task.text
        task_id=task.json()["task_id"]
        complete=until(client,f"/api/v1/review-tasks/{task_id}",REVIEWER,{"completed","failed"})
        assert complete["status"]=="completed",complete
        findings=client.get(f"/api/v1/review-tasks/{task_id}/findings",headers=REVIEWER).json()
        assert findings["total"]>=1,findings
        conflict=next(x for x in findings["items"] if x["type"]=="conflict")
        assert conflict["verification_state"]=="supported"
        assert conflict["evidence"][0]["reference_version_id"]==ref["version_id"]
        assert client.get(f"/api/v1/review-tasks/{task_id}",headers={"Authorization":"Bearer dev-reviewer-b"}).status_code==404
        viewer={"Authorization":"Bearer dev-viewer"}
        assert client.get(f"/api/v1/review-tasks/{task_id}",headers=viewer).status_code==404
        assert client.post(f"/api/v1/review-tasks/{task_id}/share",headers=REVIEWER,json={"user_id":"viewer"}).status_code==200
        assert client.get(f"/api/v1/review-tasks/{task_id}",headers=viewer).status_code==200
        assert client.patch(f"/api/v1/findings/{conflict['id']}",headers=viewer,json={"decision":"confirmed"}).status_code==403
        action=client.patch(f"/api/v1/findings/{conflict['id']}",headers=REVIEWER,json={"decision":"confirmed","comment":"已核对"})
        assert action.status_code==200,action.text
        actions=client.get(f"/api/v1/findings/{conflict['id']}/actions",headers=REVIEWER).json()
        assert actions["total"]==1 and actions["items"][0]["comment"]=="已核对"
        assert client.get(f"/api/v1/review-tasks/{task_id}/runs",headers=REVIEWER).json()["total"]==1

def test_ocr_retry_and_restricted_preview():
    with TestClient(app) as client:
        img=Image.new("RGB",(600,150),"white")
        ImageDraw.Draw(img).text((30,50),"TEST 123456",fill="black")
        out=io.BytesIO(); img.save(out,"PNG")
        created=client.post("/api/v1/review-tasks",headers=REVIEWER,data={"scope":"{}"},
            files={"file":("scan.png",out.getvalue(),"image/png")})
        assert created.status_code==202,created.text
        tid=created.json()["task_id"]
        result=until(client,f"/api/v1/review-tasks/{tid}",REVIEWER,{"completed","failed"},timeout=30)
        assert result["status"]=="completed",result
        document=client.get(f"/api/v1/review-tasks/{tid}/document",headers=REVIEWER).json()
        assert "TEST" in document["pages"][0]["text"]
        url=document["pages"][0]["preview_url"]
        assert client.get(url,headers=REVIEWER).status_code==200
        assert client.get(url,headers={"Authorization":"Bearer dev-reviewer-b"}).status_code==404
        assert client.post(f"/api/v1/review-tasks/{tid}/retry",headers=REVIEWER).status_code==409

        with patch("app.extract",side_effect=ValueError("OCR_TIMEOUT")):
            failed=client.post("/api/v1/review-tasks",headers=REVIEWER,data={"scope":"{}"},
                files={"file":("retry.docx",docx("普通待审核文档"),"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
            assert failed.status_code==202,failed.text
            failed_id=failed.json()["task_id"]
            assert until(client,f"/api/v1/review-tasks/{failed_id}",REVIEWER,{"failed"})["error_code"]=="OCR_TIMEOUT"
        retried=client.post(f"/api/v1/review-tasks/{failed_id}/retry",headers=REVIEWER)
        assert retried.status_code==202,retried.text
        assert until(client,f"/api/v1/review-tasks/{failed_id}",REVIEWER,{"completed","failed"})["status"]=="completed"
        runs=client.get(f"/api/v1/review-tasks/{failed_id}/runs",headers=REVIEWER).json()
        assert runs["total"]==2
        assert runs["items"][1]["error_code"]=="OCR_TIMEOUT"
        assert client.get(f"/api/v1/review-tasks/{failed_id}/findings?run_id={runs['items'][1]['id']}",headers=REVIEWER).json()["total"]==0

def test_invalid_requests_and_permissions():
    with TestClient(app) as client:
        assert client.get("/").status_code==200
        assert client.get("/health").status_code==200
        assert client.get("/ready").status_code==200
        assert client.get("/openapi.json").status_code==200
        assert client.get("/api/v1/review-tasks").status_code==401
        assert client.get("/api/v1/review-tasks?page_size=10000",headers=REVIEWER).status_code==422
        assert client.post("/api/v1/reference-documents",headers=REVIEWER,
            data={"title":"x","category":"standard","version":"1","effective_at":"2020-01-01T00:00:00+00:00"},
            files={"file":("x.pdf",b"%PDF-bad","application/pdf")}).status_code==403
        assert client.post("/api/v1/review-tasks",headers=REVIEWER,data={"scope":"not-json"},
            files={"file":("x.pdf",b"%PDF-bad","application/pdf")}).status_code==422
        assert client.post("/api/v1/review-tasks",headers=REVIEWER,data={"scope":"{}"},
            files={"file":("x.pdf",b"not-a-pdf","application/pdf")}).status_code==422

def test_time_boundaries_version_and_concurrent_retry():
    with TestClient(app) as client:
        stamp=str(time.time_ns())
        def reference(version,effective,expires="",reference_id=""):
            form={"title":"边界标准"+stamp,"category":"standard","version":version,"scope":"{}","effective_at":effective}
            if expires: form["expires_at"]=expires
            if reference_id: form["reference_id"]=reference_id
            response=client.post("/api/v1/reference-documents",headers=ADMIN,data=form,
                files={"file":("standard.docx",docx("设计压力不得低于 1.0 MPa"),"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
            assert response.status_code==202,response.text
            data=response.json()
            assert until(client,f"/api/v1/reference-documents/{data['reference_id']}/versions/{data['version_id']}",ADMIN,{"ready","failed"})["parse_status"]=="ready"
            return data
        expired=reference("1","2019-01-01T00:00:00+00:00","2020-01-01T00:00:00+00:00")
        future=reference("2","2099-01-01T00:00:00+00:00",reference_id=expired["reference_id"])
        for version in (expired["version_id"],future["version_id"]):
            response=client.post("/api/v1/review-tasks",headers=REVIEWER,
                data={"scope":"{}","reference_version_ids":'["'+version+'"]'},
                files={"file":("review.docx",docx("设计压力为 0.8 MPa"),"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
            assert response.status_code==422,response.text
        duplicate=client.post("/api/v1/reference-documents",headers=ADMIN,
            data={"title":"重复","category":"standard","version":"2","scope":"{}",
                  "effective_at":"2099-01-01T00:00:00+00:00","reference_id":expired["reference_id"]},
            files={"file":("standard.docx",docx("设计压力不得低于 1.0 MPa"),"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
        assert duplicate.status_code==409
        assert client.patch(f"/api/v1/reference-documents/{expired['reference_id']}/versions/{future['version_id']}",
            headers=REVIEWER,json={"is_active":False}).status_code==403

        with patch("app.extract",side_effect=ValueError("FORCED_FAILURE")):
            created=client.post("/api/v1/review-tasks",headers=REVIEWER,data={"scope":"{}"},
                files={"file":("fail.docx",docx("待审核"),"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
            tid=created.json()["task_id"]
            until(client,f"/api/v1/review-tasks/{tid}",REVIEWER,{"failed"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda _:client.post(f"/api/v1/review-tasks/{tid}/retry",headers=REVIEWER).status_code,range(2)))
        assert sorted(results)==[202,409],results
        assert until(client,f"/api/v1/review-tasks/{tid}",REVIEWER,{"completed","failed"})["status"]=="completed"
        assert client.get(f"/api/v1/review-tasks/{tid}/runs",headers=REVIEWER).json()["total"]==2

def test_effective_inclusive_expiry_exclusive(monkeypatch):
    with TestClient(app) as client:
        response=client.post("/api/v1/reference-documents",headers=ADMIN,
            data={"title":"边界时间"+str(time.time_ns()),"category":"standard","version":"1.0","scope":"{}",
                  "effective_at":"2030-01-01T00:00:00+00:00","expires_at":"2031-01-01T00:00:00+00:00"},
            files={"file":("time.docx",docx("设计压力不得低于 1.0 MPa"),"application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
        created=response.json()
        until(client,f"/api/v1/reference-documents/{created['reference_id']}/versions/{created['version_id']}",ADMIN,{"ready"})
        def contains(at):
            monkeypatch.setattr(service,"now",lambda:at)
            return created["version_id"] in {x["version_id"] for x in service.select_references({},None)}
        assert not contains("2029-12-31T23:59:59+00:00")
        assert contains("2030-01-01T00:00:00+00:00")
        assert contains("2030-12-31T23:59:59+00:00")
        assert not contains("2031-01-01T00:00:00+00:00")

