#!/usr/bin/env python3
"""Public job-portal readers for the Hippo job hunt.

Every portal here is read-only and public:

- JSON job boards with an open API: Remote OK, Remotive, Arbeitnow, Jobicy and
  Himalayas. Each one gives individual postings with a date, so recency and fit
  can be scored.
- The Shine public search page is read directly: it is plain HTML with every
  job card in it, so no login is needed. Naukri and TimesJobs build their pages
  in the browser (JavaScript), so a plain request gets an empty shell and they
  are **not** read. For LinkedIn, Indeed, Naukri and the rest, Hippo asks the
  public search engine for pages on that board and treats each result as one
  individual posting lead. A lead has a title, company, place and link, but
  usually no description and no date.
- Company career boards from a configured list: Greenhouse, Lever and Ashby
  publish a free public API per company. The tokens live in the ``companies``
  setting, so the search stays read-only and never touches a portal that
  forbids automated access.

Nothing posts, signs in or applies. One request at a time per domain, with the
same 15 s spacing and 24 h cache the web tools use.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import os
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from bs4 import BeautifulSoup

from mcp_servers.web_search_server import USER_AGENT, _rate_limit, _ssl_context, search_web
from orchestrator import ext_store

logger = logging.getLogger("hippo.job_portals")

MAX_DESCRIPTION_CHARS = 6000
HTTP_TIMEOUT_SECONDS = 20.0
# Job boards get a shorter gap than web pages: a wide search asks several
# role queries from the same board in one run, and every board is read-only.
JOB_RATE_LIMIT_SECONDS = 1.5


@dataclass
class Posting:
    """One individual job, from one portal."""

    source: str
    title: str
    company: str = ""
    location: str = ""
    url: str = ""
    posted_at: str = ""  # ISO date (YYYY-MM-DD) when the portal gives one
    description: str = ""
    tags: list[str] = field(default_factory=list)
    salary: str = ""
    remote: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _html_text(value: Any) -> str:
    raw = str(value or "")
    if not raw:
        return ""
    if "<" in raw:
        soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        raw = soup.get_text("\n", strip=True)
    raw = html.unescape(raw)
    text = " ".join(" ".join(line.split()) for line in raw.splitlines() if line.strip())
    return text[:MAX_DESCRIPTION_CHARS]


def _iso_date(value: Any) -> str:
    """Accept an ISO string or a Unix stamp and return YYYY-MM-DD, else ''."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    text = str(value).strip()
    if text.isdigit():
        try:
            return datetime.fromtimestamp(float(text), tz=timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    match = re.match(r"(\d{4}-\d{2}-\d{2})", text)
    return match.group(1) if match else ""


def _long_date(value: Any) -> str:
    """Accept a date like "December  4, 2026" and return YYYY-MM-DD."""
    cleaned = " ".join(str(value or "").split())
    if not cleaned:
        return ""
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return _iso_date(cleaned)


def _relative_date(text: str) -> str:
    """Turn "3 days ago" or "few hours ago" into YYYY-MM-DD, else ''."""
    text = _text(text).lower()
    if not text:
        return ""
    now = datetime.now(timezone.utc)
    if "today" in text or "just now" in text or "few hours" in text:
        return now.strftime("%Y-%m-%d")
    if "yesterday" in text:
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")
    match = re.search(r"(\d+)\s*\+?\s*(minute|hour|day|week|month)", text)
    if not match:
        return ""
    amount = int(match.group(1))
    days = {
        "minute": 0,
        "hour": 0,
        "day": amount,
        "week": amount * 7,
        "month": amount * 30,
    }.get(match.group(2), 0)
    return (now - timedelta(days=days)).strftime("%Y-%m-%d")


def _get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: dict[str, Any] | None = None,
    interval: float | None = None,
    retries: int = 0,
) -> Any:
    """Read one portal answer, as GET or JSON POST.

    A board feed can pass 2 MB, so the cap is 12 MB. A 429 or 503 answer is
    retried after a short pause, because career sites throttle bursts.
    """
    host = urllib.parse.urlsplit(url).hostname or ""
    pause = JOB_RATE_LIMIT_SECONDS if interval is None else interval
    body = json.dumps(data).encode("utf-8") if data is not None else None
    method = "POST" if body is not None else "GET"
    for attempt in range(retries + 1):
        _rate_limit(host, pause)
        request = urllib.request.Request(
            url,
            data=body,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})},
            method=method,
        )
        try:
            with urllib.request.urlopen(
                request, timeout=HTTP_TIMEOUT_SECONDS, context=_ssl_context()
            ) as response:
                raw = response.read(12 * 1024 * 1024)
                charset = response.headers.get_content_charset() or "utf-8"
            return json.loads(raw.decode(charset, errors="replace"))
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 503) and attempt < retries:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait = float(retry_after) if retry_after else 3.0 * (attempt + 1)
                except (TypeError, ValueError):
                    wait = 3.0 * (attempt + 1)
                logger.info("Portal %s asked to wait; retrying in %.0fs", host, min(wait, 10.0))
                time.sleep(min(wait, 10.0))
                continue
            raise RuntimeError(f"the portal answered with error {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("the portal did not answer") from exc
    raise RuntimeError("the portal did not answer")


def _tags(value: Any) -> list[str]:
    if isinstance(value, list):
        items = value
    elif isinstance(value, str):
        items = re.split(r"[,;|]", value)
    else:
        items = []
    out: list[str] = []
    for item in items:
        text = _text(item)[:40]
        if text and text.lower() not in {seen.lower() for seen in out}:
            out.append(text)
    return out[:20]


# ---------------------------------------------------------------------------
# JSON job boards
# ---------------------------------------------------------------------------

def _remoteok(query: dict[str, Any]) -> list[Posting]:
    payload = _get_json("https://remoteok.com/api")
    rows = payload if isinstance(payload, list) else []
    postings: list[Posting] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("position"):
            continue
        url = str(row.get("url") or row.get("apply_url") or "")
        postings.append(
            Posting(
                source="remoteok",
                title=_text(row.get("position"))[:160],
                company=_text(row.get("company"))[:120],
                location=_text(row.get("location")) or "Remote",
                url=url,
                posted_at=_iso_date(row.get("date") or row.get("epoch")),
                description=_html_text(row.get("description")),
                tags=_tags(row.get("tags")),
                salary=_salary(row.get("salary_min"), row.get("salary_max")),
                remote=True,
            )
        )
    return postings


def _remotive(query: dict[str, Any]) -> list[Posting]:
    params = {"limit": int(query.get("limit") or 60)}
    role = _text(query.get("role") or query.get("query") or "")
    if role:
        params["search"] = role[:80]
    payload = _get_json(
        "https://remotive.com/api/remote-jobs?" + urllib.parse.urlencode(params)
    )
    rows = payload.get("jobs") if isinstance(payload, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        postings.append(
            Posting(
                source="remotive",
                title=_text(row.get("title"))[:160],
                company=_text(row.get("company_name"))[:120],
                location=_text(row.get("candidate_required_location")) or "Remote",
                url=str(row.get("url") or ""),
                posted_at=_iso_date(row.get("publication_date")),
                description=_html_text(row.get("description")),
                tags=_tags(row.get("tags")),
                salary=_text(row.get("salary")),
                remote=True,
            )
        )
    return postings


def _arbeitnow(query: dict[str, Any]) -> list[Posting]:
    payload = _get_json("https://www.arbeitnow.com/api/job-board-api")
    rows = payload.get("data") if isinstance(payload, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        postings.append(
            Posting(
                source="arbeitnow",
                title=_text(row.get("title"))[:160],
                company=_text(row.get("company_name"))[:120],
                location=_text(row.get("location")),
                url=str(row.get("url") or ""),
                posted_at=_iso_date(row.get("created_at")),
                description=_html_text(row.get("description")),
                tags=_tags(row.get("tags")),
                remote=bool(row.get("remote")),
            )
        )
    return postings


def _jobicy(query: dict[str, Any]) -> list[Posting]:
    count = int(query.get("limit") or 50)
    payload = _get_json(f"https://jobicy.com/api/v2/remote-jobs?count={count}")
    rows = payload.get("jobs") if isinstance(payload, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("jobTitle"):
            continue
        postings.append(
            Posting(
                source="jobicy",
                title=_text(row.get("jobTitle"))[:160],
                company=_text(row.get("companyName"))[:120],
                location=_text(row.get("jobGeo")) or "Remote",
                url=str(row.get("url") or ""),
                posted_at=_iso_date(row.get("pubDate")),
                description=_html_text(row.get("jobExcerpt") or row.get("jobDescription")),
                tags=_tags(row.get("jobIndustry")),
                salary=_salary(row.get("annualSalaryMin"), row.get("annualSalaryMax")),
                remote=True,
            )
        )
    return postings


def _himalayas(query: dict[str, Any]) -> list[Posting]:
    payload = _get_json("https://himalayas.app/jobs/api?limit=100")
    rows = payload.get("jobs") if isinstance(payload, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        places = row.get("locationRestrictions")
        location = ", ".join(str(item) for item in places) if isinstance(places, list) else ""
        postings.append(
            Posting(
                source="himalayas",
                title=_text(row.get("title"))[:160],
                company=_text(row.get("companyName"))[:120],
                location=location[:120] or "Remote",
                url=str(row.get("applicationLink") or row.get("guid") or ""),
                posted_at=_iso_date(row.get("pubDate")),
                description=_html_text(row.get("description") or row.get("excerpt")),
                tags=_tags(row.get("categories")),
                remote=True,
            )
        )
    return postings


def _salary(low: Any, high: Any) -> str:
    parts = [_text(low), _text(high)]
    parts = [part for part in parts if part and part != "0"]
    return " - ".join(parts)[:80]


def _jsearch_row(row: Any) -> Posting | None:
    """Turn one JSearch listing into the common Posting shape."""
    if not isinstance(row, dict) or not row.get("job_title"):
        return None
    apply_link = str(row.get("job_apply_link") or "")
    if not apply_link:
        for option in row.get("apply_options") or []:
            if isinstance(option, dict) and option.get("apply_link"):
                apply_link = str(option["apply_link"])
                break
    location = _text(row.get("job_location"))
    if not location:
        location = ", ".join(
            part for part in (row.get("job_city"), row.get("job_state"), row.get("job_country")) if part
        )
    return Posting(
        source="jsearch",
        title=_text(row.get("job_title"))[:160],
        company=_text(row.get("employer_name"))[:120],
        location=location[:120],
        url=apply_link[:500],
        posted_at=_iso_date(row.get("job_posted_at_datetime_utc") or row.get("job_posted_at_timestamp")),
        description=_html_text(row.get("job_description")),
        tags=_tags(row.get("job_employment_types") or []),
        salary=_text(row.get("job_salary_string")),
        remote=bool(row.get("job_is_remote")),
    )


def _jsearch(query: dict[str, Any]) -> list[Posting]:
    """Licensed Google-for-Jobs leads. Off until the user adds a free key."""
    settings = query.get("settings") or {}
    api_key = str(settings.get("jsearch_api_key") or ext_store.get_env("JSEARCH_API_KEY", "")).strip()
    if not api_key:
        return []
    role = _text(query.get("query") or "jobs")
    place = _text(query.get("place"))
    country = str(settings.get("jsearch_country") or "in").strip().lower()
    searches = [{"query": _portal_query(role, place), "work_from_home": None}]
    if settings.get("remote_ok", True):
        # A second, remote-only read covers India-wide remote roles too.
        searches.append({"query": _portal_query(role, "India"), "work_from_home": "true"})
    postings: list[Posting] = []
    max_age = int(settings.get("max_age_days") or 30)
    fresh = "today" if max_age <= 1 else "3days" if max_age <= 3 else "week" if max_age <= 7 else "month"
    for wanted in searches:
        params = {
            "query": wanted["query"],
            "country": country,
            "language": "en",
            "date_posted": fresh,
        }
        if wanted["work_from_home"]:
            params["work_from_home"] = wanted["work_from_home"]
        try:
            payload = _get_json(
                "https://api.openwebninja.com/jsearch/search-v2?" + urllib.parse.urlencode(params),
                headers={"x-api-key": api_key},
            )
        except Exception:
            if postings:
                logger.info("JSearch remote read failed; keeping %d local postings", len(postings))
                break
            raise
        data = payload.get("data") if isinstance(payload, dict) else payload
        # search-v2 wraps the list: {"data": {"jobs": [...], "cursor": ...}}.
        rows = data.get("jobs") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            continue
        seen = {item.url.rstrip("/").lower() for item in postings}
        for row in rows:
            posting = _jsearch_row(row)
            if posting is None or not posting.url:
                continue
            key = posting.url.rstrip("/").lower()
            if key in seen:
                continue
            seen.add(key)
            postings.append(posting)
    return postings


def _adzuna(query: dict[str, Any]) -> list[Posting]:
    """Adzuna has an India index, so it is the main local source with a key."""
    settings = query.get("settings") or {}
    app_id = str(settings.get("adzuna_app_id") or "").strip()
    app_key = str(settings.get("adzuna_app_key") or "").strip()
    if not app_id or not app_key:
        return []
    country = str(settings.get("adzuna_country") or "in").strip().lower()
    params = urllib.parse.urlencode(
        {
            "app_id": app_id,
            "app_key": app_key,
            "results_per_page": int(query.get("limit") or 50),
            "what": query.get("query") or "",
            "where": query.get("place") or "",
            "content-type": "application/json",
            "sort_by": "date",
            "max_days_old": max(1, min(int(settings.get("max_age_days") or 30), 30)),
        }
    )
    url = f"https://api.adzuna.com/v1/api/jobs/{country}/search/1?{params}"
    payload = _get_json(url)
    rows = payload.get("results") if isinstance(payload, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        area = row.get("location", {}).get("display_name") if isinstance(row.get("location"), dict) else ""
        postings.append(
            Posting(
                source="adzuna",
                title=_text(row.get("title"))[:160],
                company=_text((row.get("company") or {}).get("display_name"))[:120],
                location=_text(area)[:120],
                url=str(row.get("redirect_url") or ""),
                posted_at=_iso_date(row.get("created")),
                description=_html_text(row.get("description")),
                tags=_tags(row.get("category", {}).get("label") if isinstance(row.get("category"), dict) else []),
                salary=_salary(row.get("salary_min"), row.get("salary_max")),
                remote="remote" in _text(row.get("title")).lower(),
            )
        )
    return postings


def _weworkremotely(query: dict[str, Any]) -> list[Posting]:
    raw = _http_text("https://weworkremotely.com/categories/remote-programming-jobs.rss")
    soup = BeautifulSoup(raw, "xml")
    postings: list[Posting] = []
    for item in soup.find_all("item"):
        title = _text(item.title.get_text() if item.title else "")
        if not title:
            continue
        company = ""
        role = title
        if ":" in title:
            company, role = title.split(":", 1)
            company, role = company.strip(), role.strip()
        region = item.find("region")
        link = _text(item.link.get_text() if item.link else "")
        desc = item.find("description")
        postings.append(
            Posting(
                source="weworkremotely",
                title=role[:160],
                company=company[:120],
                location=_text(region.get_text() if region else "Remote")[:120] or "Remote",
                url=link[:500],
                posted_at=_iso_date(_text(item.pubDate.get_text() if item.pubDate else "")),
                description=_html_text(desc.get_text() if desc else ""),
                remote=True,
            )
        )
    return postings


def _jobspresso(query: dict[str, Any]) -> list[Posting]:
    """A public RSS feed of individual postings with a date and a place."""
    raw = _http_text("https://jobspresso.co/?feed=job_feed")
    soup = BeautifulSoup(raw, "xml")
    postings: list[Posting] = []
    for item in soup.find_all("item"):
        title = _text(item.title.get_text() if item.title else "")
        if not title:
            continue
        company = ""
        role = title
        if " at " in title:
            role, company = [part.strip() for part in title.split(" at ", 1)]
        elif ":" in title:
            company, role = [part.strip() for part in title.split(":", 1)]
        category = item.find("category")
        place = _text(category.get_text() if category else "")[:120]
        link = _text(item.link.get_text() if item.link else "")
        desc = item.find("description")
        postings.append(
            Posting(
                source="jobspresso",
                title=role[:160],
                company=company[:120],
                location=place or "Remote",
                url=link[:500],
                posted_at=_iso_date(_text(item.pubDate.get_text() if item.pubDate else "")),
                description=_html_text(desc.get_text() if desc else ""),
                remote="remote" in place.lower(),
            )
        )
    return postings


# ---------------------------------------------------------------------------
# Direct page reader: Shine (the big Indian board that serves plain HTML)
# ---------------------------------------------------------------------------


def _shine(query: dict[str, Any]) -> list[Posting]:
    """Read Shine's public search page. Every job card is in the HTML already."""
    role = _text(query.get("query") or "")
    place = _text(query.get("place"))
    slug = re.sub(r"[^a-z0-9]+", "-", f"{role} jobs {place}".lower()).strip("-")
    if not slug or slug == "jobs":
        return []
    raw = _http_text(
        "https://www.shine.com/job-search/" + slug,
        headers={"Accept-Language": "en-IN,en;q=0.9"},
    )
    soup = BeautifulSoup(raw, "lxml")
    postings: list[Posting] = []
    seen: set[str] = set()
    for card in soup.find_all("article", itemprop="itemListElement"):
        link = card.find("a", href=True)
        url = ""
        meta = card.find("meta", attrs={"itemprop": "url"})
        if meta and meta.get("content"):
            url = str(meta["content"])
        elif link:
            url = urllib.parse.urljoin("https://www.shine.com/", link["href"])
        title = _text(link.get_text() if link else "")
        if not url or not title:
            continue
        key = url.rstrip("/").lower()
        if key in seen:
            continue
        seen.add(key)
        company_el = card.find("span", class_=re.compile(r"^result-card_company"))
        posted_el = card.find("span", class_=re.compile(r"^result-card_posted"))
        location, salary = "", ""
        for item in card.find_all("span", class_=re.compile(r"^result-card_meta-item")):
            icon = item.find("use")
            kind = str(icon.get("href") or "") if icon else ""
            value_el = item.find("span", class_=re.compile(r"^result-card_meta-text"))
            value = _text(value_el.get_text() if value_el else "")
            if not value or value.lower() == "not disclosed":
                continue
            if "pin" in kind:
                location = value
            elif "rupee" in kind:
                salary = value
        skills = [
            _text(el.get_text())
            for el in card.find_all("span", class_=re.compile(r"^result-card_skills-item"))
        ]
        postings.append(
            Posting(
                source="shine",
                title=title[:160],
                company=_text(company_el.get_text() if company_el else "")[:120],
                location=location[:120] or place[:120],
                url=url[:500],
                posted_at=_relative_date(_text(posted_el.get_text() if posted_el else "")),
                description="",
                tags=_tags([skill for skill in skills if skill]),
                salary=salary[:80],
                remote="remote" in location.lower(),
            )
        )
    return postings


# ---------------------------------------------------------------------------
# Company career boards: Greenhouse, Lever and Ashby public APIs
#
# Each system gives one free JSON read per company. The company tokens come
# from the ``companies`` setting, so this stays a small, targeted list and
# every request still goes through the shared rate limit.
# ---------------------------------------------------------------------------


def _company_tokens(settings: dict[str, Any], name: str) -> list[str]:
    companies = settings.get("companies")
    if not isinstance(companies, dict):
        return []
    tokens = companies.get(name) or []
    if isinstance(tokens, str):
        tokens = [tokens]
    out = [_text(token).strip().lower() for token in tokens if _text(token).strip()]
    return out[:40]


def _words(value: str) -> list[str]:
    return [word for word in re.findall(r"[a-z0-9+#]+", value.lower()) if len(word) > 1]


def _role_matches(title: str, query: str) -> bool:
    """Keep postings whose title names at least one word of the search."""
    words = _words(query)
    if not words:
        return True
    lowered = title.lower()
    return any(word in lowered for word in words)


# Words that mark a posting as open to people in India. Global boards write
# "City, Country", so a bare Indian city name is often the only signal there.
INDIA_MARKERS: tuple[str, ...] = (
    "india", "bengaluru", "bangalore", "mumbai", "delhi", "gurgaon", "gurugram",
    "noida", "hyderabad", "pune", "chennai", "kolkata", "ahmedabad", "jaipur",
    "kochi", "indore", "chandigarh", "coimbatore", "nagpur", "kerala",
)

# Words that name another region or country. A remote role limited to one of
# these does not count as "hiring in India" even when the board flags it as
# remote.
OTHER_REGION_MARKERS: tuple[str, ...] = (
    "north america", "south america", "latin america", "europe", "emea",
    "canada", "united states", "united kingdom", "australia", "germany",
    "france", "netherlands", "spain", "poland", "brazil", "mexico", "japan",
    "korea", "china", "singapore", "us only", "us-based", "us remote",
    "remote (us", "remote (uk", "remote (eu", "remote (canada",
    "(us)", "(uk)", "(eu)", "u.s.",
)


def _place_matches(
    location: str,
    place: str,
    india_only: bool = True,
    remote_flag: bool = False,
) -> bool:
    """A place match always wins. Then keep India and remote roles only.

    ``remote_flag`` is the board's own remote mark. It only helps when the
    location is empty or says "remote": boards like Ashby flag office roles
    ("San Francisco") as remote too, so a named non-India place always fails.
    """
    place_words = _words(place)
    lowered = location.lower()
    if place_words and any(word in lowered for word in place_words):
        return True
    if not india_only:
        # Old behaviour: with a place, only India-wide and remote pass; with no
        # place, everything passes.
        return not place_words or "india" in lowered or "remote" in lowered
    if not lowered:
        # No location at all: trust the board's remote mark, nothing else.
        return remote_flag
    if any(marker in lowered for marker in OTHER_REGION_MARKERS):
        return False
    if any(marker in lowered for marker in INDIA_MARKERS):
        return True
    return "remote" in lowered


def _ats_postings(
    rows: Any,
    place: str,
    query: str,
    parse: Callable[[dict], Posting | None],
    india_only: bool = True,
    roles: list[str] | None = None,
) -> list[Posting]:
    """Parse and filter one company board. One bad row never stops the rest."""
    role_list = [role for role in (roles or []) if role] or [query]
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            posting = parse(row)
        except Exception:
            continue
        if posting is None or not posting.url:
            continue
        if not any(_role_matches(posting.title, role) for role in role_list):
            continue
        if not _place_matches(posting.location, place, india_only, posting.remote):
            continue
        postings.append(posting)
    return postings


def _greenhouse(query: dict[str, Any]) -> list[Posting]:
    settings = query.get("settings") or {}
    role = _text(query.get("query") or "")
    roles = [_text(item) for item in (query.get("roles") or []) if _text(item)]
    place = _text(query.get("place"))
    india_only = bool(settings.get("india_only", True))
    postings: list[Posting] = []
    for token in _company_tokens(settings, "greenhouse"):
        payload = _get_json(
            f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
        )
        rows = payload.get("jobs") if isinstance(payload, dict) else []

        def parse(row: dict, company: str = _text(token.title())) -> Posting | None:
            return Posting(
                source="greenhouse",
                title=_text(row.get("title"))[:160],
                company=_text(row.get("company_name") or company)[:120],
                location=_text((row.get("location") or {}).get("name"))[:120],
                url=str(row.get("absolute_url") or ""),
                posted_at=_iso_date(row.get("first_published") or row.get("updated_at")),
                # Greenhouse escapes the HTML, so unescape before the text step.
                description=_html_text(html.unescape(str(row.get("content") or ""))),
            )

        postings.extend(_ats_postings(rows, place, role, parse, india_only, roles))
    return postings


def _lever(query: dict[str, Any]) -> list[Posting]:
    settings = query.get("settings") or {}
    role = _text(query.get("query") or "")
    roles = [_text(item) for item in (query.get("roles") or []) if _text(item)]
    place = _text(query.get("place"))
    india_only = bool(settings.get("india_only", True))
    postings: list[Posting] = []
    for token in _company_tokens(settings, "lever"):
        payload = _get_json(f"https://api.lever.co/v0/postings/{token}?mode=json")
        rows = payload if isinstance(payload, list) else []

        def parse(row: dict, company: str = _text(token.title())) -> Posting | None:
            cats = row.get("categories") or {}
            return Posting(
                source="lever",
                title=_text(row.get("text"))[:160],
                company=company[:120],
                location=_text(cats.get("location"))[:120],
                url=str(row.get("hostedUrl") or ""),
                posted_at=_iso_date(row.get("createdAt")),
                description=_html_text(row.get("descriptionPlain") or row.get("description")),
                tags=_tags([cats.get("commitment"), cats.get("team")]),
            )

        postings.extend(_ats_postings(rows, place, role, parse, india_only, roles))
    return postings


def _ashby(query: dict[str, Any]) -> list[Posting]:
    settings = query.get("settings") or {}
    role = _text(query.get("query") or "")
    roles = [_text(item) for item in (query.get("roles") or []) if _text(item)]
    place = _text(query.get("place"))
    india_only = bool(settings.get("india_only", True))
    postings: list[Posting] = []
    for token in _company_tokens(settings, "ashby"):
        payload = _get_json(
            f"https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=false"
        )
        rows = payload.get("jobs") if isinstance(payload, dict) else []
        organization = payload.get("organization") if isinstance(payload, dict) else None
        company = _text(
            organization.get("name") if isinstance(organization, dict) else ""
        ) or _text(token.title())

        def parse(row: dict, company: str = company) -> Posting | None:
            return Posting(
                source="ashby",
                title=_text(row.get("title"))[:160],
                company=company[:120],
                location=_text(row.get("location"))[:120],
                url=str(row.get("jobUrl") or ""),
                posted_at=_iso_date(row.get("publishedAt")),
                description=_html_text(row.get("descriptionPlain") or row.get("descriptionHtml")),
                tags=_tags([row.get("department"), row.get("team")]),
                remote=bool(row.get("isRemote")),
            )

        postings.extend(_ats_postings(rows, place, role, parse, india_only, roles))
    return postings


# ---------------------------------------------------------------------------
# JobSpy: one MIT-licensed scraper for Naukri, Indeed, Glassdoor and LinkedIn
#
# https://github.com/speedyapply/JobSpy gives each posting a real date, a
# description and (on Naukri) the skill tags and the experience range. It is
# optional: when the package is absent this portal is skipped.
# ---------------------------------------------------------------------------

JOBSPY_SITES = ("naukri", "indeed", "glassdoor", "linkedin", "bayt")


def _flag(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, float) and value != value:
        return False
    return str(value).strip().lower() in {"true", "1", "yes"}


def _clean(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.lower() in {"nan", "none", "nat", "null"}:
        return ""
    return _text(value)


def _jobspy(query: dict[str, Any]) -> list[Posting]:
    """Read Naukri, Indeed and Glassdoor through the JobSpy library."""
    try:
        from jobspy import scrape_jobs
    except ImportError:
        logger.info("python-jobspy is not installed; skipping jobspy")
        return []
    settings = query.get("settings") or {}
    sites = settings.get("jobspy_sites") or ["naukri", "indeed", "glassdoor"]
    if isinstance(sites, str):
        sites = [part.strip() for part in sites.split(",")]
    sites = [str(site).strip().lower() for site in sites if str(site).strip().lower() in JOBSPY_SITES]
    if not sites:
        return []
    role = _text(query.get("role") or query.get("query") or "")[:80]
    if not role or role.lower() == "jobs":
        return []
    place = _text(query.get("place"))
    location = place or "India"
    if location.lower() != "india" and "india" not in location.lower():
        location = f"{location}, India"
    limit = max(5, min(int(query.get("limit") or 30), 100))
    hours_old = max(24, int(settings.get("max_age_days") or 30) * 24)
    try:
        frame = scrape_jobs(
            site_name=sites,
            search_term=role,
            location=location,
            results_wanted=limit,
            hours_old=hours_old,
            country_indeed="India",
            fetch_description=True,
            verbose=0,
        )
    except Exception as exc:
        raise RuntimeError("jobspy failed") from exc
    postings: list[Posting] = []
    if frame is None or getattr(frame, "empty", True):
        return postings
    for row in frame.to_dict("records"):
        title = _clean(row.get("title"))
        url = _clean(row.get("job_url") or row.get("job_url_direct"))
        if not title or not url:
            continue
        remote = _flag(row.get("is_remote"))
        spot = _clean(row.get("location"))
        # Indeed often names only the state ("TS, India"). The board already
        # filtered by the search place, so restore the city for the fit check.
        if (
            place
            and not remote
            and place.lower() not in spot.lower()
            and (not spot or spot.lower() == "india" or re.match(r"^[A-Za-z .]{2,3},\s*India$", spot))
        ):
            spot = f"{place}, India"
        description = _html_text(row.get("description"))
        experience = _clean(row.get("experience_range"))
        if experience:
            description = f"Experience: {experience}. {description}".strip()
        salary = _salary(row.get("min_amount"), row.get("max_amount"))
        currency = _clean(row.get("currency"))
        if salary and currency:
            salary = f"{currency} {salary}"[:80]
        postings.append(
            Posting(
                source=_clean(row.get("site")) or "jobspy",
                title=title[:160],
                company=_clean(row.get("company"))[:120],
                location=spot[:120] or place[:120] or "India",
                url=url[:500],
                posted_at=_iso_date(_clean(row.get("date_posted"))),
                description=description,
                tags=_tags([_clean(row.get("skills")), _clean(row.get("job_level"))]),
                salary=salary,
                remote=remote,
            )
        )
    return postings


# ---------------------------------------------------------------------------
# Jobiba: public JSON API with India coverage, no key
# ---------------------------------------------------------------------------

def _jobiba(query: dict[str, Any]) -> list[Posting]:
    role = _text(query.get("role") or query.get("query") or "")[:80]
    place = _text(query.get("place"))
    params: dict[str, Any] = {"limit": max(5, min(int(query.get("limit") or 30), 50))}
    if role and role.lower() != "jobs":
        params["q"] = role
    if place:
        params["location"] = place
    if len(params) == 1:
        return []
    payload = _get_json("https://jobiba.com/api/v1/jobs?" + urllib.parse.urlencode(params))
    rows = payload.get("jobs") if isinstance(payload, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        url = str(row.get("url") or row.get("applyUrl") or "")
        if not url:
            continue
        remote_kind = _text(row.get("remoteType"))
        salary = _salary(row.get("salaryMin"), row.get("salaryMax"))
        currency = _text(row.get("salaryCurrency"))
        if salary and currency:
            salary = f"{currency} {salary}"[:80]
        postings.append(
            Posting(
                source="jobiba",
                title=_text(row.get("title"))[:160],
                company="",
                location=_text(row.get("location"))[:120] or place[:120],
                url=url[:500],
                posted_at=_iso_date(row.get("createdAt")),
                description="",
                tags=_tags([row.get("jobType"), row.get("experienceLevel")]),
                salary=salary,
                remote="remote" in remote_kind.lower(),
            )
        )
    return postings


# ---------------------------------------------------------------------------
# AI Dev Jobs: free public API for AI/ML engineering roles, with full text
# ---------------------------------------------------------------------------

def _aidevboard(query: dict[str, Any]) -> list[Posting]:
    settings = query.get("settings") or {}
    role = _text(query.get("role") or query.get("query") or "")[:80]
    if not role or role.lower() == "jobs":
        return []
    place = _text(query.get("place"))
    max_age = max(1, min(int(settings.get("max_age_days") or 30), 90))
    params: dict[str, Any] = {
        "q": role,
        "limit": max(5, min(int(query.get("limit") or 30), 50)),
        "posted_within_days": max_age,
    }
    if place:
        params["location"] = place
    payload = _get_json("https://aidevboard.com/api/v1/jobs?" + urllib.parse.urlencode(params))
    rows = payload.get("jobs") if isinstance(payload, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        url = str(row.get("url") or row.get("apply_url") or "")
        if not url:
            continue
        workplace = _text(row.get("workplace"))
        salary = _salary(row.get("salary_min"), row.get("salary_max"))
        if salary:
            salary = f"USD {salary}"[:80]
        postings.append(
            Posting(
                source="aidevboard",
                title=_text(row.get("title"))[:160],
                company=_text(row.get("company_name"))[:120],
                location=_text(row.get("location"))[:120] or ("Remote" if workplace == "remote" else ""),
                url=url[:500],
                posted_at=_iso_date(row.get("published_at") or row.get("created_at")),
                description=_html_text(row.get("description")),
                tags=_tags(row.get("tags")),
                salary=salary,
                remote=workplace == "remote",
            )
        )
    return postings


# ---------------------------------------------------------------------------
# Big-tech career sites: public job feeds, no key and no login
#
# Amazon, Microsoft and Google publish their own job search feeds, and many
# large employers host their careers on Workday's public CXS endpoint. These
# are the same requests the careers pages make in a browser.
# ---------------------------------------------------------------------------

DEFAULT_WORKDAY_COMPANIES: tuple[dict[str, str], ...] = (
    {"tenant": "salesforce", "wd": "wd12", "site": "External_Career_Site", "name": "Salesforce"},
    {"tenant": "nvidia", "wd": "wd5", "site": "NVIDIAExternalCareerSite", "name": "NVIDIA"},
    {"tenant": "cisco", "wd": "wd5", "site": "cisco_careers", "name": "Cisco"},
    {"tenant": "intel", "wd": "wd1", "site": "External", "name": "Intel"},
    {"tenant": "adobe", "wd": "wd5", "site": "external_experienced", "name": "Adobe"},
    {"tenant": "mastercard", "wd": "wd1", "site": "CorporateCareers", "name": "Mastercard"},
)


def _amazon(query: dict[str, Any]) -> list[Posting]:
    """Amazon's public search.json feed, filtered to the configured country."""
    settings = query.get("settings") or {}
    role = _text(query.get("role") or query.get("query") or "")[:80]
    if not role or role.lower() == "jobs":
        return []
    place = _text(query.get("place"))
    limit = max(5, min(int(query.get("limit") or 15), 50))
    params: dict[str, Any] = {
        "base_query": role,
        "loc_query": place or "India",
        "result_limit": limit,
        "offset": 0,
        "sort": "recent",
    }
    country = _text(settings.get("amazon_country") or "IND")
    if country:
        params["country"] = country
    payload = _get_json(
        "https://www.amazon.jobs/en/search.json?" + urllib.parse.urlencode(params),
        retries=1,
    )
    rows = payload.get("jobs") if isinstance(payload, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("title"):
            continue
        path = _text(row.get("job_path"))
        if not path:
            continue
        description = _html_text(
            " ".join(
                str(part or "")
                for part in (
                    row.get("description"),
                    row.get("basic_qualifications"),
                    row.get("preferred_qualifications"),
                )
            )
        )
        location = _text(row.get("normalized_location") or row.get("location"))[:120]
        remote = "remote" in location.lower() or "virtual" in location.lower()
        postings.append(
            Posting(
                source="amazon",
                title=_text(row.get("title"))[:160],
                company="Amazon",
                location=location,
                url="https://www.amazon.jobs" + path,
                posted_at=_long_date(row.get("posted_date")),
                description=description,
                tags=_tags([row.get("job_category"), row.get("job_schedule_type")]),
                remote=remote,
            )
        )
    return postings


def _microsoft_fetch(url: str) -> dict[str, Any]:
    """Read Microsoft search JSON with the site's session cookies."""
    import requests

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )
    try:
        session.get(
            "https://apply.careers.microsoft.com/careers",
            timeout=HTTP_TIMEOUT_SECONDS,
        )
    except Exception:
        pass
    response = session.get(url, timeout=HTTP_TIMEOUT_SECONDS)
    if response.status_code >= 400:
        raise RuntimeError(f"the portal answered with error {response.status_code}")
    payload = response.json()
    return payload if isinstance(payload, dict) else {}


def _microsoft(query: dict[str, Any]) -> list[Posting]:
    """Microsoft careers search (the public PCSX endpoint the site calls)."""
    settings = query.get("settings") or {}
    role = _text(query.get("role") or query.get("query") or "")[:80]
    if not role or role.lower() == "jobs":
        return []
    place = _text(query.get("place"))
    if not place and bool(settings.get("india_only", True)):
        place = "India"
    limit = max(5, min(int(query.get("limit") or 10), 30))
    params: dict[str, Any] = {
        "domain": "microsoft.com",
        "query": role,
        "start": 0,
        "sortBy": "timestamp",
    }
    if place:
        params["location"] = place
    # The search API answers 429 to requests without session cookies. One
    # API request per search keeps this tight rate limit usable.
    payload = _microsoft_fetch(
        "https://apply.careers.microsoft.com/api/pcsx/search?" + urllib.parse.urlencode(params)
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data.get("positions") if isinstance(data, dict) else []
    postings: list[Posting] = []
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("name"):
            continue
        locations = row.get("locations") or []
        location = ", ".join(_text(item) for item in locations if _text(item))[:120]
        if not location and isinstance(row.get("standardizedLocations"), list):
            location = ", ".join(_text(item) for item in row["standardizedLocations"])[:120]
        position_url = _text(row.get("positionUrl"))
        if position_url.startswith("/"):
            url = "https://apply.careers.microsoft.com" + position_url
        elif position_url:
            url = position_url
        elif row.get("displayJobId"):
            url = "https://jobs.careers.microsoft.com/global/en/job/" + _text(row.get("displayJobId"))
        else:
            continue
        mode = _text(row.get("workLocationOption"))
        description = " ".join(
            part
            for part in (
                f"Department: {_text(row.get('department'))}." if row.get("department") else "",
                f"Work option: {mode}." if mode else "",
            )
            if part
        )
        postings.append(
            Posting(
                source="microsoft",
                title=_text(row.get("name"))[:160],
                company="Microsoft",
                location=location,
                url=url[:500],
                posted_at=_iso_date(row.get("postedTs")),
                description=description,
                tags=_tags([row.get("department"), mode]),
                remote="remote" in mode.lower() or "remote" in location.lower(),
            )
        )
    return postings[:limit]


def _google(query: dict[str, Any]) -> list[Posting]:
    """Google Careers results page. Every job card is in the server HTML."""
    settings = query.get("settings") or {}
    role = _text(query.get("role") or query.get("query") or "")[:80]
    if not role or role.lower() == "jobs":
        return []
    place = _text(query.get("place"))
    if not place and bool(settings.get("india_only", True)):
        place = "India"
    limit = max(5, min(int(query.get("limit") or 15), 20))
    params: dict[str, str] = {"q": role, "hl": "en_US"}
    if place:
        params["location"] = (
            f"{place}, India" if "india" not in place.lower() else place
        )
    raw = _http_text(
        "https://www.google.com/about/careers/applications/jobs/results/?"
        + urllib.parse.urlencode(params),
        headers={"Accept-Language": "en-US,en;q=0.9"},
    )
    soup = BeautifulSoup(raw, "lxml")
    postings: list[Posting] = []
    seen: set[str] = set()
    for card in soup.find_all("li", class_="lLd3Je"):
        heading = card.find("h3")
        title = _text(heading.get_text() if heading else "")
        if not title:
            continue
        job_id = ""
        link = card.find("a", href=True)
        if link is not None:
            match = re.search(r"(\d{10,})", str(link.get("href") or ""))
            if match:
                job_id = match.group(1)
        if not job_id:
            ssk = str(card.get("ssk") or "")
            if ":" in ssk:
                job_id = ssk.split(":")[-1]
        if not job_id or job_id in seen:
            continue
        seen.add(job_id)
        company, spot = "Google", ""
        for icon in card.find_all("i", recursive=True):
            marker = icon.get_text(strip=True)
            if marker not in {"place", "corporate_fare"}:
                continue
            sibling = icon.find_next_sibling("span")
            value = _text(sibling.get_text() if sibling else "")
            if marker == "place" and not spot:
                spot = value
            elif marker == "corporate_fare" and value:
                company = value
        level_el = card.find("span", class_="wVSTAb")
        postings.append(
            Posting(
                source="google",
                title=title[:160],
                company=company[:120],
                location=spot[:120],
                url=f"https://www.google.com/about/careers/applications/jobs/results/{job_id}",
                posted_at="",
                description="",
                tags=_tags([level_el.get_text() if level_el else ""]),
                remote="remote" in spot.lower(),
            )
        )
        if len(postings) >= limit:
            break
    return postings


def _workday(query: dict[str, Any]) -> list[Posting]:
    """Read Workday-hosted careers (Salesforce, NVIDIA, Intel and more)."""
    settings = query.get("settings") or {}
    configured = settings.get("workday_companies") or DEFAULT_WORKDAY_COMPANIES
    companies = [item for item in configured if isinstance(item, dict)]
    roles = [_text(role) for role in (query.get("roles") or []) if _text(role)]
    if not roles:
        role = _text(query.get("role") or query.get("query") or "")
        roles = [role] if role else []
    if not roles:
        return []
    place = _text(query.get("place"))
    india_only = bool(settings.get("india_only", True))
    per_company = max(20, min(int(query.get("limit") or 30), 40))
    postings: list[Posting] = []
    # Workday throttles across its tenants, so two failed companies in a row
    # end the Workday read for this search instead of retrying each one.
    failures = 0
    for entry in companies:
        tenant = _text(entry.get("tenant")).lower()
        wd = _text(entry.get("wd"))
        site = _text(entry.get("site"))
        name = _text(entry.get("name")) or tenant.title()
        if not tenant or not wd or not site:
            continue
        host = f"{tenant}.{wd}.myworkdayjobs.com"
        api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"
        rows: list[dict[str, Any]] = []
        place_scoped = bool(place)
        try:
            if place_scoped:
                # "Hyderabad" in Workday's search covers title and location,
                # so one local pull serves every role.
                offset, total, pages = 0, None, 0
                while pages < 2 and (total is None or offset < total):
                    payload = _get_json(
                        api,
                        headers={"Content-Type": "application/json"},
                        data={
                            "appliedFacets": {},
                            "limit": 20,
                            "offset": offset,
                            "searchText": place[:80],
                        },
                        retries=0,
                    )
                    found = payload.get("jobPostings") if isinstance(payload, dict) else []
                    if total is None:
                        total = int((payload or {}).get("total") or 0)
                    if not found:
                        break
                    rows.extend(item for item in found if isinstance(item, dict))
                    offset += 20
                    pages += 1
                    if offset >= total:
                        break
            else:
                for role in roles[:6]:
                    payload = _get_json(
                        api,
                        headers={"Content-Type": "application/json"},
                        data={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": role[:80]},
                        retries=0,
                    )
                    found = payload.get("jobPostings") if isinstance(payload, dict) else []
                    rows.extend(item for item in found if isinstance(item, dict))
        except Exception as exc:
            failures += 1
            logger.info("Workday %s failed: %s", tenant, exc)
            if failures >= 2:
                logger.info("Workday is throttling; skipping the other companies this time")
                break
            continue
        failures = 0
        kept = 0
        for row in rows:
            title = _text(row.get("title"))
            if not title or not any(_role_matches(title, role) for role in roles):
                continue
            spot = _text(row.get("locationsText"))
            if place_scoped and place and re.match(r"^\d+\s+Locations?$", spot):
                # "4 Locations" from a place-scoped search includes the place.
                spot = f"{place} ({spot})"
            remote = "remote" in spot.lower()
            if not _place_matches(spot, place, india_only, remote):
                continue
            external = _text(row.get("externalPath"))
            if not external:
                continue
            postings.append(
                Posting(
                    source="workday",
                    title=title[:160],
                    company=name[:120],
                    location=(spot or place)[:120],
                    url=f"https://{host}/{site}{external}"[:500],
                    posted_at=_relative_date(_text(row.get("postedOn"))),
                    description="",
                    tags=_tags([entry.get("name"), row.get("timeType")]),
                    remote=remote,
                )
            )
            kept += 1
            if kept >= per_company:
                break
    return postings


# Search-engine leads: the public search engine can point at one individual
# posting on a big portal. We read the search answers, never the portals, so
# LinkedIn, Indeed, Naukri and friends stay untouched by bots.
LEAD_URL_PATTERNS: tuple[tuple[str, str], ...] = (
    ("linkedin", "linkedin.com/jobs/view"),
    ("indeed", "indeed.com/viewjob"),
    ("naukri", "naukri.com/job-listings"),
    ("shine", "shine.com/job-"),
    ("foundit", "foundit.in/"),
    ("timesjobs", "timesjobs.com"),
    ("iimjobs", "iimjobs.com/j/"),
    ("hirist", "hirist.com/j/"),
    ("glassdoor", "glassdoor.com/job-listing"),
    ("cutshort", "cutshort.io/jobs/"),
)


def _lead_portal(url: str) -> str:
    lowered = url.lower()
    for name, pattern in LEAD_URL_PATTERNS:
        if pattern in lowered:
            return name
    return ""


_BOARD_SUFFIX = re.compile(
    r"\s*[|\-–]\s*(LinkedIn|Indeed(\.com)?|Naukri(\.com)?|Glassdoor|Shine(\.com)?|"
    r"Foundit|TimesJobs|IIMjobs|Hirist|Cutshort)\s*$",
    re.I,
)


def _split_title(title: str) -> tuple[str, str, str]:
    """Split "Role - Company - Place | Portal" into the three parts."""
    text = _BOARD_SUFFIX.sub("", _text(title))
    text = re.sub(r"^(.*?)\s+hiring\s+", "", text, flags=re.I)
    parts = [part.strip() for part in re.split(r"\s+[|\-–]\s+", text) if part.strip()]
    if not parts:
        return _text(title)[:160], "", ""
    return (
        parts[0][:160],
        (parts[1] if len(parts) > 1 else "")[:120],
        (parts[2] if len(parts) > 2 else "")[:120],
    )


def _web_leads(query: dict[str, Any]) -> list[Posting]:
    """Turn public search answers into individual posting leads."""
    phrase = _portal_query(str(query.get("query") or ""), str(query.get("place") or ""))
    if not phrase:
        return []
    postings: list[Posting] = []
    seen: set[str] = set()
    for attempt in (f"{phrase} jobs naukri linkedin indeed", f"{phrase} jobs"):
        text = search_web({"query": attempt[:200]})
        pending: Posting | None = None
        for line in str(text or "").splitlines():
            match = re.match(r"^\s*(\d+)\.\s+(.*\S)\s*$", line)
            if match:
                title, company, place = _split_title(match.group(2))
                pending = (
                    Posting(source="", title=title, company=company, location=place)
                    if title
                    else None
                )
                continue
            url = line.strip()
            if pending is None or not url.startswith(("http://", "https://")):
                continue
            portal = _lead_portal(url)
            if not portal:
                pending = None
                continue
            url_key = url.rstrip("/").lower()
            if url_key in seen:
                pending = None
                continue
            seen.add(url_key)
            pending.source = portal
            pending.url = url[:500]
            postings.append(pending)
            pending = None
        if postings:
            break  # the first query that answers is enough
    return postings


JSON_PORTALS: dict[str, Callable[[dict[str, Any]], list[Posting]]] = {
    "jsearch": _jsearch,
    "adzuna": _adzuna,
    "amazon": _amazon,
    "microsoft": _microsoft,
    "google": _google,
    "workday": _workday,
    "jobspy": _jobspy,
    "jobiba": _jobiba,
    "aidevboard": _aidevboard,
    "shine": _shine,
    "greenhouse": _greenhouse,
    "lever": _lever,
    "ashby": _ashby,
    "remoteok": _remoteok,
    "remotive": _remotive,
    "arbeitnow": _arbeitnow,
    "jobicy": _jobicy,
    "himalayas": _himalayas,
    "weworkremotely": _weworkremotely,
    "jobspresso": _jobspresso,
    "web_leads": _web_leads,
}


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _portal_query(query: str, place: str) -> str:
    return _text(f"{query or 'jobs'} {place}")[:160]


def _http_text(url: str, *, headers: dict[str, str] | None = None) -> str:
    """Read a feed or page, with the same SSL bundle the web tools use."""
    import urllib.error
    import urllib.request

    host = urllib.parse.urlsplit(url).hostname or ""
    _rate_limit(host, JOB_RATE_LIMIT_SECONDS)
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, **(headers or {})}, method="GET"
    )
    try:
        with urllib.request.urlopen(
            request, timeout=HTTP_TIMEOUT_SECONDS, context=_ssl_context()
        ) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            return response.read(12 * 1024 * 1024).decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"the feed answered with error {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("the feed did not answer") from exc


# Portals that take one search phrase per request. A wide search sends every
# resume role to them, so one search covers software engineer, data engineer,
# ML engineer and the rest, not one title only.
SEARCH_PORTALS: tuple[str, ...] = (
    "jsearch",
    "adzuna",
    "amazon",
    "microsoft",
    "google",
    "jobspy",
    "jobiba",
    "aidevboard",
    "shine",
    "web_leads",
)
# Big-tech feeds give a focused local list per phrase, so four roles are enough
# and keep the run time down.
FOUR_ROLE_PORTALS: tuple[str, ...] = ("amazon", "microsoft", "google")
# Feeds with a query parameter but no place search.
QUERY_PORTALS: tuple[str, ...] = ("remotive",)
# Company boards filter locally against every role word.
ROLE_FILTER_PORTALS: tuple[str, ...] = ("greenhouse", "lever", "ashby", "workday")


def discover(
    query: str,
    *,
    place: str = "",
    queries: list[str] | None = None,
    skills: list[str] | None = None,
    portals: list[str] | None = None,
    per_portal_limit: int = 60,
    settings: dict[str, Any] | None = None,
    log: Callable[[str], None] | None = None,
) -> tuple[list[Posting], list[str]]:
    """Read every chosen portal. Returns the postings and one line per problem."""
    wanted = [name for name in (portals or list(JSON_PORTALS)) if name]
    postings: list[Posting] = []
    problems: list[str] = []
    phrase = _portal_query(query, place)
    terms: list[str] = []
    for term in [query, *(queries or [])]:
        text = _text(term)
        if text and text.lower() not in {seen.lower() for seen in terms}:
            terms.append(text)
    terms = terms[:6] or [query]
    per_call = max(8, int(per_portal_limit) // max(1, len(terms)))

    for name in wanted:
        fetcher = JSON_PORTALS.get(name)
        if fetcher is None:
            problems.append(f"unknown portal {name}")
            continue
        base: dict[str, Any] = {"settings": settings or {}, "place": place, "query": query}
        try:
            if name in SEARCH_PORTALS:
                # web_leads costs a full web search per phrase, and Microsoft
                # allows only a few calls per minute, so both read the main
                # phrase only; the other portals cover every role.
                wanted_terms = terms[:1] if name in ("web_leads", "microsoft") else terms
                if name in FOUR_ROLE_PORTALS and name != "microsoft":
                    wanted_terms = terms[:4]
                found: list[Posting] = []
                seen_urls: set[str] = set()
                failed = False
                for term in wanted_terms:
                    call_limit = per_call
                    if name == "amazon":
                        call_limit = max(per_call, 25)
                    elif name == "google":
                        call_limit = max(per_call, 20)
                    elif name == "microsoft":
                        call_limit = max(per_call, 10)
                    call = {**base, "limit": call_limit, "query": term, "role": term}
                    try:
                        rows = fetcher(call)
                    except Exception as exc:
                        failed = True
                        logger.info("Portal %s failed for %r: %s", name, term, exc)
                        # A throttled or missing feed will not answer the next
                        # role either, so stop asking it for this search.
                        break
                    for posting in rows:
                        key = posting.url.rstrip("/").lower()
                        if key and key in seen_urls:
                            continue
                        seen_urls.add(key)
                        found.append(posting)
                if failed and not found:
                    problems.append(f"{name} did not answer")
                postings.extend(found)
                if log:
                    log(f"{name}: {len(found)} postings")
                continue
            call = {**base, "limit": per_portal_limit}
            if name in ROLE_FILTER_PORTALS:
                call.update({"roles": terms, "role": terms[0]})
            elif name in QUERY_PORTALS:
                call.update({"role": terms[0]})
            found = fetcher(call)
        except Exception as exc:  # one portal must not stop the rest
            problems.append(f"{name} did not answer")
            logger.info("Portal %s failed: %s", name, exc)
            continue
        postings.extend(found[:per_portal_limit])
        if log:
            log(f"{name}: {len(found)} postings")

    # One problem line per portal, in the order the portals ran.
    seen_problems: list[str] = []
    for problem in problems:
        if problem not in seen_problems:
            seen_problems.append(problem)
    logger.info("Read %d postings for %r", len(postings), phrase)
    return postings, seen_problems
