"""SQLite persistence for the local deployment. All state is under this project."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
FILES = DATA / "files"
DATABASE = DATA / "review.sqlite3"
LOCK = RLock()

SCHEMA = """
PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, name TEXT, role TEXT, status TEXT DEFAULT 'active');
CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY, object_key TEXT UNIQUE, sha256 TEXT, mime_type TEXT, size_bytes INTEGER, original_name TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS reference_documents(id TEXT PRIMARY KEY, title TEXT, category TEXT, owner_id TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS reference_versions(id TEXT PRIMARY KEY, reference_id TEXT REFERENCES reference_documents(id), version TEXT, file_id TEXT REFERENCES files(id), scope TEXT, effective_at TEXT, expires_at TEXT, is_active INTEGER DEFAULT 1, parse_status TEXT, parse_error TEXT, created_at TEXT, updated_at TEXT, UNIQUE(reference_id,version));
CREATE TABLE IF NOT EXISTS document_pages(id TEXT PRIMARY KEY, owner_type TEXT, owner_id TEXT, page_no INTEGER, width REAL, height REAL, text TEXT, ocr_confidence REAL, preview_file_id TEXT, ocr_engine TEXT, ocr_version TEXT, bbox TEXT, created_at TEXT, UNIQUE(owner_type,owner_id,page_no));
CREATE TABLE IF NOT EXISTS text_chunks(id TEXT PRIMARY KEY, reference_version_id TEXT REFERENCES reference_versions(id), page_no INTEGER, section TEXT, text TEXT, bbox TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS review_tasks(id TEXT PRIMARY KEY, file_id TEXT REFERENCES files(id), submitted_by TEXT REFERENCES users(id), scope TEXT, status TEXT, current_run_id TEXT, error_code TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS task_access(task_id TEXT REFERENCES review_tasks(id), user_id TEXT REFERENCES users(id), created_at TEXT, PRIMARY KEY(task_id,user_id));
CREATE TABLE IF NOT EXISTS review_runs(id TEXT PRIMARY KEY, task_id TEXT REFERENCES review_tasks(id), attempt_no INTEGER, status TEXT, started_at TEXT, finished_at TEXT, ocr_version TEXT, rule_version TEXT, model_version TEXT, reference_snapshot TEXT, error_code TEXT, error_stage TEXT, created_at TEXT, UNIQUE(task_id,attempt_no));
CREATE TABLE IF NOT EXISTS findings(id TEXT PRIMARY KEY, run_id TEXT REFERENCES review_runs(id), type TEXT, severity TEXT, verification_state TEXT, confidence REAL, title TEXT, description TEXT, suggestion TEXT, source_page INTEGER, source_text TEXT, source_bbox TEXT, decision TEXT DEFAULT 'unreviewed', created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS finding_evidence(id TEXT PRIMARY KEY, finding_id TEXT REFERENCES findings(id), reference_version_id TEXT, chunk_id TEXT, page_no INTEGER, section TEXT, quote_text TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS finding_actions(id TEXT PRIMARY KEY, finding_id TEXT REFERENCES findings(id), actor_id TEXT REFERENCES users(id), decision TEXT, comment TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS audit_events(id TEXT PRIMARY KEY, actor_id TEXT, event TEXT, entity_id TEXT, old_value TEXT, new_value TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY, kind TEXT, target_id TEXT, delivered INTEGER DEFAULT 0, created_at TEXT);
CREATE INDEX IF NOT EXISTS idx_tasks_user_time ON review_tasks(submitted_by,created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_task ON review_runs(task_id,attempt_no);
CREATE INDEX IF NOT EXISTS idx_findings_run ON findings(run_id,severity);
CREATE INDEX IF NOT EXISTS idx_chunks_ref ON text_chunks(reference_version_id);
"""

def init_db():
    FILES.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.executescript(SCHEMA)
        for user, role in (("admin", "admin"), ("reviewer", "reviewer"), ("reviewer_b", "reviewer"), ("viewer", "viewer")):
            db.execute("INSERT OR IGNORE INTO users(id,name,role) VALUES(?,?,?)", (user,user,role))

@contextmanager
def connect():
    DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATABASE, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=30000")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def one(sql, args=()):
    with connect() as db:
        row=db.execute(sql,args).fetchone()
        return dict(row) if row else None

def many(sql, args=()):
    with connect() as db:
        return [dict(r) for r in db.execute(sql,args).fetchall()]

