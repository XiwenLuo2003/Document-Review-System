"""Document Review System API and local worker. Run: uvicorn app:app --reload."""
import contextvars
import hashlib
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from fastapi.exceptions import RequestValidationError

import db
from engine import checks
from parser import extract, verify_file

ROOT = Path(__file__).resolve().parent
executor = ThreadPoolExecutor(max_workers=3)
request_id_var = contextvars.ContextVar("request_id", default="-")
logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("document-review")

def now():
    return datetime.now(timezone.utc).isoformat()

def uid(prefix):
    return prefix + "_" + uuid.uuid4().hex

def log(event, **fields):
    level = "ERROR" if event.endswith("failed") else "WARN" if event.endswith("rejected") else "INFO"
    logger.log(getattr(logging,level),json.dumps({"timestamp": now(), "level": level, "event": event,
                            "service": "api-worker", "request_id": request_id_var.get(),
                            "trace_id":request_id_var.get(), **fields}, ensure_ascii=False))

class Problem(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message

def fail(status, code, message):
    raise Problem(status, code, message)

def actor(authorization: str = Header(default="")):
    token = authorization.removeprefix("Bearer ").strip()
    development = os.getenv("APP_ENV", "production") == "development"
    keys = {os.getenv("ADMIN_TOKEN", "dev-admin" if development else ""): ("admin", "admin"),
            os.getenv("REVIEWER_TOKEN", "dev-reviewer" if development else ""): ("reviewer", "reviewer"),
            os.getenv("REVIEWER_B_TOKEN", "dev-reviewer-b" if development else ""): ("reviewer_b", "reviewer"),
            os.getenv("VIEWER_TOKEN", "dev-viewer" if development else ""): ("viewer", "viewer")}
    keys.pop("", None)
    if token not in keys:
        fail(401, "UNAUTHORIZED", "请先登录")
    return keys[token]

def require_admin(who):
    if who[1] != "admin":
        fail(403, "FORBIDDEN", "无权管理参考资料")

def can_read_task(row, who):
    return who[1] == "admin" or row["submitted_by"] == who[0] or bool(db.one("SELECT 1 AS ok FROM task_access WHERE task_id=? AND user_id=?",(row["id"],who[0])))

def task_for(task_id, who, edit=False):
    row = db.one("SELECT * FROM review_tasks WHERE id=?", (task_id,))
    if not row or (not can_read_task(row,who)) or (edit and who[1]!="admin" and row["submitted_by"]!=who[0]):
        fail(404, "NOT_FOUND", "任务不存在")
    return row

def reference_for(reference_id, version_id=None):
    if version_id:
        row = db.one("SELECT rv.*, rd.title, rd.category FROM reference_versions rv JOIN reference_documents rd ON rd.id=rv.reference_id WHERE rv.id=? AND rv.reference_id=?", (version_id, reference_id))
    else:
        row = db.one("SELECT * FROM reference_documents WHERE id=?", (reference_id,))
    if not row:
        fail(404, "NOT_FOUND", "参考资料不存在")
    return row

def parse_scope(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        fail(422, "INVALID_SCOPE", "scope 必须是 JSON 对象")
    if not isinstance(value, dict) or set(value) - {"industry", "project", "region"}:
        fail(422, "INVALID_SCOPE", "scope 只能包含 industry、project、region")
    if any(not isinstance(v, str) or len(v) > 100 for v in value.values()):
        fail(422, "INVALID_SCOPE", "scope 字段必须是长度不超过 100 的字符串")
    return value

def parse_time(raw, required=False):
    if not raw:
        if required:
            fail(422, "INVALID_TIME", "缺少生效时间")
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if value.tzinfo is None:
            raise ValueError()
        return value.astimezone(timezone.utc).isoformat()
    except ValueError:
        fail(422, "INVALID_TIME", "时间必须是带时区的 ISO 8601")

def store_blob(content, original_name, mime):
    file_id = uid("file")
    key = file_id + Path(original_name).suffix.lower()
    path = db.FILES / key
    log("outbound_request_started", target="local_object_store", operation="write", file_id=file_id)
    path.write_bytes(content)
    with db.connect() as conn:
        conn.execute("INSERT INTO files VALUES(?,?,?,?,?,?,?)", (file_id,key,hashlib.sha256(content).hexdigest(),mime,len(content),original_name,now()))
    log("outbound_request_finished", target="local_object_store", operation="write", file_id=file_id, bytes=len(content))
    return file_id

def read_blob(file_id):
    row = db.one("SELECT object_key FROM files WHERE id=?", (file_id,))
    if not row:
        raise FileNotFoundError(file_id)
    log("outbound_request_started", target="local_object_store", operation="read", file_id=file_id)
    content=(db.FILES / row["object_key"]).read_bytes()
    log("outbound_request_finished", target="local_object_store", operation="read", file_id=file_id, bytes=len(content))
    return content

def state(table, key, target, allowed):
    column = "parse_status" if table == "reference_versions" else "status"
    with db.LOCK:
        with db.connect() as conn:
            row = conn.execute(f"SELECT {column} AS current_status FROM {table} WHERE id=?", (key,)).fetchone()
            if not row:
                return False
            old = row["current_status"]
            log("state_transition_requested", entity_type=table, entity_id=key, from_state=old, to_state=target)
            if old not in allowed:
                log("state_transition_rejected", entity_type=table, entity_id=key, from_state=old, to_state=target)
                return False
            result = conn.execute(f"UPDATE {table} SET {column}=? WHERE id=? AND {column}=?", (target,key,old))
            if table == "review_tasks":
                conn.execute("UPDATE review_tasks SET updated_at=? WHERE id=?", (now(),key))
            if table == "reference_versions":
                conn.execute("UPDATE reference_versions SET updated_at=? WHERE id=?", (now(),key))
            if result.rowcount != 1:
                log("state_transition_failed", entity_type=table, entity_id=key, from_state=old, to_state=target)
                return False
    log("state_transition_applied", entity_type=table, entity_id=key, from_state=old, to_state=target)
    return True

def dispatch(kind, target_id):
    log("job_enqueue_started", kind=kind, target_id=target_id)
    try:
        context=contextvars.copy_context()
        executor.submit(context.run, process_reference if kind == "reference" else process_task, target_id)
        with db.connect() as conn:
            conn.execute("UPDATE outbox SET delivered=1 WHERE kind=? AND target_id=?", (kind,target_id))
        log("job_enqueue_finished", kind=kind, target_id=target_id)
    except Exception as exc:
        log("job_enqueue_failed", kind=kind, target_id=target_id, error_type=type(exc).__name__)

def save_pages(owner_type, owner_id, pages):
    for page in pages:
        preview_id = store_blob(page["preview"], f"page-{page['page_no']}.png", "image/png") if page["preview"] else None
        with db.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO document_pages VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid("page"),owner_type,owner_id,page["page_no"],page["width"],page["height"],page["text"],
                 page["confidence"],preview_id,page["engine"],page["version"],json.dumps(page["bbox"]),now()))

def process_reference(version_id):
    if request_id_var.get()=="-":
        request_id_var.set(uid("job"))
    log("job_received", kind="reference", reference_version_id=version_id)
    if not state("reference_versions",version_id,"processing",{"queued"}):
        return
    try:
        row = db.one("SELECT rv.file_id, f.original_name FROM reference_versions rv JOIN files f ON rv.file_id=f.id WHERE rv.id=?", (version_id,))
        log("outbound_request_started", target="local_parser_ocr", operation="parse_reference", reference_version_id=version_id)
        pages = extract(read_blob(row["file_id"]), Path(row["original_name"]).suffix)
        log("outbound_request_finished", target="local_parser_ocr", operation="parse_reference", reference_version_id=version_id, page_count=len(pages))
        if not any(p["text"].strip() for p in pages):
            raise ValueError("EMPTY_TEXT")
        save_pages("reference_version",version_id,pages)
        with db.connect() as conn:
            for page in pages:
                for line in page["text"].splitlines():
                    if line.strip():
                        conn.execute("INSERT INTO text_chunks VALUES(?,?,?,?,?,?,?)",
                            (uid("chunk"),version_id,page["page_no"],None,line.strip(),json.dumps(page["bbox"]),now()))
        state("reference_versions",version_id,"ready",{"processing"})
        log("job_finished", kind="reference", reference_version_id=version_id)
    except Exception as exc:
        with db.connect() as conn:
            safe_error = str(exc) if isinstance(exc,ValueError) and str(exc) in {"PAGE_LIMIT","PAGE_DIMENSION_LIMIT","DOCX_EXPANSION_LIMIT","IMAGE_LIMIT","EMPTY_TEXT","INVALID_FORMAT"} else type(exc).__name__
            conn.execute("UPDATE reference_versions SET parse_error=? WHERE id=?", (safe_error,version_id))
        state("reference_versions",version_id,"failed",{"queued","processing"})
        log("job_failed", kind="reference", reference_version_id=version_id, error_type=type(exc).__name__)

def process_task(run_id):
    if request_id_var.get()=="-":
        request_id_var.set(uid("job"))
    run = db.one("SELECT * FROM review_runs WHERE id=?", (run_id,))
    if not run:
        return
    task_id = run["task_id"]
    log("job_received", kind="review", task_id=task_id, run_id=run_id)
    if not state("review_runs",run_id,"parsing",{"queued"}):
        return
    if not state("review_tasks",task_id,"parsing",{"queued"}):
        return
    stage = "parsing"
    try:
        with db.connect() as conn:
            conn.execute("UPDATE review_runs SET started_at=? WHERE id=?", (now(),run_id))
        task = db.one("SELECT t.*, f.original_name FROM review_tasks t JOIN files f ON t.file_id=f.id WHERE t.id=?", (task_id,))
        log("outbound_request_started", target="local_parser_ocr", operation="parse_task", task_id=task_id, run_id=run_id)
        pages = extract(read_blob(task["file_id"]), Path(task["original_name"]).suffix)
        log("outbound_request_finished", target="local_parser_ocr", operation="parse_task", task_id=task_id, run_id=run_id, page_count=len(pages))
        if not pages:
            raise ValueError("EMPTY_DOCUMENT")
        if not any(p["text"].strip() for p in pages) and not any(p["engine"] for p in pages):
            raise ValueError("EMPTY_TEXT")
        used_ocr=sorted({p["version"] for p in pages if p["version"]})
        with db.connect() as conn:
            conn.execute("UPDATE review_runs SET ocr_version=? WHERE id=?",(",".join(used_ocr) if used_ocr else None,run_id))
        save_pages("review_run",run_id,pages)
        stage = "reviewing"
        state("review_runs",run_id,"reviewing",{"parsing"})
        state("review_tasks",task_id,"reviewing",{"parsing"})
        snapshots = json.loads(run["reference_snapshot"])
        ids = [x["version_id"] for x in snapshots]
        chunks = []
        if ids:
            marks = ",".join("?" for _ in ids)
            chunks = db.many(f"SELECT c.*,p.ocr_confidence,rd.category FROM text_chunks c JOIN reference_versions rv ON rv.id=c.reference_version_id JOIN reference_documents rd ON rd.id=rv.reference_id LEFT JOIN document_pages p ON p.owner_type='reference_version' AND p.owner_id=c.reference_version_id AND p.page_no=c.page_no WHERE c.reference_version_id IN ({marks})", ids)
        findings = checks(pages,chunks)
        with db.connect() as conn:
            for finding in findings:
                fid = uid("finding")
                conn.execute("INSERT INTO findings VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (fid,run_id,finding["type"],finding["severity"],finding["verification_state"],finding["confidence"],
                     finding["title"],finding["description"],finding["suggestion"],finding["source_page"],finding["source_text"],
                     json.dumps(finding["source_bbox"]),"unreviewed",now(),now()))
                for ev in finding["evidence"]:
                    conn.execute("INSERT INTO finding_evidence VALUES(?,?,?,?,?,?,?,?)",
                        (uid("evidence"),fid,ev["reference_version_id"],ev["chunk_id"],ev["page_no"],ev["section"],ev["text"],now()))
        with db.connect() as conn:
            conn.execute("UPDATE review_runs SET finished_at=? WHERE id=?", (now(),run_id))
        state("review_runs",run_id,"completed",{"reviewing"})
        state("review_tasks",task_id,"completed",{"reviewing"})
        log("job_finished", kind="review", task_id=task_id, run_id=run_id, finding_count=len(findings))
    except Exception as exc:
        error = str(exc)[:80] if isinstance(exc, ValueError) else type(exc).__name__
        with db.connect() as conn:
            conn.execute("UPDATE review_runs SET error_code=?,error_stage=?,finished_at=? WHERE id=?", (error,stage,now(),run_id))
            conn.execute("UPDATE review_tasks SET error_code=? WHERE id=?", (error,task_id))
        state("review_runs",run_id,"failed",{"queued","parsing","reviewing"})
        state("review_tasks",task_id,"failed",{"queued","parsing","reviewing"})
        log("job_failed", kind="review", task_id=task_id, run_id=run_id, error_type=type(exc).__name__, error_code=error)

@asynccontextmanager
async def lifespan(app):
    global executor
    executor = ThreadPoolExecutor(max_workers=3)
    db.init_db()
    # A process may have died after claiming work. Retain the failure and permit an explicit retry.
    with db.connect() as conn:
        stale = conn.execute("SELECT id,task_id FROM review_runs WHERE status IN ('parsing','reviewing')").fetchall()
        for row in stale:
            conn.execute("UPDATE review_runs SET status='failed',error_code='WORKER_INTERRUPTED',error_stage='recovery',finished_at=? WHERE id=?",(now(),row["id"]))
            conn.execute("UPDATE review_tasks SET status='failed',error_code='WORKER_INTERRUPTED',updated_at=? WHERE id=? AND current_run_id=?",(now(),row["task_id"],row["id"]))
        conn.execute("UPDATE reference_versions SET parse_status='queued' WHERE parse_status='processing'")
    for row in db.many("SELECT id FROM reference_versions WHERE parse_status='queued'"):
        dispatch("reference",row["id"])
    for row in db.many("SELECT id FROM review_runs WHERE status='queued'"):
        dispatch("review",row["id"])
    yield
    executor.shutdown(wait=False)

app = FastAPI(title="Document Review System", lifespan=lifespan)

@app.middleware("http")
async def request_logging(request: Request, call_next):
    rid = request.headers.get("X-Request-ID", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", rid):
        rid = uid("req")
    token = request_id_var.set(rid)
    started = time.monotonic()
    log("http_request_received", method=request.method, path=request.url.path)
    try:
        response = await call_next(request)
    except Exception as exc:
        log("http_request_failed",method=request.method,path=request.url.path,error_type=type(exc).__name__)
        response = JSONResponse(status_code=500, content={"code":"INTERNAL_ERROR","message":"服务内部错误","request_id":rid})
    response.headers["X-Request-ID"] = rid
    log("http_response_sent", method=request.method, path=request.url.path, status_code=response.status_code,
        duration_ms=round((time.monotonic()-started)*1000))
    request_id_var.reset(token)
    return response

@app.exception_handler(Problem)
async def problem_handler(request, exc):
    return JSONResponse(status_code=exc.status, content={"code":exc.code,"message":exc.message,"request_id":request_id_var.get()})

@app.exception_handler(RequestValidationError)
async def validation_handler(request, exc):
    return JSONResponse(status_code=422, content={"code":"INVALID_ARGUMENT","message":"请求参数不正确","request_id":request_id_var.get()})

@app.get("/health")
def health():
    return {"status":"ok"}

@app.get("/ready")
def ready():
    try:
        db.one("SELECT 1 AS ok")
        if not db.FILES.is_dir() or executor._shutdown:
            raise RuntimeError("dependency unavailable")
        return {"status":"ok","database":"ok","files":"ok","worker":"ok"}
    except (sqlite3.Error,RuntimeError):
        return JSONResponse(status_code=503,content={"status":"failed","database":"unavailable"})

def page_args(page, page_size):
    if page < 1 or not 1 <= page_size <= 100:
        fail(422,"INVALID_PAGE","分页参数不正确")
    return (page-1)*page_size

@app.post("/api/v1/reference-documents", status_code=202)
async def upload_reference(file: UploadFile = File(...), title: str = Form(...), category: str = Form(...),
                           version: str = Form(...), scope: str = Form("{}"), effective_at: str = Form(...),
                           expires_at: str = Form(""), reference_id: str = Form(""), who=Depends(actor)):
    require_admin(who)
    if category not in {"standard","knowledge","case"} or not title.strip() or len(title)>200 or not version.strip() or len(version)>80:
        fail(422,"INVALID_REFERENCE","参考资料元数据不正确")
    scope_obj = parse_scope(scope)
    effective = parse_time(effective_at, True)
    expiry = parse_time(expires_at)
    if expiry and expiry <= effective:
        fail(422,"INVALID_TIME","到期时间必须晚于生效时间")
    raw = await file.read(25*1024*1024+1)
    try:
        _,mime = verify_file(file.filename or "",raw)
    except ValueError as exc:
        fail(422,str(exc),"不支持的文件或文件超限")
    if reference_id:
        old = reference_for(reference_id)
        if old["category"] != category:
            fail(422,"CATEGORY_MISMATCH","版本类型与资料主体不一致")
        if db.one("SELECT id FROM reference_versions WHERE reference_id=? AND version=?",(reference_id,version)):
            fail(409,"DUPLICATE_VERSION","版本已存在")
    else:
        reference_id = uid("ref")
    fid = store_blob(raw,file.filename,mime)
    vid = uid("rv")
    try:
        with db.LOCK:
            with db.connect() as conn:
                if not db.one("SELECT id FROM reference_documents WHERE id=?",(reference_id,)):
                    conn.execute("INSERT INTO reference_documents VALUES(?,?,?,?,?,?)",(reference_id,title,category,who[0],now(),now()))
                conn.execute("INSERT INTO reference_versions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (vid,reference_id,version,fid,json.dumps(scope_obj),effective,expiry,1,"queued",None,now(),now()))
                conn.execute("INSERT INTO outbox VALUES(?,?,?,?,?)",(uid("job"),"reference",vid,0,now()))
    except sqlite3.IntegrityError:
        fail(409,"DUPLICATE_VERSION","版本已存在")
    dispatch("reference",vid)
    return {"reference_id":reference_id,"version_id":vid,"status":"queued"}

@app.get("/api/v1/reference-documents")
def list_references(page: int = 1, page_size: int = 20, category: str = "", status: str = "", q: str = "", who=Depends(actor)):
    offset=page_args(page,page_size)
    base=" FROM reference_documents rd JOIN reference_versions rv ON rv.reference_id=rd.id WHERE (?='' OR rd.category=?) AND (?='' OR rv.parse_status=?) AND (?='' OR instr(lower(rd.title),lower(?))>0)"
    args=(category,category,status,status,q,q)
    total=db.one("SELECT COUNT(*) AS n"+base,args)["n"]
    rows=db.many("SELECT rd.id AS reference_id,rd.title,rd.category,rv.id AS version_id,rv.version,rv.parse_status,rv.is_active,rv.effective_at,rv.expires_at,rv.scope"+base+" ORDER BY rv.created_at DESC LIMIT ? OFFSET ?",args+(page_size,offset))
    return {"items":rows,"total":total,"page":page,"page_size":page_size}

@app.get("/api/v1/reference-documents/{reference_id}/versions/{version_id}")
def reference_detail(reference_id: str,version_id: str,who=Depends(actor)):
    row=reference_for(reference_id,version_id)
    row["page_count"]=len(db.many("SELECT id FROM document_pages WHERE owner_type='reference_version' AND owner_id=?",(version_id,)))
    return row

@app.get("/api/v1/reference-documents/{reference_id}/versions/{version_id}/document")
def reference_document(reference_id: str,version_id: str,who=Depends(actor)):
    reference_for(reference_id,version_id)
    rows=db.many("SELECT page_no,width,height,text,ocr_confidence,preview_file_id FROM document_pages WHERE owner_type='reference_version' AND owner_id=? ORDER BY page_no",(version_id,))
    for row in rows:
        row["preview_url"]=f"/api/v1/files/{row['preview_file_id']}" if row["preview_file_id"] else None
        del row["preview_file_id"]
    return {"reference_id":reference_id,"version_id":version_id,"pages":rows}

class ActivePatch(BaseModel):
    is_active: bool

@app.patch("/api/v1/reference-documents/{reference_id}/versions/{version_id}")
def set_reference_active(reference_id: str,version_id: str, body: ActivePatch, who=Depends(actor)):
    require_admin(who)
    row=reference_for(reference_id,version_id)
    log("state_transition_requested",entity_type="reference_active",entity_id=version_id,from_state=bool(row["is_active"]),to_state=body.is_active)
    with db.LOCK:
        with db.connect() as conn:
            if bool(row["is_active"]) != body.is_active:
                conn.execute("UPDATE reference_versions SET is_active=?,updated_at=? WHERE id=?",(int(body.is_active),now(),version_id))
                conn.execute("INSERT INTO audit_events VALUES(?,?,?,?,?,?,?)",(uid("audit"),who[0],"reference_active_changed",version_id,str(bool(row["is_active"])),str(body.is_active),now()))
    log("state_transition_applied",entity_type="reference_active",entity_id=version_id,from_state=bool(row["is_active"]),to_state=body.is_active)
    log("reference_version_active_changed", reference_version_id=version_id, from_state=bool(row["is_active"]), to_state=body.is_active, actor_id=who[0])
    return {"reference_id":reference_id,"version_id":version_id,"is_active":body.is_active}

def select_references(scope_obj, requested):
    at=now()
    rows=db.many("SELECT rv.*,rd.category,f.sha256 FROM reference_versions rv JOIN reference_documents rd ON rv.reference_id=rd.id JOIN files f ON f.id=rv.file_id WHERE rv.parse_status='ready' AND rv.is_active=1")
    matched=[]
    for row in rows:
        if row["effective_at"]>at or (row["expires_at"] and row["expires_at"]<=at):
            continue
        ref_scope=json.loads(row["scope"])
        if any(scope_obj.get(k)!=v for k,v in ref_scope.items() if v):
            continue
        matched.append(row)
    available={r["id"]:r for r in matched}
    if requested is not None:
        if len(set(requested))!=len(requested) or any(x not in available for x in requested):
            fail(422,"INVALID_REFERENCE_SELECTION","所选参考版本不可用或不适用")
        matched=[available[x] for x in requested]
    matched.sort(key=lambda x: {"standard":0,"knowledge":1,"case":2}[x["category"]])
    return [{"version_id":r["id"],"sha256":r["sha256"],"selected_at":at} for r in matched]

@app.post("/api/v1/review-tasks",status_code=202)
async def create_task(file: UploadFile=File(...), scope: str=Form("{}"), reference_version_ids: str=Form(""), who=Depends(actor)):
    if who[1] not in {"admin","reviewer"}:
        fail(403,"FORBIDDEN","无权提交审核")
    scope_obj=parse_scope(scope)
    requested=None
    if reference_version_ids:
        try:
            requested=json.loads(reference_version_ids)
        except ValueError:
            fail(422,"INVALID_REFERENCE_SELECTION","reference_version_ids 必须是 JSON 数组")
        if not isinstance(requested,list) or any(not isinstance(x,str) for x in requested):
            fail(422,"INVALID_REFERENCE_SELECTION","reference_version_ids 必须是字符串数组")
    raw=await file.read(25*1024*1024+1)
    try:
        _,mime=verify_file(file.filename or "",raw)
    except ValueError as exc:
        fail(422,str(exc),"不支持的文件或文件超限")
    snapshot=select_references(scope_obj,requested)
    fid=store_blob(raw,file.filename,mime)
    tid,rid=uid("task"),uid("run")
    with db.LOCK:
        with db.connect() as conn:
            conn.execute("INSERT INTO review_tasks VALUES(?,?,?,?,?,?,?,?,?)",(tid,fid,who[0],json.dumps(scope_obj),"queued",rid,None,now(),now()))
            conn.execute("INSERT INTO review_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid,tid,1,"queued",None,None,None,"1.0",None,json.dumps(snapshot),None,None,now()))
            conn.execute("INSERT INTO outbox VALUES(?,?,?,?,?)",(uid("job"),"review",rid,0,now()))
    dispatch("review",rid)
    return {"task_id":tid,"status":"queued","current_run_id":rid}

@app.get("/api/v1/review-tasks")
def list_tasks(page: int=1,page_size: int=20,status: str="",q: str="",who=Depends(actor)):
    offset=page_args(page,page_size)
    base=" FROM review_tasks t JOIN files f ON t.file_id=f.id WHERE 1=1"
    args=[]
    if who[1]!="admin":
        base+=" AND (t.submitted_by=? OR EXISTS(SELECT 1 FROM task_access a WHERE a.task_id=t.id AND a.user_id=?))"; args.extend([who[0],who[0]])
    base+=" AND (?='' OR t.status=?) AND (?='' OR instr(lower(f.original_name),lower(?))>0)"
    args.extend([status,status,q,q])
    total=db.one("SELECT COUNT(*) AS n"+base,args)["n"]
    rows=db.many("SELECT t.id AS task_id,t.status,t.current_run_id,t.created_at,t.submitted_by,t.error_code,f.original_name AS file_name,CASE WHEN t.status='completed' THEN (SELECT COUNT(*) FROM findings WHERE run_id=t.current_run_id) ELSE 0 END AS finding_count"+base+" ORDER BY t.created_at DESC LIMIT ? OFFSET ?",args+[page_size,offset])
    return {"items":rows,"total":total,"page":page,"page_size":page_size}

@app.get("/api/v1/review-tasks/{task_id}")
def task_detail(task_id: str,who=Depends(actor)):
    task=task_for(task_id,who)
    run=db.one("SELECT * FROM review_runs WHERE id=?",(task["current_run_id"],))
    task["stage"]=run["error_stage"] if task["status"]=="failed" else task["status"]
    task["finding_count"]=db.one("SELECT COUNT(*) AS n FROM findings WHERE run_id=?",(run["id"],))["n"] if task["status"]=="completed" else 0
    supported=db.one("SELECT COUNT(*) AS n FROM findings WHERE run_id=? AND verification_state='supported'",(run["id"],))["n"]
    pending=db.one("SELECT COUNT(*) AS n FROM findings WHERE run_id=? AND verification_state='needs_review'",(run["id"],))["n"]
    task["review_summary"]="failed" if task["status"]=="failed" else "in_progress" if task["status"]!="completed" else "confirmed_issues" if supported else "needs_review" if pending else "no_confirmed_issues"
    task["reference_snapshot"]=json.loads(run["reference_snapshot"])
    return task

class ShareRequest(BaseModel):
    user_id: str

@app.post("/api/v1/review-tasks/{task_id}/share")
def share_task(task_id: str, body: ShareRequest, who=Depends(actor)):
    task_for(task_id,who,edit=True)
    if not db.one("SELECT id FROM users WHERE id=? AND status='active'",(body.user_id,)):
        fail(422,"INVALID_USER","目标用户不存在")
    with db.connect() as conn:
        conn.execute("INSERT OR IGNORE INTO task_access VALUES(?,?,?)",(task_id,body.user_id,now()))
        conn.execute("INSERT INTO audit_events VALUES(?,?,?,?,?,?,?)",(uid("audit"),who[0],"task_shared",task_id,None,body.user_id,now()))
    return {"task_id":task_id,"user_id":body.user_id,"access":"read"}

@app.get("/api/v1/review-tasks/{task_id}/document")
def task_document(task_id: str,run_id: str="",who=Depends(actor)):
    task=task_for(task_id,who)
    run_id=run_id or task["current_run_id"]
    if not db.one("SELECT id FROM review_runs WHERE id=? AND task_id=?",(run_id,task_id)):
        fail(404,"NOT_FOUND","运行不存在")
    rows=db.many("SELECT page_no,width,height,text,ocr_confidence,preview_file_id FROM document_pages WHERE owner_type='review_run' AND owner_id=? ORDER BY page_no",(run_id,))
    for row in rows:
        row["preview_url"]=(f"/api/v1/files/{row['preview_file_id']}") if row["preview_file_id"] else None
        del row["preview_file_id"]
    return {"task_id":task_id,"pages":rows}

@app.get("/api/v1/files/{file_id}")
def file_content(file_id: str,who=Depends(actor)):
    file=db.one("SELECT * FROM files WHERE id=?",(file_id,))
    if not file:
        fail(404,"NOT_FOUND","文件不存在")
    links=db.many("SELECT owner_type,owner_id FROM document_pages WHERE preview_file_id=?",(file_id,))
    task_links=db.many("SELECT id FROM review_tasks WHERE file_id=?",(file_id,))
    for link in links:
        if link["owner_type"]=="review_run":
            linked_run=db.one("SELECT task_id FROM review_runs WHERE id=?",(link["owner_id"],))
            if linked_run:
                task_links.append({"id":linked_run["task_id"]})
    reference_link=db.one("SELECT id FROM reference_versions WHERE file_id=?",(file_id,))
    preview_reference=any(x["owner_type"]=="reference_version" for x in links)
    allowed=who[1]=="admin" or bool(reference_link) or preview_reference or any(can_read_task(db.one("SELECT * FROM review_tasks WHERE id=?",(x["id"],)),who) for x in task_links)
    if not allowed:
        fail(404,"NOT_FOUND","文件不存在")
    return FileResponse(db.FILES/file["object_key"],media_type=file["mime_type"],headers={"Cache-Control":"no-store"})

@app.get("/api/v1/review-tasks/{task_id}/findings")
def list_findings(task_id: str,run_id: str="",page: int=1,page_size: int=20,severity: str="",type: str="",decision: str="",who=Depends(actor)):
    offset=page_args(page,page_size)
    task=task_for(task_id,who)
    run_id=run_id or task["current_run_id"]
    run=db.one("SELECT id,status FROM review_runs WHERE id=? AND task_id=?",(run_id,task_id))
    if not run:
        fail(404,"NOT_FOUND","运行不存在")
    if run["status"]!="completed":
        return {"items":[],"total":0,"page":page,"page_size":page_size}
    rows=db.many("SELECT * FROM findings WHERE run_id=? ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,created_at",(run_id,))
    rows=[r for r in rows if (not severity or r["severity"]==severity) and (not type or r["type"]==type) and (not decision or r["decision"]==decision)]
    total=len(rows)
    items=[]
    for row in rows[offset:offset+page_size]:
        evidence=db.many("SELECT reference_version_id,chunk_id,page_no AS page,section,quote_text AS text FROM finding_evidence WHERE finding_id=?",(row["id"],))
        items.append({"id":row["id"],"type":row["type"],"severity":row["severity"],"verification_state":row["verification_state"],
            "confidence":row["confidence"],"title":row["title"],"description":row["description"],"suggestion":row["suggestion"],
            "source":{"page":row["source_page"],"text":row["source_text"],"bbox":json.loads(row["source_bbox"] or "null")},
            "evidence":evidence,"decision":row["decision"]})
    return {"items":items,"total":total,"page":page,"page_size":page_size}

class FindingPatch(BaseModel):
    decision: str
    comment: str=""

@app.patch("/api/v1/findings/{finding_id}")
def update_finding(finding_id: str,body: FindingPatch,who=Depends(actor)):
    if who[1] not in {"admin","reviewer"}:
        fail(403,"FORBIDDEN","无权处理意见")
    if body.decision not in {"confirmed","false_positive","resolved"} or len(body.comment)>1000:
        fail(422,"INVALID_DECISION","处理结果或备注不正确")
    row=db.one("SELECT r.task_id FROM findings f JOIN review_runs r ON r.id=f.run_id WHERE f.id=?",(finding_id,))
    if not row:
        fail(404,"NOT_FOUND","意见不存在")
    task_for(row["task_id"],who,edit=True)
    with db.connect() as conn:
        old=conn.execute("SELECT decision FROM findings WHERE id=?",(finding_id,)).fetchone()["decision"]
        log("state_transition_requested",entity_type="finding_decision",entity_id=finding_id,from_state=old,to_state=body.decision)
        conn.execute("UPDATE findings SET decision=?,updated_at=? WHERE id=?",(body.decision,now(),finding_id))
        conn.execute("INSERT INTO finding_actions VALUES(?,?,?,?,?,?)",(uid("action"),finding_id,who[0],body.decision,body.comment,now()))
        conn.execute("INSERT INTO audit_events VALUES(?,?,?,?,?,?,?)",(uid("audit"),who[0],"finding_decision_changed",finding_id,None,body.decision,now()))
    log("state_transition_applied",entity_type="finding_decision",entity_id=finding_id,from_state=old,to_state=body.decision)
    log("finding_action_recorded",finding_id=finding_id,actor_id=who[0],decision=body.decision)
    return {"finding_id":finding_id,"decision":body.decision,"updated_at":now()}

@app.get("/api/v1/findings/{finding_id}/actions")
def finding_actions(finding_id: str,who=Depends(actor)):
    row=db.one("SELECT r.task_id FROM findings f JOIN review_runs r ON r.id=f.run_id WHERE f.id=?",(finding_id,))
    if not row:
        fail(404,"NOT_FOUND","意见不存在")
    task_for(row["task_id"],who)
    rows=db.many("SELECT id,actor_id,decision,comment,created_at FROM finding_actions WHERE finding_id=? ORDER BY created_at",(finding_id,))
    return {"items":rows,"total":len(rows),"page":1,"page_size":len(rows)}

@app.post("/api/v1/review-tasks/{task_id}/retry",status_code=202)
def retry_task(task_id: str,who=Depends(actor)):
    if who[1] not in {"admin","reviewer"}:
        fail(403,"FORBIDDEN","无权重试")
    task_for(task_id,who,edit=True)
    with db.LOCK:
        with db.connect() as conn:
            row=conn.execute("SELECT status,current_run_id FROM review_tasks WHERE id=?",(task_id,)).fetchone()
            if row["status"]!="failed":
                fail(409,"INVALID_STATE","仅失败任务可重试")
            prior=conn.execute("SELECT reference_snapshot,attempt_no FROM review_runs WHERE id=?",(row["current_run_id"],)).fetchone()
            rid=uid("run")
            log("state_transition_requested",entity_type="review_tasks",entity_id=task_id,from_state="failed",to_state="queued")
            conn.execute("INSERT INTO review_runs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid,task_id,prior["attempt_no"]+1,"queued",None,None,None,"1.0",None,prior["reference_snapshot"],None,None,now()))
            conn.execute("UPDATE review_tasks SET status='queued',current_run_id=?,error_code=NULL,updated_at=? WHERE id=? AND status='failed'",(rid,now(),task_id))
            conn.execute("INSERT INTO outbox VALUES(?,?,?,?,?)",(uid("job"),"review",rid,0,now()))
    log("state_transition_applied",entity_type="review_tasks",entity_id=task_id,from_state="failed",to_state="queued")
    dispatch("review",rid)
    return {"run_id":rid,"status":"queued"}

@app.get("/api/v1/review-tasks/{task_id}/runs")
def list_runs(task_id: str,page: int=1,page_size: int=20,who=Depends(actor)):
    offset=page_args(page,page_size)
    task_for(task_id,who)
    total=db.one("SELECT COUNT(*) AS n FROM review_runs WHERE task_id=?",(task_id,))["n"]
    rows=db.many("SELECT * FROM review_runs WHERE task_id=? ORDER BY attempt_no DESC LIMIT ? OFFSET ?",(task_id,page_size,offset))
    for row in rows:
        row["reference_snapshot"]=json.loads(row["reference_snapshot"])
    return {"items":rows,"total":total,"page":page,"page_size":page_size}

app.mount("/",StaticFiles(directory=ROOT/"web",html=True),name="web")

