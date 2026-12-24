"""Checks for the job-hunt MCP server: throwaway files, no network.

Run with ``./.venv/Scripts/python.exe test_job_hunt_server.py``.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TEMP_DIR = Path(tempfile.mkdtemp(prefix="hippo-job-hunt-"))
os.environ["HIPO_JOB_HUNT_DB"] = str(TEMP_DIR / "hippo.db")
os.environ["HIPO_JOB_EXCEL"] = str(TEMP_DIR / "jobs.xlsx")
os.environ["HIPO_JOB_RESUME"] = ""
# The local model is off in these tests unless one test turns it on.
os.environ["HIPO_JOB_LLM_SCORING"] = "0"

from mcp_servers import job_hunt_server as server  # noqa: E402
from mcp_servers import job_portals  # noqa: E402

TODAY = "2026-12-14"


def call(name: str, **arguments: object) -> str:
    reply = server.call_tool(name, {"name": name, **arguments})
    assert reply["ok"], reply
    return str(reply["result"])


def failing(name: str, **arguments: object) -> dict:
    return server.call_tool(name, dict(arguments))


def posting(**values: object) -> job_portals.Posting:
    base = dict(
        source="remoteok",
        title="Data Scientist",
        company="Acme",
        location="Hyderabad",
        url="https://example.com/1",
        posted_at=TODAY,
        description="Python, SQL and machine learning.",
        tags=["python"],
    )
    base.update(values)
    return job_portals.Posting(**base)  # type: ignore[arg-type]


def test_profile_is_saved_and_encrypted() -> None:
    text = call(
        "job_profile_save",
        roles=["data scientist"],
        locations=["Hyderabad"],
        must_have=["python"],
        max_age_days=21,
    )
    assert "Saved your job profile" in text
    assert "21 days" in text

    line = call("job_profile_read")
    assert "data scientist" in line and "python" in line

    with sqlite3.connect(server.DB_PATH) as db:
        stored = db.execute("SELECT payload FROM job_profile WHERE id = 1").fetchone()[0]
    assert "python" not in stored.lower(), "the profile must not sit in plain text"
    if os.name == "nt":
        assert stored.startswith("dpapi:"), stored[:12]


def test_resume_is_read_and_its_skills_are_kept() -> None:
    resume = TEMP_DIR / "resume.txt"
    resume.write_text(
        "Data analyst with Python, SQL, Power BI and Excel. Built dashboards and "
        "pipelines with Airflow. AWS certified. Strong communication.",
        encoding="utf-8",
    )
    text = call("job_resume_load", path=str(resume))
    assert "Read your resume" in text
    assert "python" in text.lower() and "sql" in text.lower()
    profile = server.load_profile()
    assert "python" in profile["skills"] and "power bi" in profile["skills"]


def test_assess_filters_age_place_and_words() -> None:
    profile = dict(server.EMPTY_PROFILE)
    profile.update(
        {
            "roles": ["data scientist"],
            "locations": ["Hyderabad"],
            "must_have": ["python"],
            "skills": ["sql"],
            "max_age_days": 14,
            "remote_ok": False,
        }
    )
    keep, score, reasons = server.assess(
        posting(posted_at=TODAY, description="Python and SQL").to_dict(), profile
    )
    assert keep and score > 5 and "must: python" in "; ".join(reasons)

    keep_old, _, reasons_old = server.assess(
        posting(posted_at="2026-11-01").to_dict(), profile
    )
    assert not keep_old and "too old" in reasons_old[0]

    keep_place, _, reasons_place = server.assess(
        posting(location="Pune", title="Data Scientist", description="Python").to_dict(), profile
    )
    assert not keep_place and "outside your places" in reasons_place[0]

    keep_remote, _, reasons_remote = server.assess(
        posting(location="Remote", posted_at="", description="Python").to_dict(), profile
    )
    assert not keep_remote and "remote" in reasons_remote[0]

    profile_exclude = dict(profile, exclude=["manager"])
    keep_excluded, _, _ = server.assess(
        posting(title="Data Science Manager", description="Python").to_dict(), profile_exclude
    )
    assert not keep_excluded


def test_search_stores_ranked_jobs_and_writes_excel() -> None:
    fake = [
        posting(url="https://a.example.com/1", title="Data Scientist", posted_at=TODAY),
        # Same job from a second portal: de-duplicated.
        posting(url="https://b.example.com/1", source="indeed", title="Data Scientist",
                company="Acme", posted_at=TODAY),
        posting(url="https://c.example.com/2", title="Senior Data Scientist",
                company="Beta", posted_at="2026-12-12", description="Python and ML."),
        posting(url="https://d.example.com/3", title="Data Scientist", company="Gamma",
                location="Pune", posted_at=TODAY),
        posting(url="https://e.example.com/4", title="Data Scientist", company="Old Co",
                posted_at="2026-10-01"),
        posting(url="https://f.example.com/5", title="Sous Chef", company="Kitchen",
                posted_at=TODAY, description="Cooking."),
    ]

    def fake_discover(query, **kwargs) -> tuple[list, list]:
        return fake, []

    original = job_portals.discover
    job_portals.discover = fake_discover  # type: ignore[assignment]
    try:
        payload = json.loads(call("job_search_run", query="data scientist jobs in Hyderabad"))
    finally:
        job_portals.discover = original  # type: ignore[assignment]

    assert payload["ok"] is True, payload
    assert payload["count"] == 2, payload
    titles = [match["title"] for match in payload["matches"]]
    assert titles == ["Data Scientist", "Senior Data Scientist"], titles
    assert payload["excel"] and Path(payload["excel"]).is_file()

    from openpyxl import load_workbook

    book = load_workbook(payload["excel"])
    sheet = book["Jobs"]
    assert sheet.max_row == 3, sheet.max_row
    assert sheet.cell(row=2, column=1).value == 1
    assert "Hippo job list" in str(book["Summary"]["A1"].value)
    assert "Big tech" in book.sheetnames


def test_search_keeps_a_tracked_status() -> None:
    change = call("job_status_set", job_number=1, status="shortlisted")
    assert "shortlisted" in change

    fake = [posting(url="https://a.example.com/1", title="Data Scientist", posted_at=TODAY)]

    def fake_discover(query, **kwargs) -> tuple[list, list]:
        return fake, []

    original = job_portals.discover
    job_portals.discover = fake_discover  # type: ignore[assignment]
    try:
        call("job_search_run", query="again")
    finally:
        job_portals.discover = original  # type: ignore[assignment]

    with sqlite3.connect(server.DB_PATH) as db:
        status = db.execute(
            "SELECT status FROM job_postings WHERE url = 'https://a.example.com/1'"
        ).fetchone()[0]
    assert status == "shortlisted", status


def test_list_and_tracker_read_the_postings() -> None:
    text = call("job_matches_list", limit=5)
    assert text.startswith("1. Data Scientist")
    assert "Score" in text

    tracked = call("job_applications_list")
    assert "shortlisted" in tracked

    bad = failing("job_status_set", job_number=1, status="offer")
    assert not bad["ok"]

    exported = call("job_export_excel")
    assert "Wrote 1 job to" in exported


def test_a_full_outage_reports_and_keeps_the_last_list() -> None:
    def offline(query, *, portals=None, **kwargs) -> tuple[list, list]:
        return [], [f"{name} did not answer" for name in (portals or [])]

    original = job_portals.discover
    job_portals.discover = offline  # type: ignore[assignment]
    try:
        payload = json.loads(call("job_search_run", query="data scientist"))
    finally:
        job_portals.discover = original  # type: ignore[assignment]

    assert payload["ok"] is False
    assert "internet" in payload["summary"]
    assert "last list" in payload["summary"]
    assert "Data Scientist" in call("job_matches_list")


def test_search_leads_read_search_results() -> None:
    """The lead reader keeps only posting links, in title order."""
    answer = "\n".join(
        [
            "1. Data Scientist - Acme - Hyderabad | LinkedIn",
            "https://in.linkedin.com/jobs/view/123",
            "2. Data Scientist hiring now | Naukri.com",
            "https://www.naukri.com/job-listings-xyz",
            "3. A blog about data science careers",
            "https://example.com/blog/data-science",
        ]
    )

    def fake_search_web(call: dict) -> str:
        return answer

    original = job_portals.search_web
    job_portals.search_web = fake_search_web  # type: ignore[assignment]
    try:
        rows = job_portals._web_leads({"query": "data scientist Hyderabad", "place": ""})
    finally:
        job_portals.search_web = original  # type: ignore[assignment]

    assert len(rows) == 2, rows
    assert rows[0].source == "linkedin" and rows[0].company == "Acme"
    assert rows[1].source == "naukri" and rows[1].url.endswith("xyz")
    assert all(row.posted_at == "" for row in rows)


def test_internal_runner_tool_is_not_in_the_voice_catalogue() -> None:
    import orchestrator.voice_tools as voice

    # The model only sees the mcplink gateway (voice.TOOLS); the full
    # internal catalogue lives in voice.ALL_TOOLS.
    names = [tool["name"] for tool in voice.ALL_TOOLS]
    assert "job_search_run" not in names
    for name in ("job_search_start", "job_resume_load", "job_export_excel"):
        assert name in names, name


def test_resume_roles_skills_and_experience_fit() -> None:
    text = (
        "Senior Software Engineer with 3+ years of experience specializing in Data "
        "and AI systems. Skills: Python, Java, Spring Boot, FastAPI, GCP, Airflow, "
        "Kafka, PySpark, PyTorch, LangGraph, MCP servers, SQL, Docker, Kubernetes."
    )
    skills = server.resume_skills(text)
    roles = server.infer_roles(text, skills)
    assert roles[0] == "software engineer", roles
    assert "machine learning engineer" in roles and "data engineer" in roles, roles
    assert server.infer_years(text) == 3
    assert "spring boot" in skills and "langgraph" in skills

    profile = dict(server.EMPTY_PROFILE)
    profile.update(
        {
            "roles": roles,
            "locations": ["Hyderabad"],
            "must_have": ["python", "gcp", "kafka"],
            "skills": skills,
            "experience_years": 3,
            "max_age_days": 14,
            "remote_ok": True,
        }
    )
    keep, score, reasons = server.assess(
        posting(
            title="Senior Data Engineer",
            posted_at=TODAY,
            description="Python, GCP, Kafka and Airflow pipelines.",
        ).to_dict(),
        profile,
    )
    assert keep and score > 8, (keep, score, reasons)

    keep_phd, _, reasons_phd = server.assess(
        posting(title="Data Scientist (PhD only)", description="Python and SQL").to_dict(),
        profile,
    )
    assert not keep_phd and "PhD" in reasons_phd[0]

    keep_years, _, reasons_years = server.assess(
        posting(title="Data Engineer (8+ years)", description="Python and GCP").to_dict(),
        profile,
    )
    assert not keep_years and "years" in reasons_years[0]

    keep_fresher, _, _ = server.assess(
        posting(title="Automation Testing Engineer - Fresher", description="Python").to_dict(),
        profile,
    )
    assert not keep_fresher


def test_discover_sends_every_role_and_dedupes() -> None:
    calls: list[str] = []

    def fake_portal(query: dict) -> list:
        calls.append(str(query.get("role")))
        return [
            posting(url=f"https://x.example.com/{len(calls)}", title=f"{query.get('role')} role"),
            posting(url="https://x.example.com/shared", title="Same job from two roles"),
        ]

    job_portals.JSON_PORTALS["fake_search"] = fake_portal  # type: ignore[assignment]
    job_portals.SEARCH_PORTALS = (*job_portals.SEARCH_PORTALS, "fake_search")
    try:
        rows, problems = job_portals.discover(
            "software engineer",
            place="Hyderabad",
            queries=["data engineer", "machine learning engineer", "data engineer"],
            portals=["fake_search"],
            per_portal_limit=30,
        )
    finally:
        job_portals.JSON_PORTALS.pop("fake_search", None)
    assert not problems, problems
    assert calls == ["software engineer", "data engineer", "machine learning engineer"], calls
    # Each role adds one new row; the shared URL appears once only.
    assert len(rows) == 4, [row.url for row in rows]


def test_bigtech_feeds_and_undated_google_jobs() -> None:
    for name in ("amazon", "microsoft", "google", "workday"):
        assert name in job_portals.JSON_PORTALS, name

    profile = dict(server.EMPTY_PROFILE)
    profile.update(
        {
            "roles": ["software engineer"],
            "locations": ["Hyderabad"],
            "must_have": ["python"],
            "skills": ["python", "java"],
            "max_age_days": 14,
            "remote_ok": True,
        }
    )
    keep, score, reasons = server.assess(
        posting(
            source="google",
            title="Senior Software Engineer, AI",
            location="Hyderabad, Telangana, India",
            posted_at="",
            description="",
        ).to_dict(),
        profile,
        require_posted_date=True,
    )
    assert keep and score > 4, (keep, score, reasons)

    keep_undated, _, reasons_undated = server.assess(
        posting(source="web_leads", title="Software Engineer", location="Hyderabad", posted_at="").to_dict(),
        profile,
        require_posted_date=True,
    )
    assert not keep_undated and "no posting date" in reasons_undated[0]
    assert job_portals._long_date("December  4, 2026") == "2026-12-04"
    assert job_portals._relative_date("Posted 8 Days Ago")


def test_bigtech_parsers_offline() -> None:
    def fake_get(url: str, **kwargs: object) -> object:
        if "amazon.jobs" in url:
            return {
                "jobs": [
                    {
                        "title": "Software Engineer",
                        "job_path": "/en/jobs/1/software-engineer",
                        "normalized_location": "Hyderabad, Telangana, IND",
                        "posted_date": "December  4, 2026",
                        "description": "<b>Python</b> and AWS.",
                    }
                ]
            }
        if "apply.careers.microsoft.com" in url:
            return {
                "data": {
                    "positions": [
                        {
                            "name": "Senior Software Engineer",
                            "locations": ["India, Telangana, Hyderabad"],
                            "postedTs": 1795868843,
                            "department": "Software Engineering",
                            "workLocationOption": "onsite",
                            "positionUrl": "/careers/job/123",
                        }
                    ]
                }
            }
        if "myworkdayjobs.com" in url:
            return {
                "total": 1,
                "jobPostings": [
                    {
                        "title": "Software Engineering MTS",
                        "locationsText": "India - Hyderabad",
                        "postedOn": "Posted 2 Days Ago",
                        "externalPath": "/job/India---Hyderabad/MTS_JR1",
                    }
                ],
            }
        raise AssertionError(url)

    google_html = (
        '<ul><li class="lLd3Je" ssk="18:109223381965906630">'
        '<a href="/about/careers/applications/jobs/results/109223381965906630-x">'
        '<h3 class="QJPWVe">Software Engineer, Cloud</h3>'
        '<i>place</i><span class="r0wTof">Hyderabad, Telangana, India</span>'
        '<i>corporate_fare</i><span>Google</span>'
        '<span class="wVSTAb">Mid</span></a></li></ul>'
    )

    original_get = job_portals._get_json
    original_text = job_portals._http_text
    original_microsoft = job_portals._microsoft_fetch
    job_portals._get_json = fake_get  # type: ignore[assignment]
    job_portals._http_text = lambda url, **kwargs: google_html  # type: ignore[assignment]
    job_portals._microsoft_fetch = lambda url: fake_get(url)  # type: ignore[assignment]
    try:
        amazon = job_portals._amazon({"role": "software engineer", "place": "Hyderabad", "limit": 5, "settings": {}})
        microsoft = job_portals._microsoft({"role": "software engineer", "place": "Hyderabad", "limit": 5, "settings": {}})
        google = job_portals._google({"role": "software engineer", "place": "Hyderabad", "limit": 5, "settings": {}})
        workday = job_portals._workday(
            {
                "roles": ["software engineer"],
                "place": "Hyderabad",
                "limit": 30,
                "settings": {
                    "india_only": True,
                    "workday_companies": [
                        {"tenant": "salesforce", "wd": "wd12", "site": "External_Career_Site", "name": "Salesforce"}
                    ],
                },
            }
        )
    finally:
        job_portals._get_json = original_get  # type: ignore[assignment]
        job_portals._http_text = original_text  # type: ignore[assignment]
        job_portals._microsoft_fetch = original_microsoft  # type: ignore[assignment]

    assert amazon and amazon[0].company == "Amazon" and amazon[0].posted_at == "2026-12-04"
    assert "amazon.jobs/en/jobs/1" in amazon[0].url
    assert microsoft and microsoft[0].company == "Microsoft"
    assert microsoft[0].url.endswith("/careers/job/123")
    assert google and google[0].company == "Google" and google[0].location.startswith("Hyderabad")
    assert workday and workday[0].company == "Salesforce"
    assert "salesforce.wd12.myworkdayjobs.com" in workday[0].url


def test_llm_scores_top_candidates_and_reranks() -> None:
    fake = [
        posting(url="https://g.example.com/10", title="Data Scientist", company="Acme",
                posted_at=TODAY, description="Python and SQL."),
        posting(url="https://h.example.com/11", title="Senior Data Scientist", company="Beta",
                posted_at=TODAY, description="Python and machine learning."),
    ]

    def fake_discover(query, **kwargs) -> tuple[list, list]:
        return fake, []

    def fake_llm(messages: list[dict], settings: dict) -> str:
        prompt = messages[-1]["content"]
        if "Beta" in prompt:
            return '{"score": 92, "why": "Strong ML fit at Beta."}'
        return '{"score": 41, "why": "Only a basic Python role."}'

    original_discover = job_portals.discover
    original_chat = server._llm_chat
    job_portals.discover = fake_discover  # type: ignore[assignment]
    server._llm_chat = fake_llm  # type: ignore[assignment]
    os.environ["HIPO_JOB_LLM_SCORING"] = "1"
    try:
        payload = json.loads(call("job_search_run", query="data scientist in Hyderabad"))
    finally:
        job_portals.discover = original_discover  # type: ignore[assignment]
        server._llm_chat = original_chat  # type: ignore[assignment]
        os.environ["HIPO_JOB_LLM_SCORING"] = "0"

    assert payload["ok"] is True, payload
    assert payload["ai_scored"] == 2, payload
    assert payload["matches"][0]["title"] == "Senior Data Scientist", payload["matches"]
    assert payload["matches"][0]["ai_score"] == 92
    assert "Beta" in payload["matches"][0]["ai_why"]

    with sqlite3.connect(server.DB_PATH) as db:
        row = db.execute(
            "SELECT ai_score, ai_why FROM job_postings WHERE url = 'https://h.example.com/11'"
        ).fetchone()
    assert row and row[0] == 92 and "Beta" in row[1], row

    from openpyxl import load_workbook

    book = load_workbook(payload["excel"])
    sheet = book["Jobs"]
    headers = [sheet.cell(row=1, column=col).value for col in range(1, sheet.max_column + 1)]
    assert "AI score" in headers and "AI fit" in headers, headers
    score_col = headers.index("AI score") + 1
    fit_col = headers.index("AI fit") + 1
    rows = [
        (sheet.cell(row=r, column=score_col).value, sheet.cell(row=r, column=fit_col).value)
        for r in range(2, sheet.max_row + 1)
    ]
    assert any(score == 92 and "Beta" in str(why) for score, why in rows), rows


def test_scoring_keeps_keyword_order_when_the_model_is_offline() -> None:
    fake = [
        posting(url="https://i.example.com/12", title="Data Scientist", company="Acme",
                posted_at=TODAY, description="Python and SQL."),
    ]

    def fake_discover(query, **kwargs) -> tuple[list, list]:
        return fake, []

    def offline_llm(messages: list[dict], settings: dict) -> str:
        raise OSError("connection refused")

    original_discover = job_portals.discover
    original_chat = server._llm_chat
    job_portals.discover = fake_discover  # type: ignore[assignment]
    server._llm_chat = offline_llm  # type: ignore[assignment]
    os.environ["HIPO_JOB_LLM_SCORING"] = "1"
    try:
        payload = json.loads(call("job_search_run", query="data scientist in Hyderabad"))
    finally:
        job_portals.discover = original_discover  # type: ignore[assignment]
        server._llm_chat = original_chat  # type: ignore[assignment]
        os.environ["HIPO_JOB_LLM_SCORING"] = "0"

    assert payload["ok"] is True and payload["count"] == 1, payload
    assert payload["ai_scored"] == 0, payload
    assert payload["matches"][0]["ai_score"] is None


def test_application_draft_is_read_back_and_confirmed_to_a_file() -> None:
    with sqlite3.connect(server.DB_PATH) as db:
        row = db.execute(
            "SELECT title, company, url FROM job_postings ORDER BY rank, id LIMIT 1"
        ).fetchone()
    assert row is not None
    title, _company, url = row

    def fake_llm(messages: list[dict], settings: dict) -> str:
        assert "application" in messages[0]["content"].lower()
        return json.dumps(
            {
                "subject": f"Application for {title}",
                "body": (
                    f"Hello team,\n\nI would like to apply for the {title} role. "
                    "My skills match the posting well.\n\nBest regards"
                ),
            }
        )

    original_chat = server._llm_chat
    server._llm_chat = fake_llm  # type: ignore[assignment]
    try:
        summary = call("job_apply_draft", job_number=1)
    finally:
        server._llm_chat = original_chat  # type: ignore[assignment]
    assert "Draft ready for job #1" in summary, summary
    assert f"Application for {title}" in summary, summary
    assert "Say 'apply to this one' or cancel." in summary
    assert "cannot submit" in summary

    internal = call("job_draft_get", job_number=1)
    assert internal.startswith("Draft ready for job #1"), internal

    # With the model offline, a plain template still gives a usable draft.
    def offline_llm(messages: list[dict], settings: dict) -> str:
        raise OSError("connection refused")

    server._llm_chat = offline_llm  # type: ignore[assignment]
    try:
        fallback = call("job_apply_draft", job_number=1, refresh=True)
    finally:
        server._llm_chat = original_chat  # type: ignore[assignment]
    assert "Draft ready for job #1" in fallback, fallback
    assert "I would like to apply" in fallback, fallback

    confirmed = call("job_apply_confirm", job_number=1)
    assert "did not submit" in confirmed, confirmed
    assert "shortlisted" in confirmed, confirmed

    files = list((TEMP_DIR / "applications").glob("job-01-*.txt"))
    assert len(files) == 1, files
    text = files[0].read_text(encoding="utf-8")
    assert title in text and url in text and "Subject:" in text, text

    with sqlite3.connect(server.DB_PATH) as db:
        status, draft = db.execute(
            "SELECT status, draft_message FROM job_postings ORDER BY rank, id LIMIT 1"
        ).fetchone()
    assert status == "shortlisted", status
    assert "I would like to apply" in (draft or ""), draft

    missing = failing("job_apply_confirm", job_number=999)
    assert not missing["ok"]
    no_draft = failing("job_apply_confirm", job_number=998)
    assert not no_draft["ok"]


def main() -> None:
    try:
        test_profile_is_saved_and_encrypted()
        test_resume_is_read_and_its_skills_are_kept()
        test_assess_filters_age_place_and_words()
        test_search_stores_ranked_jobs_and_writes_excel()
        test_search_keeps_a_tracked_status()
        test_list_and_tracker_read_the_postings()
        test_a_full_outage_reports_and_keeps_the_last_list()
        test_search_leads_read_search_results()
        test_internal_runner_tool_is_not_in_the_voice_catalogue()
        test_resume_roles_skills_and_experience_fit()
        test_discover_sends_every_role_and_dedupes()
        test_bigtech_feeds_and_undated_google_jobs()
        test_bigtech_parsers_offline()
        test_llm_scores_top_candidates_and_reranks()
        test_scoring_keeps_keyword_order_when_the_model_is_offline()
        test_application_draft_is_read_back_and_confirmed_to_a_file()
    finally:
        shutil.rmtree(TEMP_DIR, ignore_errors=True)
    print("job hunt server checks passed")


if __name__ == "__main__":
    main()
