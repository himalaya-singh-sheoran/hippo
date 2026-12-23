#!/usr/bin/env python3
"""Job-hunt MCP server over stdio: resume, profile, search, matches, tracker.

Deliverable 3 of the build plan, kept local:

- the profile and the resume skills sit in ``data/hippo.db`` and are protected
  with Windows DPAPI, so another Windows account cannot read them;
- ``job_search_start`` only queues a ``job_matching`` background job, so the
  voice turn stays short and Hippo can say "I've started it";
- ``job_search_run`` is the worker body. It reads several public job boards and
  board searches, keeps individual postings, drops duplicates, filters by
  keyword fit, place and recency, then writes a ranked list;
- every search also writes an Excel workbook with all postings, so the user can
  open the full list;
- ``job_matches_list`` reads the cached list, so an offline search can still
  offer the last known matches;
- ``job_status_set`` moves one posting through found / shortlisted / applied /
  rejected. Setting "applied" records what the user did; this server cannot
  submit an application, post, sign in or fill a form anywhere.

Only JSON-RPC replies go to stdout; stdout is the MCP channel.
"""

from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from orchestrator import model_manager  # noqa: E402
from orchestrator import preferences  # noqa: E402
from orchestrator.background_jobs import BackgroundJob, JobStore  # noqa: E402
from orchestrator import ext_store  # noqa: E402

CONFIG_PATH = ROOT / "configs" / "hippo.yaml"
MAX_RESULTS_DEFAULT = 200
MAX_SPOKEN_MATCHES = 5
STATUSES = ("found", "shortlisted", "applied", "rejected")
JOB_TYPE = "job_matching"
# Career feeds that publish no posting date. Google Careers cards omit the
# date, so these postings are kept and shown without an age.
UNDATED_SOURCES = ("google",)
DEFAULT_PORTALS = [
    "jsearch",
    "amazon",
    "microsoft",
    "google",
    "workday",
    "jobspy",
    "jobiba",
    "aidevboard",
    "adzuna",
    "shine",
    "greenhouse",
    "lever",
    "ashby",
    "remoteok",
    "remotive",
    "jobicy",
    "himalayas",
    "weworkremotely",
    "jobspresso",
    "web_leads",
]
WORKBOOK_NAME = "hippo-jobs.xlsx"

logger = logging.getLogger("hippo.job_hunt")


class JobHuntError(Exception):
    """A refusal the user can hear as one short sentence."""


# ---------------------------------------------------------------------------
# Settings from configs/hippo.yaml (read on every call, so an edit applies)
# ---------------------------------------------------------------------------

def _settings() -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "resume_path": "",
        "excel_path": str(ROOT / "data" / "jobs" / WORKBOOK_NAME),
        "portals": list(DEFAULT_PORTALS),
        "per_portal_limit": 60,
        "max_results": MAX_RESULTS_DEFAULT,
        "max_age_days": 30,
        "remote_ok": True,
        "jsearch_api_key": "",
        "jsearch_country": "in",
        # Boards read through the python-jobspy library (optional package).
        "jobspy_sites": ["naukri", "indeed", "glassdoor"],
        # Amazon's public feed filters by country code (IND = India).
        "amazon_country": "IND",
        # Workday career sites; empty uses the built-in list in job_portals.
        "workday_companies": [],
        "require_posted_date": True,
        "adzuna_app_id": "",
        "adzuna_app_key": "",
        "adzuna_country": "in",
        # Only postings open to people in India pass the place check.
        "india_only": True,
        # Company career-board tokens (greenhouse/lever/ashby lists).
        "companies": {},
        # Folder for approved application drafts; empty means an "applications"
        # folder next to the Excel sheet.
        "applications_path": "",
        # Local llama.cpp model scores the top keyword matches (Phase 7 step 4).
        "llm_scoring": True,
        "llm_top_n": 20,
        "llm_base_url": "http://127.0.0.1:8080/v1",
        "llm_model": "local-qwen35-4b",
        "llm_timeout_seconds": 20,
        "llm_budget_seconds": 120,
    }
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        config = {}
    section = ((config.get("tools") or {}).get("job_hunt") or {}) if isinstance(config, dict) else {}
    if not isinstance(section, dict):
        section = {}
    for key in defaults:
        if key in section and section[key] not in (None, ""):
            defaults[key] = section[key]
    if ext_store.get_env("JSEARCH_API_KEY", "").strip():
        defaults["jsearch_api_key"] = ext_store.get_env("JSEARCH_API_KEY").strip()
    if ext_store.get_env("JOB_RESUME", "").strip():
        defaults["resume_path"] = ext_store.get_env("JOB_RESUME").strip()
    if ext_store.get_env("JOB_EXCEL", "").strip():
        defaults["excel_path"] = ext_store.get_env("JOB_EXCEL").strip()
    if ext_store.get_env("JOB_LLM_SCORING", "").strip().lower() in {"0", "false", "no", "off"}:
        defaults["llm_scoring"] = False
    if ext_store.get_env("JOB_LLM_URL", "").strip():
        defaults["llm_base_url"] = ext_store.get_env("JOB_LLM_URL").strip()
    return defaults


def _db_path() -> Path:
    return ext_store.resolve(("JOB_HUNT_DB", "JOBS_DB"))


DB_PATH = _db_path()


# ---------------------------------------------------------------------------
# Local storage
# ---------------------------------------------------------------------------

class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi(data: bytes, *, protect: bool) -> bytes | None:
    """Protect or unprotect bytes for this Windows account, or return None."""
    if os.name != "nt":
        return None
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
    except (AttributeError, OSError):
        return None
    entropy = b"hippo-job-profile"
    buffer_in = ctypes.create_string_buffer(data)
    buffer_entropy = ctypes.create_string_buffer(entropy)
    blob_in = _DataBlob(len(data), ctypes.cast(buffer_in, ctypes.POINTER(ctypes.c_char)))
    blob_entropy = _DataBlob(
        len(entropy), ctypes.cast(buffer_entropy, ctypes.POINTER(ctypes.c_char))
    )
    blob_out = _DataBlob()
    call = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    try:
        # Both calls take the same shape: data in, description, entropy,
        # reserved, prompt, flags, data out. Unprotect ignores the description.
        worked = call(
            ctypes.byref(blob_in),
            None,
            ctypes.byref(blob_entropy),
            None,
            None,
            0,
            ctypes.byref(blob_out),
        )
        if not worked:
            return None
        return ctypes.string_at(blob_out.pbData, int(blob_out.cbData))
    except (AttributeError, OSError, ValueError):
        return None
    finally:
        if blob_out.pbData:
            kernel32.LocalFree(blob_out.pbData)


def _seal(text: str) -> str:
    raw = text.encode("utf-8")
    sealed = _dpapi(raw, protect=True)
    if sealed is None:
        return "plain:" + base64.b64encode(raw).decode("ascii")
    return "dpapi:" + base64.b64encode(sealed).decode("ascii")


def _unseal(stored: str) -> str:
    scheme, _, payload = str(stored or "").partition(":")
    try:
        raw = base64.b64decode(payload)
    except (ValueError, TypeError) as exc:
        raise JobHuntError("I couldn't read your saved profile.") from exc
    if scheme == "dpapi":
        opened = _dpapi(raw, protect=False)
        if opened is None:
            raise JobHuntError("I couldn't open your saved profile on this account.")
        raw = opened
    return raw.decode("utf-8", errors="replace")


_tables_ready = False


def _connect() -> sqlite3.Connection:
    global _tables_ready
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=15.0)
    db.row_factory = sqlite3.Row
    if not _tables_ready:
        _create_tables(db)
        _tables_ready = True
    return db


def _create_tables(db: sqlite3.Connection) -> None:
    with db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS job_profile (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS job_postings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                search_id TEXT NOT NULL,
                rank INTEGER NOT NULL,
                source TEXT NOT NULL,
                title TEXT NOT NULL,
                company TEXT,
                location TEXT,
                url TEXT NOT NULL,
                posted_at TEXT,
                age_days INTEGER,
                fit_score REAL NOT NULL DEFAULT 0,
                why TEXT,
                ai_score REAL,
                ai_why TEXT,
                description TEXT,
                salary TEXT,
                remote INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'found',
                draft_message TEXT,
                notes TEXT,
                found_at TEXT NOT NULL,
                last_contacted TEXT
            )
            """
        )
        columns = {str(row["name"]) for row in db.execute("PRAGMA table_info(job_postings)")}
        if "ai_score" not in columns:
            db.execute("ALTER TABLE job_postings ADD COLUMN ai_score REAL")
        if "ai_why" not in columns:
            db.execute("ALTER TABLE job_postings ADD COLUMN ai_why TEXT")
        if "draft_message" not in columns:
            db.execute("ALTER TABLE job_postings ADD COLUMN draft_message TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS job_postings_search ON job_postings(search_id, rank)")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS job_postings_url ON job_postings(url)")


def ensure_tables() -> None:
    _connect().close()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Profile and resume
# ---------------------------------------------------------------------------

def _words(value: Any) -> list[str]:
    """Accept a list or a comma-separated string, and keep each item short."""
    if value is None:
        return []
    items = value if isinstance(value, list) else re.split(r"[,;]", str(value))
    cleaned: list[str] = []
    for item in items:
        text = " ".join(str(item).split())[:60]
        if text and text.lower() not in {seen.lower() for seen in cleaned}:
            cleaned.append(text)
    return cleaned[:40]


EMPTY_PROFILE: dict[str, Any] = {
    "roles": [],
    "locations": [],
    "must_have": [],
    "nice_to_have": [],
    "skills": [],
    "exclude": [],
    "seniority": "",
    "experience_years": 0,
    "notes": "",
    "remote_ok": True,
    "max_age_days": 30,
}


def load_profile() -> dict[str, Any]:
    with _connect() as db:
        row = db.execute("SELECT payload FROM job_profile WHERE id = 1").fetchone()
    if row is None:
        return dict(EMPTY_PROFILE)
    try:
        loaded = json.loads(_unseal(row["payload"]))
    except (TypeError, ValueError):
        return dict(EMPTY_PROFILE)
    profile = dict(EMPTY_PROFILE)
    if isinstance(loaded, dict):
        for key in profile:
            value = loaded.get(key)
            if isinstance(value, list):
                profile[key] = [str(item) for item in value][:40]
            elif isinstance(value, str):
                profile[key] = value[:400]
            elif isinstance(value, bool):
                profile[key] = value
            elif isinstance(value, int):
                profile[key] = value
    return profile


def _save_profile(profile: dict[str, Any]) -> None:
    payload = _seal(json.dumps(profile, ensure_ascii=False))
    with _connect() as db:
        db.execute(
            "INSERT INTO job_profile (id, payload, updated_at) VALUES (1, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at",
            (payload, _utc_now()),
        )


def _profile_line(profile: dict[str, Any]) -> str:
    if not any(profile.values()):
        return "I don't have your job profile yet."
    roles = ", ".join(profile["roles"]) or "any role"
    places = ", ".join(profile["locations"]) or "any place"
    text = f"Your job profile has {roles}, in {places}"
    if profile["must_have"]:
        text += f". Must have: {', '.join(profile['must_have'])}"
    if profile["skills"]:
        text += f". Resume skills: {', '.join(profile['skills'][:8])}"
    if profile["seniority"]:
        text += f". Level: {profile['seniority']}"
    if profile.get("experience_years"):
        text += f". About {profile['experience_years']} years of experience"
    text += f". Only jobs up to {profile['max_age_days']} days old"
    return _one_line(text, 500) + "."


def save_profile(args: dict[str, Any]) -> str:
    current = load_profile()
    updated = dict(current)
    updated["roles"] = _words(args.get("roles")) or current["roles"]
    updated["locations"] = _words(args.get("locations")) or current["locations"]
    updated["must_have"] = _words(args.get("must_have")) or current["must_have"]
    updated["nice_to_have"] = _words(args.get("nice_to_have")) or current["nice_to_have"]
    updated["skills"] = _words(args.get("skills")) or current["skills"]
    updated["exclude"] = _words(args.get("exclude")) or current["exclude"]
    updated["seniority"] = _one_line(args.get("seniority") or current["seniority"], 60)
    updated["notes"] = _one_line(args.get("notes") or current["notes"], 400)
    if isinstance(args.get("remote_ok"), bool):
        updated["remote_ok"] = args["remote_ok"]
    try:
        age = int(args.get("max_age_days") or current["max_age_days"])
        updated["max_age_days"] = max(1, min(age, 365))
    except (TypeError, ValueError):
        pass
    if args.get("experience_years") not in (None, ""):
        try:
            updated["experience_years"] = max(0, min(int(args["experience_years"]), 50))
        except (TypeError, ValueError):
            pass
    if not any(updated[key] for key in ("roles", "must_have", "skills")):
        raise JobHuntError("Tell me the roles or keywords you want, and I'll save them.")
    _save_profile(updated)
    logger.info("Job profile saved (%d must-have keywords)", len(updated["must_have"]))
    return "Saved your job profile. " + _profile_line(updated)


def read_profile(args: dict[str, Any]) -> str:
    return _profile_line(load_profile())


# A short vocabulary keeps the resume scan from turning random words into
# skills. Anything else the user says goes in must_have or nice_to_have.
SKILL_WORDS = (
    "python", "sql", "excel", "power bi", "tableau", "looker", "qlik", "r", "sas", "spss",
    "machine learning", "deep learning", "nlp", "natural language processing",
    "computer vision", "llm", "llms", "generative ai", "genai", "agentic ai", "langgraph",
    "langchain", "mcp", "rag", "prompt engineering", "conversational ai",
    "named entity recognition", "pandas", "numpy", "scikit-learn",
    "tensorflow", "pytorch", "keras", "xgboost", "spark", "pyspark", "hadoop", "hive",
    "airflow", "kafka", "dbt", "snowflake", "redshift", "bigquery", "etl", "data warehouse",
    "data pipeline", "dataflow", "iceberg", "polars", "nifi", "statistics",
    "a/b testing", "hypothesis testing", "regression",
    "data visualization", "dashboard", "reporting", "data cleaning", "data modeling",
    "aws", "azure", "gcp", "docker", "kubernetes", "terraform", "git", "linux", "ci/cd",
    "jenkins", "mlops", "mlflow", "rest api", "microservices", "spring boot", "java",
    "javascript", "typescript", "react", "node.js", "django", "flask", "fastapi", "html", "css",
    "mongodb", "nosql", "elasticsearch", "postgresql", "mssql", "mysql", "oracle", "redis",
    "rabbitmq", "playwright", "distributed systems", "system design", "data structures",
    "agile", "scrum", "jira", "stakeholder", "communication", "leadership", "product",
    "analytics", "forecasting", "time series", "optimization", "segmentation", "crm",
    "salesforce", "sap", "erp", "accounting", "finance", "marketing", "seo", "content",
    "figma", "photoshop", "cad", "autocad", "matlab", "simulink", "verilog", "embedded",
    "c", "c++", "c#", ".net", "go", "rust", "php", "ruby", "swift", "kotlin", "android",
    "ios", "flutter", "selenium", "pytest", "unit testing", "cybersecurity", "networking",
)

# Soft and generic words appear in almost every posting, so they never decide
# the must-have list and never count as a strong title skill.
GENERIC_SKILLS = {
    "communication", "leadership", "stakeholder", "product", "content", "seo",
    "networking", "reporting", "optimization", "agile", "scrum", "jira",
    "marketing", "finance", "accounting", "crm", "sap", "erp",
}

DATA_ENGINEERING_SKILLS = {
    "spark", "pyspark", "airflow", "kafka", "gcp", "aws", "azure", "etl",
    "data warehouse", "data pipeline", "dbt", "snowflake", "bigquery", "redshift",
    "hadoop", "hive", "dataflow", "iceberg", "polars", "nifi", "pandas", "distributed systems",
}
AI_SKILLS = {
    "machine learning", "deep learning", "nlp", "natural language processing", "llm", "llms",
    "generative ai", "genai", "agentic ai", "langgraph", "langchain", "mcp", "rag",
    "prompt engineering", "conversational ai", "named entity recognition", "pytorch",
    "tensorflow", "keras", "mlops", "mlflow", "scikit-learn", "computer vision",
}
BACKEND_SKILLS = {
    "fastapi", "spring boot", "microservices", "java", "rest api", "kafka", ".net",
    "node.js", "django", "flask", "docker", "kubernetes", "redis", "rabbitmq",
}

TITLE_RE = re.compile(
    r"(?i)\b((?:senior|staff|principal|lead|associate|junior)?\s*"
    r"(?:software|machine learning|data|ai|artificial intelligence|backend|back-end|"
    r"platform|cloud|devops|full[ -]?stack|front[ -]?end)\s+"
    r"(?:engineer|developer|scientist|analyst|architect))\b"
)
SENIORITY_PREFIX = re.compile(r"^(?:senior|staff|principal|lead|associate|junior)\s+", re.I)


def resume_skills(text: str) -> list[str]:
    """Find skills in the resume, most frequent first."""
    lowered = str(text or "").lower()
    scored: list[tuple[int, int, str]] = []
    for index, skill in enumerate(SKILL_WORDS):
        pattern = r"(?<![a-z0-9])" + re.escape(skill) + r"(?![a-z0-9+#])"
        count = len(re.findall(pattern, lowered))
        if count:
            scored.append((-count, index, skill))
    scored.sort()
    return [
        skill for _, _, skill in scored
        if skill not in GENERIC_SKILLS
    ][:30]


def _base_role(title: str) -> str:
    cleaned = " ".join(str(title or "").split()).lower()
    cleaned = SENIORITY_PREFIX.sub("", cleaned)
    return cleaned.strip()


def infer_roles(text: str, skills: list[str] | None = None) -> list[str]:
    """Work out the job titles to search from the resume text and its skills."""
    raw = str(text or "")
    skill_list = list(skills if skills is not None else resume_skills(raw))
    skill_set = set(skill_list)
    roles: list[str] = []

    def add(role: str) -> None:
        cleaned = _base_role(role)
        if cleaned and cleaned not in roles:
            roles.append(cleaned)

    for match in TITLE_RE.finditer(raw):
        add(match.group(1))
    if len(skill_set & DATA_ENGINEERING_SKILLS) >= 2:
        add("data engineer")
    if len(skill_set & AI_SKILLS) >= 2:
        add("machine learning engineer")
        add("ai engineer")
    if len(skill_set & BACKEND_SKILLS) >= 2:
        add("backend engineer")
    if "python" in skill_set or "java" in skill_set:
        add("software engineer")
    return roles[:6]


def infer_years(text: str) -> int:
    """Read a whole number of years of experience from the resume."""
    lowered = str(text or "").lower()
    match = re.search(
        r"(\d{1,2})\s*\+?\s*(?:to\s*\d{1,2}\s*)?years?\s+(?:of\s+)?"
        r"(?:professional\s+|relevant\s+|full[- ]time\s+)?experience",
        lowered,
    )
    if not match:
        match = re.search(r"(\d{1,2})\s*\+?\s*years?\s+(?:experience|in\s)", lowered)
    return int(match.group(1)) if match else 0


def _resume_file(path_text: str) -> Path:
    raw = os.path.expandvars(os.path.expanduser(str(path_text or "").strip()))
    if not raw:
        raise JobHuntError("I don't know where your resume is. Tell me the file path.")
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT / path
    if not path.is_file():
        raise JobHuntError("I couldn't find a resume at that path.")
    return path


def read_resume_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - dependency is pinned
            raise JobHuntError("I can't read PDF resumes yet.") from exc
        try:
            reader = PdfReader(str(path))
            pages = [page.extract_text() or "" for page in reader.pages[:10]]
        except Exception as exc:
            raise JobHuntError("I couldn't read that PDF.") from exc
        return "\n".join(pages)
    if suffix in {".docx", ".doc"}:
        try:
            import docx
        except ImportError as exc:  # pragma: no cover - dependency is pinned
            raise JobHuntError("I can't read Word resumes yet.") from exc
        try:
            document = docx.Document(str(path))
        except Exception as exc:
            raise JobHuntError("I couldn't read that Word file.") from exc
        return "\n".join(paragraph.text for paragraph in document.paragraphs)
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise JobHuntError("I couldn't read that resume file.") from exc


def load_resume(args: dict[str, Any]) -> str:
    """Read the resume, keep its skills, and confirm by voice."""
    given = str(args.get("path") or "").strip()
    path_text = given or str(_settings().get("resume_path") or "")
    path = _resume_file(path_text)
    text = read_resume_text(path)
    if len(_one_line(text)) < 40:
        raise JobHuntError("That resume had almost no readable text.")
    skills = resume_skills(text)
    if not skills:
        raise JobHuntError("I read the resume, but I found no skills I recognise.")
    profile = load_profile()
    # The resume is the source of truth for titles, skills and must-haves.
    # The user can still change any of them later with job_profile_save.
    roles = infer_roles(text, skills)
    strong = [skill for skill in skills if skill not in GENERIC_SKILLS]
    profile["skills"] = skills
    profile["must_have"] = (strong[:6] or skills[:5])
    if roles:
        profile["roles"] = roles
    years = infer_years(text)
    if years:
        profile["experience_years"] = years
    profile["notes"] = _one_line(profile["notes"] or f"Resume: {path.name}", 400)
    _save_profile(profile)
    logger.info(
        "Resume read from %s (%d skills, roles %s, %s years)",
        path, len(skills), roles, years,
    )
    role_text = ", ".join(roles[:4]) if roles else "your skills"
    return (
        f"Read your resume {path.name} and found {len(skills)} skills, "
        f"like {', '.join(skills[:6])}, and roles {role_text}. They are saved locally."
    )


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

def _one_line(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _age_days(posted_at: str) -> int | None:
    if not posted_at:
        return None
    try:
        then = date.fromisoformat(posted_at[:10])
    except ValueError:
        return None
    return max(0, (datetime.now(timezone.utc).date() - then).days)


def _phrase_hits(haystack: str, phrases: list[str]) -> list[str]:
    hits: list[str] = []
    for phrase in phrases:
        cleaned = phrase.strip().lower()
        if not cleaned:
            continue
        pattern = r"(?<![a-z0-9])" + re.escape(cleaned) + r"(?![a-z0-9+#])"
        if re.search(pattern, haystack):
            hits.append(phrase)
    return hits


# Title words that map a role to the other names the same work uses on job
# boards. A resume role "software engineer" also finds "SDE" and "Java developer".
ROLE_SYNONYMS: dict[str, tuple[str, ...]] = {
    "software engineer": (
        "software engineer", "software developer", "software development engineer",
        "sde", "swe", "member of technical staff", "programmer", "application developer",
        "full stack engineer", "full stack developer",
    ),
    "machine learning engineer": (
        "machine learning engineer", "ml engineer", "ai engineer", "ai/ml engineer",
        "mlops engineer", "applied scientist", "genai engineer", "llm engineer",
        "machine learning developer", "ai/ml",
    ),
    "ai engineer": (
        "ai engineer", "machine learning engineer", "ml engineer", "genai engineer",
        "llm engineer", "ai/ml engineer", "applied scientist", "agentic engineer", "ai/ml",
    ),
    "data engineer": (
        "data engineer", "data platform engineer", "big data engineer", "etl developer",
        "analytics engineer", "data infrastructure engineer", "data pipeline engineer",
    ),
    "data scientist": (
        "data scientist", "data science", "applied scientist", "machine learning scientist",
        "research scientist",
    ),
    "data analyst": (
        "data analyst", "business analyst", "bi analyst", "business intelligence analyst",
    ),
    "backend engineer": (
        "backend engineer", "back-end engineer", "backend developer", "back end developer",
        "server engineer", "api engineer", "java developer", "java engineer",
        "software engineer", "software developer",
    ),
    "platform engineer": (
        "platform engineer", "cloud engineer", "devops engineer", "site reliability engineer",
        "sre", "infrastructure engineer",
    ),
}

# Titles a 3-year data and AI engineer does not want: teaching gigs, internships,
# pure sales roles and roles limited to a domain the resume does not show.
HARD_TITLE_WORDS = (
    "trainer", "faculty", "tutor", "instructor", "intern", "internship", "fresher",
    "trainee", "apprentice", "content specialist", "sales", "recruiter", "pre-sales",
    "presales", "data entry", "marketing manager", "voice process",
)
PHD_MARKERS = (
    "phd only", "ph.d only", "ph.d. only", "phd or master", "ph.d or master",
    "phd required", "ph.d required", "ph.d. required", "phd is required", "doctoral",
    "phd", "ph.d", "ph.d.",
)
DOMAIN_ONLY_MARKERS = (
    "only from pharma", "only from ", "pharma domain", "pharma/life science",
    "domain only", "domain mandatory", "domain is mandatory", "healthcare domain",
    "life science domain", "life sciences domain", "bpo",
)
EXPERIENCE_RE = re.compile(r"(\d{1,2})\s*(?:\+|to\s*\d{1,2})?\s*(?:years?|yrs?)\b", re.I)
# A body requirement needs a context word, so "10 years" in a company story
# does not count against the profile.
BODY_EXPERIENCE_RE = re.compile(
    r"(?:(\d{1,2})\s*(?:-\s*\d{1,2}\s*)?(?:\+|to\s*\d{1,2})?\s*(?:years?|yrs?)"
    r"\s+(?:of\s+)?(?:relevant\s+|professional\s+|hands[- ]on\s+|industry\s+|work\s+)?experience"
    r"|experience\s*(?:required|needed)?\s*[:\-]?\s*(\d{1,2})\s*(?:-\s*\d{1,2}\s*)?"
    r"(?:\+|to\s*\d{1,2})?\s*(?:years?|yrs?))",
    re.I,
)


def _role_terms(role: str) -> list[str]:
    """Expand one profile role into the title phrases that mean the same job."""
    cleaned = " ".join(str(role or "").split())
    lowered = cleaned.lower()
    terms: list[str] = []

    def add(term: str) -> None:
        text = " ".join(term.split())
        if text and text.lower() not in {seen.lower() for seen in terms}:
            terms.append(text)

    add(cleaned)
    for synonym in ROLE_SYNONYMS.get(lowered, ()):
        add(synonym)
    for suffix, replacement in (
        ("scientist", "science"),
        ("engineer", "engineering"),
        ("analyst", "analytics"),
    ):
        if lowered.endswith(suffix):
            add(lowered[: -len(suffix)].strip() + " " + replacement)
    return terms


def _required_years(text: str) -> int:
    values = [int(match.group(1)) for match in EXPERIENCE_RE.finditer(text or "")]
    return max(values) if values else 0


def _experience_requirement(text: str) -> int:
    values: list[int] = []
    for match in BODY_EXPERIENCE_RE.finditer(text or ""):
        for group in match.groups():
            if group:
                values.append(int(group))
    return max(values) if values else 0


def _title_block(title_lower: str, profile: dict[str, Any]) -> str:
    """Return a short skip reason for a title that never fits this profile."""
    title_words = _phrase_hits(title_lower, list(HARD_TITLE_WORDS))
    if title_words:
        return f"skipped title: {title_words[0]}"
    if _phrase_hits(title_lower, list(PHD_MARKERS)):
        return "skipped: PhD required"
    if _phrase_hits(title_lower, list(DOMAIN_ONLY_MARKERS)):
        return "skipped: restricted domain"
    return ""


def assess(
    posting: dict[str, Any],
    profile: dict[str, Any],
    *,
    require_posted_date: bool = False,
    india_only: bool = True,
) -> tuple[bool, float, list[str]]:
    """Score one posting against the profile. Returns (keep, score, reasons)."""
    title = str(posting.get("title") or "")
    body = str(posting.get("description") or "")
    title_lower = title.lower()
    body_lower = body.lower()
    location = str(posting.get("location") or "").lower()
    age = _age_days(str(posting.get("posted_at") or ""))
    max_age = int(profile.get("max_age_days") or 30)

    from mcp_servers import job_portals as _region_markers

    for word in profile.get("exclude") or []:
        if word.lower() in title_lower:
            return False, 0.0, [f"skipped: {word}"]
    if age is not None and age > max_age:
        return False, 0.0, [f"too old: {age} days"]
    if require_posted_date and age is None:
        if str(posting.get("source") or "") not in UNDATED_SOURCES:
            return False, 0.0, ["no posting date"]

    blocked = _title_block(title_lower, profile)
    if blocked:
        return False, 0.0, [blocked]
    exp_years = int(profile.get("experience_years") or 0)
    title_req = _required_years(title_lower)
    if exp_years and title_req >= exp_years + 2:
        return False, 0.0, [f"needs {title_req}+ years"]
    body_req = _experience_requirement(body_lower)
    if exp_years and body_req >= exp_years + 4:
        return False, 0.0, [f"role asks {body_req}+ years"]

    must_title = _phrase_hits(title_lower, list(profile.get("must_have") or []))
    must_body = [
        hit
        for hit in _phrase_hits(body_lower, list(profile.get("must_have") or []))
        if hit.lower() not in {seen.lower() for seen in must_title}
    ]
    role_terms: list[str] = []
    for role in profile.get("roles") or []:
        for term in _role_terms(role):
            if term.lower() not in {seen.lower() for seen in role_terms}:
                role_terms.append(term)
    role_hits = _phrase_hits(title_lower, role_terms)
    role_words = {word for role in (profile.get("roles") or []) for word in role.lower().split() if len(word) > 2}
    nice_title = _phrase_hits(title_lower, list(profile.get("nice_to_have") or []))
    nice_body = [
        hit
        for hit in _phrase_hits(body_lower, list(profile.get("nice_to_have") or []))
        if hit.lower() not in {seen.lower() for seen in nice_title}
    ]
    all_skills = list(profile.get("skills") or [])
    strong_skills = [skill for skill in all_skills if skill.lower() not in GENERIC_SKILLS] or all_skills
    skills_title = _phrase_hits(title_lower, strong_skills)
    skills_body = [
        hit
        for hit in _phrase_hits(body_lower, strong_skills)
        if hit.lower() not in {seen.lower() for seen in skills_title}
    ]

    # A title hit is worth far more than a mention deep in the text, so a
    # posting that names the role or the skill comes first.
    score = 0.0
    score += 4.0 * len(role_hits)
    score += 3.0 * len(must_title)
    score += 1.0 * len(must_body[:3])
    score += 1.5 * len(nice_title[:3])
    score += 0.5 * len(nice_body[:4])
    score += 1.0 * len(skills_title[:4])
    score += 0.25 * len(skills_body[:6])

    reasons: list[str] = []
    if role_hits:
        reasons.append("role: " + ", ".join(role_hits[:2]))
    if must_title or must_body:
        reasons.append("must: " + ", ".join((must_title + must_body)[:4]))
    if nice_title or nice_body:
        reasons.append("also: " + ", ".join((nice_title + nice_body)[:4]))
    if not must_title and not must_body and (skills_title or skills_body):
        reasons.append("skills: " + ", ".join((skills_title + skills_body)[:4]))

    # Experience fit: a 3-year profile should not lose places to 8-year posts
    # or internships. A light penalty keeps a stretch role only at the bottom.
    if exp_years:
        if title_req > exp_years:
            score -= 1.0
            reasons.append(f"asks {title_req} years")
        if body_req >= exp_years + 2:
            score -= 2.0
            reasons.append(f"role asks {body_req}+ years")
        if _phrase_hits(title_lower, ["junior", "entry level", "graduate"]) and exp_years >= 2:
            score -= 1.0
            reasons.append("junior level")
        if 0 < exp_years < 7 and _phrase_hits(
            title_lower, ["principal", "staff", "architect", "director", "head of", "manager"]
        ):
            score -= 1.5
            reasons.append("more senior level")

    # Show which resume skills this posting actually names and which core
    # must-haves are missing, in the same way an ATS fit report reads.
    haystack = title_lower + " " + body_lower
    matched_skills: list[str] = []
    for skill in list(profile.get("must_have") or []) + strong_skills:
        if skill not in matched_skills and _phrase_hits(haystack, [skill]):
            matched_skills.append(skill)
    gaps = [
        skill for skill in (profile.get("must_have") or [])
        if skill.lower() not in {seen.lower() for seen in matched_skills}
    ][:4]
    if matched_skills:
        reasons.append("matches: " + ", ".join(matched_skills[:5]))
    if gaps:
        reasons.append("gaps: " + ", ".join(gaps))

    # Relevance gate: keep a posting when the title names the role or a
    # resume skill, or the title names a role word and the text shows a
    # must-have or resume skill. Body-only keyword mentions are not enough.
    title_words = set(re.findall(r"[a-z+#.]+", title_lower))
    role_word_in_title = bool(role_words & title_words)
    relevant = (
        role_hits
        or skills_title
        or must_title
        or (role_word_in_title and (must_body or skills_body))
    )
    if not relevant:
        return False, 0.0, ["no title match"]

    places = [place.lower() for place in profile.get("locations") or []]
    if places:
        # A remote role limited to another region is not "hiring in India",
        # even when the board flags it as remote. This check also covers the
        # remote-JSON boards, whose postings never reach _place_matches.
        if india_only and any(
            marker in location for marker in _region_markers.OTHER_REGION_MARKERS
        ):
            return False, 0.0, ["outside India"]
        if any(place in location for place in places):
            score += 1.0
            reasons.append("place: " + ", ".join(profile["locations"][:2]))
        else:
            # A remote flag alone is not enough: some boards mark office
            # roles in other cities as remote. The location text must say
            # remote, or name no city ("India", "Anywhere", "").
            bare = location.strip() in {"", "india", "anywhere", "worldwide"}
            remote_text = bare or any(
                word in location
                for word in ("remote", "worldwide", "anywhere", "work from home", "wfh")
            )
            if remote_text and (posting.get("remote") or bare or "remote" in location):
                if not profile.get("remote_ok", True):
                    return False, 0.0, ["remote job, not wanted"]
                score += 0.5
                reasons.append("remote")
            else:
                return False, 0.0, ["outside your places"]

    if age is not None:
        if age <= 2:
            score += 1.0
            reasons.append("posted today" if age == 0 else f"posted {age} days ago")
        elif age <= 7:
            score += 0.5
            reasons.append(f"posted {age} days ago")
        elif age <= 14:
            score += 0.25
            reasons.append(f"posted {age} days ago")
    return True, round(score, 1), reasons


def _canonical_url(url: str) -> str:
    """Drop tracking parameters so one posting keeps one stable row."""
    parts = urllib.parse.urlsplit(str(url or "").strip())
    if not parts.scheme or not parts.netloc:
        return str(url or "").strip()
    dropped = {
        "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
        "gclid", "dclid", "fbclid", "ref", "referrer", "trk", "source",
    }
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in dropped
    ]
    query.sort()
    path = re.sub(r"/+/", "/", parts.path).rstrip("/") or "/"
    host = parts.netloc.lower()
    return urllib.parse.urlunsplit((parts.scheme.lower(), host, path, urllib.parse.urlencode(query), ""))


def _dedupe_key(posting: dict[str, Any]) -> str:
    company = re.sub(r"[^a-z0-9]", "", str(posting.get("company") or "").lower())
    title = re.sub(r"[^a-z0-9]", "", str(posting.get("title") or "").lower())
    place = re.sub(r"[^a-z0-9]", "", str(posting.get("location") or "").lower())[:12]
    return f"{company}|{title}|{place}"


# ---------------------------------------------------------------------------
# Local-model scoring (Phase 7 step 4)
# ---------------------------------------------------------------------------

SCORE_SYSTEM_PROMPT = (
    "You score one job posting for one candidate. Judge how well the job fits the "
    "candidate's roles, skills, must-have keywords, years of experience and place. "
    "Reply with one JSON object only and no other text: "
    '{"score": <integer 0-100>, "why": "<one short spoken line, at most 140 characters>"}'
)


def _llm_chat(
    messages: list[dict[str, str]], settings: dict[str, Any], task: str = "job_scoring"
) -> str:
    """One short chat call to the local llama.cpp server. Raises on failure.

    Phase 8.5 routing: the model manager picks the tier for the task. When the
    optional Tier 2 CPU model is enabled and healthy it answers here, otherwise
    the call goes to the always-on Tier 1 GPU model as before.
    """
    routed = model_manager.MANAGER.resolve(task)
    base = str(
        routed.get("base_url")
        or settings.get("llm_base_url")
        or "http://127.0.0.1:8080/v1"
    ).rstrip("/")
    payload = {
        "model": str(
            routed.get("model") or settings.get("llm_model") or "local-qwen35-4b"
        ),
        "messages": messages,
        "temperature": 0,
        "max_tokens": 160,
        "stream": False,
    }
    request = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        timeout = max(2.0, float(settings.get("llm_timeout_seconds") or 20))
    except (TypeError, ValueError):
        timeout = 20.0
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = json.loads(response.read(512 * 1024).decode("utf-8", errors="replace"))
    choices = body.get("choices") if isinstance(body, dict) else None
    if not choices:
        raise ValueError("the model returned no choices")
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = " ".join(
            str(part.get("text") or "") for part in content if isinstance(part, dict)
        )
    text = str(content or "").strip()
    if not text:
        raise ValueError("the model returned an empty reply")
    return text


def _score_prompt(profile: dict[str, Any], item: dict[str, Any]) -> str:
    roles = ", ".join(profile.get("roles") or []) or "not set"
    skills = ", ".join((profile.get("skills") or [])[:15]) or "not set"
    must = ", ".join(profile.get("must_have") or []) or "not set"
    places = ", ".join(profile.get("locations") or []) or "any"
    years = profile.get("experience_years") or 0
    body = _one_line(item.get("description") or "", 900)
    return (
        f"Candidate roles: {roles}. Skills: {skills}. Must have: {must}. "
        f"Years of experience: {years}. Places: {places}.\n"
        f"Job title: {item.get('title')}. Company: {item.get('company')}. "
        f"Location: {item.get('location')}. Source: {item.get('source')}.\n"
        f"Job description: {body or 'not given'}\n"
        "Give the fit score and why."
    )


def _parse_score(text: str) -> tuple[int, str]:
    """Pull the score and the short reason out of the model reply."""
    raw = str(text or "")
    score_match = re.search(r'"score"\s*:\s*(\d{1,3})', raw)
    if not score_match:
        score_match = re.search(r"\b(\d{1,3})\s*(?:/\s*100)?\b", raw)
    if not score_match:
        raise ValueError("no score in the model reply")
    score = max(0, min(100, int(score_match.group(1))))
    why_match = re.search(r'"why"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
    why = ""
    if why_match:
        why = why_match.group(1).replace('\\"', '"').replace("\\n", " ")
    else:
        # Some replies give a plain sentence after the score.
        tail = raw[score_match.end():].strip(" \n\r,;{}\"")
        if tail and not tail.startswith("}"):
            why = tail
    why = _one_line(why, 150)
    return score, why


def _score_jobs_with_llm(
    items: list[dict[str, Any]], profile: dict[str, Any], settings: dict[str, Any]
) -> int:
    """Score the top keyword matches with the local model. Stops on the first failure."""
    if not settings.get("llm_scoring", True) or not items:
        return 0
    try:
        top_n = max(1, min(int(settings.get("llm_top_n") or 20), 50))
    except (TypeError, ValueError):
        top_n = 20
    try:
        budget = max(5.0, float(settings.get("llm_budget_seconds") or 120))
    except (TypeError, ValueError):
        budget = 120.0
    deadline = time.monotonic() + budget
    scored = 0
    for item in items[:top_n]:
        if time.monotonic() >= deadline:
            logger.info("LLM scoring stopped at the time budget")
            break
        try:
            reply = _llm_chat(
                [
                    {"role": "system", "content": SCORE_SYSTEM_PROMPT},
                    {"role": "user", "content": _score_prompt(profile, item)},
                ],
                settings,
            )
            score, why = _parse_score(reply)
        except Exception as exc:  # offline model or bad reply: keep keyword order
            logger.info("LLM scoring stopped: %s", _one_line(exc, 140))
            break
        item["ai_score"] = float(score)
        item["ai_why"] = why or item.get("why") or ""
        scored += 1
    return scored


# ---------------------------------------------------------------------------
# Excel workbook
# ---------------------------------------------------------------------------

# Known large tech employers. A separate "Big tech" sheet lists these rows
# so they are easy to find even when local agency posts score higher.
BIG_TECH_COMPANIES = {
    "google", "deepmind", "waymo", "amazon", "microsoft", "apple", "meta",
    "nvidia", "salesforce", "cisco", "intel", "adobe", "mastercard", "paypal",
    "red hat", "ibm", "oracle", "qualcomm", "amd", "netflix", "sap",
    "servicenow", "uber", "stripe", "databricks", "openai", "anthropic",
}
BIG_TECH_SOURCES = {"amazon", "microsoft", "google", "workday"}

COLUMNS = (
    ("Rank", 7),
    ("Fit score", 10),
    ("Title", 42),
    ("Company", 24),
    ("Location", 20),
    ("Remote", 8),
    ("Source", 12),
    ("Posted", 12),
    ("Age (days)", 11),
    ("Salary", 18),
    ("Matched skills", 32),
    ("Missing skills", 26),
    ("Why it fits", 56),
    ("AI score", 9),
    ("AI fit", 56),
    ("Status", 12),
    ("Notes", 30),
    ("URL", 60),
)


def _excel_target(path_text: str) -> Path:
    raw = os.path.expandvars(os.path.expanduser(str(path_text or "").strip()))
    path = Path(raw) if raw else ROOT / "data" / "jobs" / WORKBOOK_NAME
    if not path.is_absolute():
        path = ROOT / path
    if path.suffix.lower() != ".xlsx":
        path = path / WORKBOOK_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _skill_matches(row: sqlite3.Row, profile: dict[str, Any]) -> tuple[str, str]:
    """Return the resume skills this posting names, and the core gaps."""
    haystack = (str(row["title"] or "") + " " + str(row["description"] or "")).lower()
    skills = [
        skill for skill in (profile.get("skills") or [])
        if str(skill).lower() not in GENERIC_SKILLS
    ] or list(profile.get("skills") or [])
    matched = [skill for skill in skills if _phrase_hits(haystack, [skill])]
    matched_lower = {skill.lower() for skill in matched}
    core = [
        skill for skill in (profile.get("must_have") or [])
        if skill.lower() not in matched_lower
    ]
    if not core:
        core = [skill for skill in skills[:8] if skill.lower() not in matched_lower]
    return (
        ", ".join(matched[:10]),
        ", ".join(core[:6]),
    )


def write_workbook(rows: list[sqlite3.Row], profile: dict[str, Any], path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    header_fill = PatternFill("solid", fgColor="1F4E78")
    wrap_columns = {"Title", "Matched skills", "Missing skills", "Why it fits", "AI fit", "Notes", "URL"}

    def fill_sheet(sheet: Any, sheet_rows: list[sqlite3.Row]) -> None:
        for index, (name, width) in enumerate(COLUMNS, start=1):
            cell = sheet.cell(row=1, column=index, value=name)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center")
            sheet.column_dimensions[get_column_letter(index)].width = width
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = (
            f"A1:{get_column_letter(len(COLUMNS))}{max(1, len(sheet_rows) + 1)}"
        )
        for row_index, row in enumerate(sheet_rows, start=2):
            matched, missing = _skill_matches(row, profile)
            values = (
                row["rank"],
                row["fit_score"],
                row["title"],
                row["company"],
                row["location"],
                "yes" if row["remote"] else "no",
                row["source"],
                row["posted_at"],
                row["age_days"],
                row["salary"],
                matched,
                missing,
                row["why"],
                row["ai_score"],
                row["ai_why"],
                row["status"],
                row["notes"],
                row["url"],
            )
            for column, value in enumerate(values, start=1):
                cell = sheet.cell(row=row_index, column=column, value=value)
                cell.alignment = Alignment(
                    vertical="top", wrap_text=COLUMNS[column - 1][0] in wrap_columns
                )
            link = sheet.cell(row=row_index, column=len(COLUMNS))
            if row["url"]:
                link.hyperlink = row["url"]
                link.font = Font(color="0563C1", underline="single")

    sheet = workbook.active
    sheet.title = "Jobs"
    fill_sheet(sheet, rows)

    def is_big_tech(row: sqlite3.Row) -> bool:
        company = str(row["company"] or "").strip().lower()
        source = str(row["source"] or "").strip().lower()
        return source in BIG_TECH_SOURCES or company in BIG_TECH_COMPANIES

    big_tech_rows = [row for row in rows if is_big_tech(row)]
    big_tech_rows.sort(
        key=lambda row: (
            float(row["fit_score"] or 0),
            -(row["age_days"] if row["age_days"] is not None else 999),
        ),
        reverse=True,
    )
    fill_sheet(workbook.create_sheet("Big tech"), big_tech_rows)

    summary = workbook.create_sheet("Summary")
    summary.column_dimensions["A"].width = 26
    summary.column_dimensions["B"].width = 70
    summary["A1"] = "Hippo job list"
    summary["A1"].font = Font(bold=True, size=14)
    lines = [
        ("Prepared", datetime.now().strftime("%Y-%m-%d %H:%M")),
        ("Postings", len(rows)),
        ("Roles", ", ".join(profile.get("roles") or [])),
        ("Places", ", ".join(profile.get("locations") or [])),
        ("Must have", ", ".join(profile.get("must_have") or [])),
        ("Resume skills", ", ".join(profile.get("skills") or [])),
        ("Max age (days)", profile.get("max_age_days")),
        ("Sources", ", ".join(sorted({str(row["source"]) for row in rows}))),
        ("Big tech jobs", len(big_tech_rows)),
        ("AI scored jobs", sum(1 for row in rows if row["ai_score"] is not None)),
    ]
    for offset, (label, value) in enumerate(lines, start=3):
        summary.cell(row=offset, column=1, value=label).font = Font(bold=True)
        summary.cell(row=offset, column=2, value=value)

    workbook.save(path)
    return path


def _rows_for_export() -> tuple[list[sqlite3.Row], dict[str, Any]]:
    profile = load_profile()
    max_age = int(profile.get("max_age_days") or 30)
    with _connect() as db:
        # Keep old and undated rows out of the sheet, even when tracked.
        rows = db.execute(
            "SELECT * FROM job_postings WHERE "
            "(posted_at <> '' AND date(substr(posted_at, 1, 10)) >= date('now', ?)) "
            "OR (posted_at = '' AND source IN ('google')) "
            "ORDER BY rank LIMIT 1000",
            (f"-{max_age} days",),
        ).fetchall()
    return rows, profile


def export_excel(args: dict[str, Any]) -> str:
    ensure_tables()
    settings = _settings()
    path_text = str(args.get("path") or "").strip() or str(settings["excel_path"])
    rows, profile = _rows_for_export()
    if not rows:
        raise JobHuntError("I don't have any jobs to put in the sheet yet. Ask me to search first.")
    path = write_workbook(rows, profile, _excel_target(path_text))
    logger.info("Wrote %d jobs to %s", len(rows), path)
    plural = "s" if len(rows) != 1 else ""
    return f"Wrote {len(rows)} job{plural} to {path}."


# ---------------------------------------------------------------------------
# Discovery and the background worker body
# ---------------------------------------------------------------------------

def _cached_count() -> int:
    ensure_tables()
    with _connect() as db:
        row = db.execute("SELECT COUNT(*) AS n FROM job_postings").fetchone()
    return int(row["n"] if row is not None else 0)


def _search_and_store(args: dict[str, Any]) -> dict[str, Any]:
    from mcp_servers import job_portals

    ensure_tables()
    settings = _settings()
    profile = load_profile()
    for key in ("roles", "locations", "must_have"):
        if args.get(key):
            profile[key] = _words(args.get(key))
    try:
        if args.get("max_age_days"):
            profile["max_age_days"] = max(1, min(int(args["max_age_days"]), 365))
    except (TypeError, ValueError):
        pass
    if args.get("skills"):
        profile["skills"] = _words(args.get("skills"))

    roles = profile["roles"]
    places = profile["locations"]
    if not roles and not profile["must_have"] and not profile["skills"]:
        raise JobHuntError("Tell me your roles or skills first, or ask me to read your resume.")

    # Search every role from the resume, not one title only: "software
    # engineer", "data engineer", "machine learning engineer" and the rest.
    role_terms: list[str] = []
    for role in roles:
        text = _one_line(role, 80)
        if text and text.lower() not in {seen.lower() for seen in role_terms}:
            role_terms.append(text)
    if not role_terms:
        for skill in list(profile["must_have"]) + list(profile["skills"]):
            text = _one_line(skill, 60)
            if text and text.lower() not in {seen.lower() for seen in role_terms}:
                role_terms.append(text)
            if len(role_terms) >= 5:
                break
    query = str(args.get("query") or "").strip() or (role_terms[0] if role_terms else "jobs")
    extra_roles = [role for role in role_terms if role.lower() != query.lower()]
    place = str(args.get("place") or "").strip() or (places[0] if places else "")
    portals = _words(args.get("portals")) or list(settings["portals"])
    per_portal = int(settings["per_portal_limit"])
    logs: list[str] = []
    postings, problems = job_portals.discover(
        query,
        place=place,
        queries=extra_roles,
        skills=list(profile["must_have"])[:2],
        portals=portals,
        per_portal_limit=per_portal,
        settings=settings,
        log=logs.append,
    )
    logger.info("Portal read: %s", "; ".join(logs))

    require_date = bool(settings.get("require_posted_date", True))
    kept: list[dict[str, Any]] = []
    seen: set[str] = set()
    # Prefer the fullest copy of each job before duplicate removal, so a lean
    # feed copy does not beat a full copy from another portal.
    ordered = sorted(
        postings,
        key=lambda item: (
            bool(item.posted_at),
            len(item.description or ""),
            bool(item.company),
        ),
        reverse=True,
    )
    for posting in ordered:
        data = posting.to_dict()
        if not data.get("url"):
            continue
        data["url"] = _canonical_url(data["url"])
        key = _dedupe_key(data)
        url_key = data["url"].rstrip("/").lower()
        if key in seen or url_key in seen:
            continue
        ok, score, reasons = assess(
            data,
            profile,
            require_posted_date=require_date,
            india_only=bool(settings.get("india_only", True)),
        )
        if not ok:
            continue
        seen.add(key)
        seen.add(url_key)
        data["fit_score"] = score
        data["why"] = "; ".join(reasons)[:500]
        data["age_days"] = _age_days(str(data.get("posted_at") or ""))
        kept.append(data)

    kept.sort(
        key=lambda item: (
            item["fit_score"],
            -(item["age_days"] if item["age_days"] is not None else 999),
        ),
        reverse=True,
    )
    kept = kept[: int(settings["max_results"])]
    # Let the local model judge the top keyword matches and write a short
    # "why it fits" line. The keyword score stays for every row as a fallback.
    ai_scored = _score_jobs_with_llm(kept, profile, settings)
    if ai_scored:
        kept.sort(
            key=lambda item: (
                1 if "ai_score" in item else 0,
                float(item.get("ai_score") or 0),
                item["fit_score"],
                -(item["age_days"] if item["age_days"] is not None else 999),
            ),
            reverse=True,
        )
    search_id = uuid.uuid4().hex[:10]
    found_at = _utc_now()

    if problems and len(problems) >= len(portals) and not kept:
        cached = _cached_count()
        message = "I can't reach the internet for job boards right now."
        if cached:
            message += f" I still have your last list of {cached} jobs; ask me to read them."
        return {"ok": False, "summary": _one_line(message, 220), "matches": []}

    with _connect() as db:
        db.execute("DELETE FROM job_postings WHERE status = 'found'")
        for rank, item in enumerate(kept, start=1):
            # A link the user already tracked keeps its status and notes.
            db.execute(
                "INSERT INTO job_postings (search_id, rank, source, title, company, "
                "location, url, posted_at, age_days, fit_score, why, ai_score, ai_why, "
                "description, salary, remote, status, found_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'found', ?) "
                "ON CONFLICT(url) DO UPDATE SET search_id=excluded.search_id, "
                "rank=excluded.rank, fit_score=excluded.fit_score, why=excluded.why, "
                "ai_score=excluded.ai_score, ai_why=excluded.ai_why, "
                "posted_at=excluded.posted_at, age_days=excluded.age_days, "
                "title=excluded.title, company=excluded.company",
                (
                    search_id,
                    rank,
                    item["source"],
                    item["title"],
                    item["company"],
                    item["location"],
                    item["url"],
                    item.get("posted_at") or "",
                    item.get("age_days"),
                    item["fit_score"],
                    item["why"],
                    item.get("ai_score"),
                    item.get("ai_why") or "",
                    (item.get("description") or "")[:2400],
                    item.get("salary") or "",
                    1 if item.get("remote") else 0,
                    found_at,
                ),
            )

    excel_path = ""
    if kept:
        try:
            rows, saved_profile = _rows_for_export()
            excel_path = str(write_workbook(rows, saved_profile, _excel_target(str(settings["excel_path"]))))
        except Exception:  # a missing Excel must not fail the search
            logger.exception("Could not write the job workbook")

    sources = sorted({item["source"] for item in kept})
    summary = f"found {len(kept)} jobs across {len(sources)} portals" if kept else "found no matching jobs"
    if problems:
        summary += " (" + "; ".join(problems[:3]) + ")"
    logger.info("Job search %s: %s", search_id, summary)
    return {
        "ok": True,
        "summary": _one_line(summary, 220),
        "search_id": search_id,
        "query": query,
        "place": place,
        "portals": sources,
        "problems": problems,
        "excel": excel_path,
        "count": len(kept),
        "ai_scored": ai_scored,
        "matches": [
            {
                "rank": rank,
                "title": item["title"],
                "company": item["company"],
                "location": item["location"],
                "source": item["source"],
                "url": item["url"],
                "fit_score": item["fit_score"],
                "posted_at": item.get("posted_at") or "",
                "why": item["why"],
                "ai_score": item.get("ai_score"),
                "ai_why": item.get("ai_why") or "",
            }
            for rank, item in enumerate(kept[:10], start=1)
        ],
    }


def run_search(args: dict[str, Any]) -> str:
    """The worker body. A network problem becomes one spoken sentence."""
    try:
        payload = _search_and_store(args)
    except JobHuntError as exc:
        payload = {"ok": False, "summary": str(exc), "matches": []}
    except Exception:
        logger.exception("The job search failed")
        cached = _cached_count()
        message = "I can't reach the internet for job boards right now."
        if cached:
            message += f" I still have your last list of {cached} jobs; ask me to read them."
        payload = {"ok": False, "summary": _one_line(message, 220), "matches": []}
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tools the model may call
# ---------------------------------------------------------------------------

def start_search(args: dict[str, Any]) -> str:
    profile = load_profile()
    roles = _words(args.get("roles")) or profile["roles"]
    places = _words(args.get("locations")) or profile["locations"]
    if not roles and not profile["must_have"] and not profile["skills"]:
        raise JobHuntError(
            "Tell me your roles or key skills first, or ask me to read your resume."
        )
    params: dict[str, Any] = {"roles": roles, "locations": places}
    for key in ("portals", "max_age_days", "query", "place"):
        if args.get(key):
            params[key] = args[key]
    store = JobStore(DB_PATH)
    job = BackgroundJob(
        id=str(uuid.uuid4()),
        type=JOB_TYPE,
        status="queued",
        owner_turn_id=None,
        input_params=params,
        created_at=_utc_now(),
        updated_at=_utc_now(),
    )
    store.insert(job)
    logger.info("Queued job_matching %s for %r", job.id, params)
    place = places[0] if places else "everywhere"
    return (
        f"I've started a wide job search for {' '.join(roles) or 'your skills'} in {place}, "
        f"across {len(_words(args.get('portals')) or _settings()['portals'])} portals. "
        "I'll tell you when it's done, and the Excel sheet will be ready."
    )


def list_matches(args: dict[str, Any]) -> str:
    ensure_tables()
    try:
        limit = int(args.get("limit") or MAX_SPOKEN_MATCHES)
    except (TypeError, ValueError):
        limit = MAX_SPOKEN_MATCHES
    limit = max(1, min(limit, 200))
    only = str(args.get("status") or "").strip().lower()
    with _connect() as db:
        if only and only in STATUSES:
            rows = db.execute(
                "SELECT * FROM job_postings WHERE status = ? ORDER BY rank LIMIT ?",
                (only, limit),
            ).fetchall()
        else:
            rows = db.execute(
                "SELECT * FROM job_postings ORDER BY rank LIMIT ?", (limit,)
            ).fetchall()
        total = db.execute("SELECT COUNT(*) AS n FROM job_postings").fetchone()["n"]
    if not rows:
        return "I don't have any job matches yet. Ask me to search first."
    parts: list[str] = []
    for row in rows:
        line = f"{row['rank']}. {row['title']}"
        if row["company"]:
            line += f" at {row['company']}"
        if row["location"] and row["location"].lower() not in row["title"].lower():
            line += f", {row['location']}"
        line += f". Score {row['fit_score']:g}"
        if row["ai_score"] is not None:
            line += f", AI score {row['ai_score']:g}"
        if row["age_days"] is not None:
            line += f", {row['age_days']} days old"
        line += f". {row['status']}"
        if row["ai_why"]:
            line += f". {row['ai_why']}"
        parts.append(line)
    text = " ".join(parts)
    if total > len(rows):
        text += f" There are {int(total) - len(rows)} more in the sheet."
    return _one_line(text, 1600)


def set_status(args: dict[str, Any]) -> str:
    ensure_tables()
    status = str(args.get("status") or "").strip().lower()
    if status not in STATUSES:
        raise JobHuntError("That status is not one I track.")
    job_number = args.get("job_number")
    try:
        number = int(job_number) if job_number not in (None, "") else 0
    except (TypeError, ValueError):
        raise JobHuntError("Tell me the number of the job in the list.") from None
    if number < 1:
        raise JobHuntError("Tell me the number of the job in the list.")
    with _connect() as db:
        row = db.execute(
            "SELECT id, title, status FROM job_postings ORDER BY rank LIMIT 1 OFFSET ?",
            (number - 1,),
        ).fetchone()
        if row is None:
            raise JobHuntError("I don't have a job with that number.")
        notes = _one_line(args.get("notes") or "", 400)
        db.execute(
            "UPDATE job_postings SET status = ?, notes = COALESCE(NULLIF(?, ''), notes), "
            "last_contacted = ? WHERE id = ?",
            (status, notes, _utc_now(), row["id"]),
        )
    logger.info("Job %s marked %s", row["id"], status)
    return f"Marked {row['title']} as {status}."


# ---------------------------------------------------------------------------
# Application draft and spoken approval (Phase 7 step 5 / J4)
# ---------------------------------------------------------------------------

APPLICATION_SYSTEM_PROMPT = (
    "You write a short job application email for one candidate and one job posting. "
    "Use only facts from the candidate profile and the job posting. Do not invent "
    "employers, degrees or numbers. Use the real job title and company name. "
    "Keep the body between 90 and 140 words, polite and natural Indian English, "
    "with a short greeting, two short paragraphs and a sign-off. "
    "Reply with one JSON object only and no other text: "
    '{"subject": "<email subject line>", "body": "<email body with \\n line breaks>"}'
)
DEFAULT_NAME = ""


def _job_number(value: Any) -> int:
    try:
        number = int(value) if value not in (None, "") else 0
    except (TypeError, ValueError):
        raise JobHuntError("Tell me the number of the job in the list.") from None
    if number < 1:
        raise JobHuntError("Tell me the number of the job in the list.")
    return number


def _posting_by_number(db: sqlite3.Connection, number: int) -> sqlite3.Row:
    row = db.execute(
        "SELECT * FROM job_postings ORDER BY rank, id LIMIT 1 OFFSET ?", (number - 1,)
    ).fetchone()
    if row is None:
        raise JobHuntError("I don't have a job with that number.")
    return row


def _pinned_name() -> str:
    try:
        return str(preferences.load_pinned().get("name") or "").strip()
    except Exception:  # pinned facts are optional for a draft
        return DEFAULT_NAME


def _application_prompt(profile: dict[str, Any], row: dict[str, Any], name: str) -> str:
    roles = ", ".join(profile.get("roles") or []) or "not set"
    skills = ", ".join((profile.get("skills") or [])[:12]) or "not set"
    must = ", ".join(profile.get("must_have") or []) or "not set"
    years = profile.get("experience_years") or 0
    places = ", ".join(profile.get("locations") or []) or "not set"
    body = _one_line(row.get("description") or "", 1400)
    return (
        f"Candidate name: {name or 'not given'}. Roles: {roles}. Skills: {skills}. "
        f"Must have: {must}. Years of experience: {years}. Places: {places}.\n"
        f"Job title: {row.get('title')}. Company: {row.get('company') or 'not given'}. "
        f"Location: {row.get('location') or 'not given'}. Source: {row.get('source') or 'not given'}.\n"
        f"Job description: {body or 'not given'}\n"
        "Write the application email subject and body."
    )


def _json_string(raw: str) -> str:
    try:
        value = json.loads(f'"{raw}"')
        return str(value)
    except (TypeError, ValueError):
        return raw.replace('\\"', '"').replace("\\n", "\n")


def _parse_application(reply: str) -> tuple[str, str]:
    raw = str(reply or "")
    try:
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            subject = " ".join(str(loaded.get("subject") or "").split())
            body = str(loaded.get("body") or "").strip()
            if subject and body:
                return _one_line(subject, 160), body[:2000]
    except (TypeError, ValueError):
        pass
    subject_match = re.search(r'"subject"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
    body_match = re.search(r'"body"\s*:\s*"((?:[^"\\]|\\.)*)"', raw)
    subject = " ".join(_json_string(subject_match.group(1)).split())
    body = _json_string(body_match.group(1)).strip()
    if not subject or not body:
        raise ValueError("no application draft in the model reply")
    return _one_line(subject, 160), body[:2000]


def _template_application(
    profile: dict[str, Any], row: dict[str, Any], name: str
) -> tuple[str, str]:
    title = _one_line(row.get("title") or "the role", 90)
    company = _one_line(row.get("company") or "", 60)
    location = _one_line(row.get("location") or "", 60)
    subject = f"Application for {title}" + (f" at {company}" if company else "")
    skills = [
        skill
        for skill in (profile.get("must_have") or []) + (profile.get("skills") or [])
        if skill
    ]
    seen: list[str] = []
    for skill in skills:
        if skill.lower() not in {item.lower() for item in seen}:
            seen.append(skill)
    skills_text = ", ".join(seen[:4])
    years = int(profile.get("experience_years") or 0)
    experience = f"I have about {years} years of experience" if years else "I have hands-on experience"
    if skills_text:
        experience += f" with {skills_text}"
    where = f" in {location}" if location else ""
    greeting = f"Hello {company} team," if company else "Hello hiring team,"
    signoff = f"Best regards,\n{name}" if name else "Best regards"
    body = (
        f"{greeting}\n\n"
        f"I would like to apply for the {title} role{where}. {experience}. "
        "I believe my background fits this role, and I would be glad to talk about how I can help your team.\n\n"
        "I have attached my resume for your review.\n\n"
        f"{signoff}"
    )
    return _one_line(subject, 160), body[:2000]


def _build_application_draft(row: dict[str, Any], profile: dict[str, Any], settings: dict[str, Any]) -> dict[str, str]:
    """Ask the local model for the draft; use a plain template when it is offline."""
    name = _pinned_name()
    try:
        reply = _llm_chat(
            [
                {"role": "system", "content": APPLICATION_SYSTEM_PROMPT},
                {"role": "user", "content": _application_prompt(profile, row, name)},
            ],
            settings,
            task="job_draft",
        )
        subject, body = _parse_application(reply)
        source = "llm"
    except Exception as exc:  # noqa: BLE001 - offline model falls back to the template
        logger.info("Application draft used the template: %s", _one_line(exc, 120))
        subject, body = _template_application(profile, row, name)
        source = "template"
    return {"subject": subject, "body": body, "generated_by": source}


def _load_draft(text: Any) -> dict[str, str]:
    try:
        loaded = json.loads(str(text or ""))
    except (TypeError, ValueError):
        loaded = None
    if isinstance(loaded, dict) and str(loaded.get("body") or "").strip():
        return {
            "subject": str(loaded.get("subject") or "").strip(),
            "body": str(loaded.get("body") or "").strip(),
        }
    plain = str(text or "").strip()
    if not plain:
        raise JobHuntError("I don't have a draft for that job yet. Ask me to draft it first.")
    return {"subject": "Application", "body": plain}


def _first_paragraph(body: str) -> str:
    """Skip the greeting line and return a short first line for the read-back."""
    lines = [line.strip() for line in str(body or "").splitlines()]
    cleaned = [line for line in lines if line]
    if cleaned and re.match(r"^(hello|hi|dear)\b", cleaned[0], re.I) and len(cleaned) > 1:
        cleaned = cleaned[1:]
    first = cleaned[0] if cleaned else ""
    sentence = re.split(r"(?<=[.!?])\s+", first, maxsplit=1)[0]
    return _one_line(sentence, 180)


def _draft_summary(number: int, row: Any, draft: dict[str, str]) -> str:
    title = _one_line(row["title"], 90)
    company = str(row["company"] or "").strip()
    where = f" at {_one_line(company, 60)}" if company else ""
    subject = _one_line(draft.get("subject") or "Application", 160)
    first = _first_paragraph(draft.get("body") or "")
    return (
        f"Draft ready for job #{number}: {title}{where}."
        f" Subject: {subject}."
        f" First line: {first}"
    )


def draft_application(args: dict[str, Any]) -> str:
    ensure_tables()
    number = _job_number(args.get("job_number"))
    settings = _settings()
    with _connect() as db:
        row = _posting_by_number(db, number)
        existing = str(row["draft_message"] or "").strip()
        if existing and not args.get("refresh"):
            draft = _load_draft(existing)
        else:
            draft = _build_application_draft(dict(row), load_profile(), settings)
            with db:
                db.execute(
                    "UPDATE job_postings SET draft_message = ? WHERE id = ?",
                    (json.dumps(draft, ensure_ascii=False), row["id"]),
                )
    logger.info("Application draft ready for job %s (%s)", number, draft.get("generated_by", "saved"))
    summary = _draft_summary(number, row, draft)
    return (
        f"{summary} Say 'apply to this one' or cancel. "
        "I can save the draft for you, but I cannot submit the application."
    )


def get_application_draft(args: dict[str, Any]) -> str:
    """Internal: read the saved draft summary to build the approval question."""
    ensure_tables()
    number = _job_number(args.get("job_number"))
    with _connect() as db:
        row = _posting_by_number(db, number)
        draft = _load_draft(row["draft_message"])
    return _draft_summary(number, row, draft)


def _applications_dir(settings: dict[str, Any]) -> Path:
    raw = str(settings.get("applications_path") or "").strip()
    if raw:
        path = Path(os.path.expandvars(os.path.expanduser(raw)))
        if not path.is_absolute():
            path = ROOT / path
        return path
    return _excel_target(str(settings["excel_path"])).parent / "applications"


def _draft_filename(number: int, company: str, title: str) -> str:
    def slug(value: str, limit: int) -> str:
        cleaned = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
        return cleaned[:limit].strip("-") or "job"

    return f"job-{number:02d}-{slug(company, 24)}-{slug(title, 48)}.txt"


def confirm_application(args: dict[str, Any]) -> str:
    """Save the approved draft to a text file and mark the job shortlisted."""
    ensure_tables()
    number = _job_number(args.get("job_number"))
    settings = _settings()
    with _connect() as db:
        row = _posting_by_number(db, number)
        draft = _load_draft(row["draft_message"])
    path = _applications_dir(settings) / _draft_filename(number, str(row["company"] or ""), str(row["title"] or ""))
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"Job: {row['title']}",
        f"Company: {row['company'] or ''}",
        f"Location: {row['location'] or ''}",
        f"Source: {row['source'] or ''}",
        f"URL: {row['url'] or ''}",
        "",
        f"Subject: {draft.get('subject') or ''}",
        "",
        str(draft.get("body") or "").strip(),
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    with _connect() as db:
        db.execute(
            "UPDATE job_postings SET status = CASE WHEN status = 'found' THEN 'shortlisted' ELSE status END, "
            "last_contacted = ? WHERE id = ?",
            (_utc_now(), row["id"]),
        )
    logger.info("Approved application draft saved to %s for job %s", path, number)
    return (
        f"Saved the draft for job #{number} to {path} and marked it shortlisted. "
        "Open the job link and paste it yourself. I did not submit anything."
    )


def list_tracked(args: dict[str, Any]) -> str:
    ensure_tables()
    status = str(args.get("status") or "").strip().lower()
    if status and status not in STATUSES:
        raise JobHuntError("That status is not one I track.")
    if status:
        query = "SELECT * FROM job_postings WHERE status = ? ORDER BY rank LIMIT 30"
        params: tuple[Any, ...] = (status,)
    else:
        query = (
            "SELECT * FROM job_postings WHERE status != 'found' "
            "ORDER BY last_contacted DESC, rank LIMIT 30"
        )
        params = ()
    with _connect() as db:
        rows = db.execute(query, params).fetchall()
    if not rows:
        return "You have no tracked applications."
    parts = [f"{row['title']} ({row['status']})" for row in rows]
    return _one_line("Your tracked jobs: " + "; ".join(parts) + ".", 1500)


HANDLERS: dict[str, Callable[[dict[str, Any]], str]] = {
    "job_profile_save": save_profile,
    "job_profile_read": read_profile,
    "job_resume_load": load_resume,
    "job_search_start": start_search,
    "job_matches_list": list_matches,
    "job_status_set": set_status,
    "job_applications_list": list_tracked,
    "job_export_excel": export_excel,
    "job_apply_draft": draft_application,
    "job_draft_get": get_application_draft,
    "job_apply_confirm": confirm_application,
    "job_search_run": run_search,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "job_profile_save",
        "description": (
            "Save the user's job preferences: roles, locations, must-have and nice-to-have "
            "keywords, skills, words to skip, seniority, remote work, and how many days old "
            "a job may be. Say each one from what the user said. For a job hunt, read the "
            "resume once with job_resume_load first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "roles": {"type": "array", "items": {"type": "string"}, "description": "Job titles"},
                "locations": {"type": "array", "items": {"type": "string"}, "description": "Cities or Remote"},
                "must_have": {"type": "array", "items": {"type": "string"}, "description": "Required skills"},
                "nice_to_have": {"type": "array", "items": {"type": "string"}, "description": "Optional skills"},
                "skills": {"type": "array", "items": {"type": "string"}, "description": "Skills from the resume"},
                "exclude": {"type": "array", "items": {"type": "string"}, "description": "Words to skip in a title"},
                "seniority": {"type": "string", "description": "For example junior, mid, senior"},
                "experience_years": {"type": "integer", "description": "Years of work experience"},
                "notes": {"type": "string", "description": "Anything else"},
                "remote_ok": {"type": "boolean", "description": "Accept remote jobs"},
                "max_age_days": {"type": "integer", "description": "Oldest posting to accept, in days"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "job_profile_read",
        "description": "Read back the saved job profile in one short line.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "job_resume_load",
        "description": (
            "Read the resume file (PDF, DOCX or text), save its skills locally, and confirm. "
            "Use the configured path unless the user gives a new one."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Optional resume file path"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "job_search_start",
        "description": (
            "Start a wide job search across many public portals as a background job. It "
            "returns at once; say that it has started and never wait for it in the same "
            "turn. The search also writes an Excel sheet; say its path when the user asks, "
            "or call job_export_excel."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "roles": {"type": "array", "items": {"type": "string"}},
                "locations": {"type": "array", "items": {"type": "string"}},
                "portals": {"type": "array", "items": {"type": "string"}},
                "max_age_days": {"type": "integer"},
                "query": {"type": "string", "description": "Optional search phrase"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "job_matches_list",
        "description": (
            "Read the best matching jobs in rank order, with score, age and status. "
            "When the user asks for the matches, read the top few with their number."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "How many to read, up to 200"},
                "status": {"type": "string", "enum": list(STATUSES)},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "job_status_set",
        "description": (
            "Change the tracker status of one job in the list. Use it when the user says they "
            "shortlisted, applied to or were rejected for a job. It only records what the "
            "user did; never say you applied to a job, because you cannot submit one."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_number": {"type": "integer", "description": "The number of the job in the list"},
                "status": {"type": "string", "enum": list(STATUSES)},
                "notes": {"type": "string"},
            },
            "required": ["job_number", "status"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_applications_list",
        "description": "Read the jobs the user shortlisted, applied to, or was rejected for.",
        "inputSchema": {
            "type": "object",
            "properties": {"status": {"type": "string", "enum": list(STATUSES)}},
            "additionalProperties": False,
        },
    },
    {
        "name": "job_export_excel",
        "description": (
            "Write all current jobs to the Excel sheet and say where it is. The search already "
            "writes the sheet; use this to make it again after status changes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Optional folder or .xlsx path"}},
            "additionalProperties": False,
        },
    },
    {
        "name": "job_apply_draft",
        "description": (
            "Write a short application email draft for one job in the list from the resume "
            "profile, save it locally, and read the summary back. It never submits anything. "
            "Use it when the user says to apply to a job by number, and read the draft "
            "summary back to the user."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_number": {"type": "integer", "description": "The number of the job in the list"},
                "refresh": {"type": "boolean", "description": "Write a fresh draft even if one exists"},
            },
            "required": ["job_number"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_draft_get",
        "description": "Internal: read a job application draft summary for the approval question.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_number": {"type": "integer", "description": "The number of the job in the list"},
            },
            "required": ["job_number"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_apply_confirm",
        "description": (
            "Save an approved application draft for one job to a text file and mark the job "
            "shortlisted. Call job_apply_draft first. Call it only after the user clearly "
            "says 'apply to this one' or yes. It never submits an application."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_number": {"type": "integer", "description": "The number of the job in the list"},
            },
            "required": ["job_number"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_search_run",
        "description": "Internal: the background worker body for a job search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "roles": {"type": "array", "items": {"type": "string"}},
                "locations": {"type": "array", "items": {"type": "string"}},
                "must_have": {"type": "array", "items": {"type": "string"}},
                "portals": {"type": "array", "items": {"type": "string"}},
                "max_age_days": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    },
]


def _ok(text: str) -> dict[str, Any]:
    return {
        "ok": True,
        "result": text,
        "error": None,
        "content": [{"type": "text", "text": text}],
        "isError": False,
    }


def _fail(text: str) -> dict[str, Any]:
    return {
        "ok": False,
        "result": None,
        "error": text,
        "content": [{"type": "text", "text": text}],
        "isError": True,
    }


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        return _fail(f"I don't have a tool called {name!r}.")
    try:
        return _ok(handler(arguments))
    except JobHuntError as exc:
        return _fail(str(exc))
    except Exception:  # a tool must never kill the server
        logger.exception("Job tool %s failed", name)
        return _fail("Something went wrong with the job list. Let me try again.")


def handle_message(message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": str(
                    message.get("params", {}).get("protocolVersion") or "2024-11-05"
                ),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "hippo-job-hunt", "version": "1.1"},
            },
        }
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = message.get("params") or {}
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32602, "message": "arguments must be an object"},
            }
        return {"jsonrpc": "2.0", "id": request_id, "result": call_tool(name, arguments)}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if request_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32601, "message": f"Unknown method {method}"},
    }


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    ensure_tables()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        response = handle_message(message)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
