#!/usr/bin/env python3
"""
Atlanta BI / Data Analyst job watcher
-------------------------------------
Every run (hourly via GitHub Actions):
  1. reads companies.csv
  2. pulls each company's current openings (job-board APIs where possible, page links otherwise)
  3. keeps only the target roles (see config.json -> role_patterns)
  4. opens each NEW matching posting and pulls out salary, visa sponsorship and E-Verify info
  5. emails you one digest: company, role, location, salary, sponsorship, E-Verify, link

    python watcher.py --health                    # normal run + per-company status
    python watcher.py --only "Equifax,QGenda"     # test a few companies
    python watcher.py --alert-on-first-run        # email current matches the first time a company is checked

Watch methods (column `watch_method` in companies.csv):
    greenhouse  watch_target = board token        (e.g. qgenda)
    lever       watch_target = company handle     (e.g. acme)
    workday     watch_target = https://<tenant>.wdN.myworkdayjobs.com/<Site>
    oracle      watch_target = <host>|<siteNumber> (Oracle Recruiting Cloud)
    rss         watch_target = feed URL
    html        watch_target = careers / search-results page URL
    none        careers page not found yet: listed in the sheet but not checked
"""
from __future__ import annotations

import argparse
import csv
import html as htmllib
import json
import os
import re
import smtplib
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HERE = Path(__file__).resolve().parent
COMPANIES_CSV = HERE / "companies.csv"
CONFIG_JSON = HERE / "config.json"
STATE_JSON = HERE / "seen_jobs.json"
NEW_JOBS_CSV = HERE / "new_jobs_log.csv"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = 25
EVERIFY_SEARCH = "https://www.e-verify.gov/e-verify-employer-search"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Job:
    company: str
    title: str
    url: str
    location: str = ""
    posted: str = ""
    salary: str = ""
    sponsorship: str = ""
    everify: str = ""
    description: str = field(default="", repr=False)   # filled when the source gives it
    detail_url: str = field(default="", repr=False)     # API URL for the full posting, if any

    @property
    def key(self) -> str:
        p = urlparse(self.url)
        return f"{self.company}|{p.netloc}{p.path}".lower().rstrip("/")


# --------------------------------------------------------------------------- #
# Config / state
# --------------------------------------------------------------------------- #
DEFAULT_CONFIG = {
    # A job title must match at least one of these (regular expressions, case-insensitive).
    "role_patterns": [
        r"\bdata\s+analyst\b",
        r"\bpower\s*bi\b.*\b(analyst|developer)\b",
        r"\b(analyst|developer)\b.*\bpower\s*bi\b",
        r"\b(business\s+intelligence|bi)\b.*\b(analyst|developer)\b",
        r"\b(analyst|developer)\b.*\b(business\s+intelligence|bi)\b",
    ],
    "exclude_keywords": [
        "intern", "internship", "director", "vice president", "vp,", "head of", "principal",
    ],
    # Applied only when a source reports a location. Empty list = no filter.
    "location_keywords": [
        "atlanta", "alpharetta", "sandy springs", "dunwoody", "marietta", "smyrna",
        "roswell", "duluth", "johns creek", "norcross", "kennesaw", "peachtree",
        "decatur", "tucker", "lawrenceville", "college park", "brookhaven", "suwanee",
        "doraville", "remote", "georgia", ", ga", "united states", "usa", "us-",
    ],
    "request_delay_seconds": 1.0,
    "max_workers": 8,
    "max_jobs_per_email": 150,
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_JSON.exists():
        cfg |= json.loads(CONFIG_JSON.read_text())
    cfg["_role_res"] = [re.compile(p, re.I) for p in cfg["role_patterns"]]
    return cfg


def load_state() -> dict:
    if STATE_JSON.exists():
        return json.loads(STATE_JSON.read_text())
    return {"seen": {}, "initialized_companies": []}


def save_state(state: dict) -> None:
    STATE_JSON.write_text(json.dumps(state, indent=1, sort_keys=True))


def load_companies(only: set[str] | None = None) -> list[dict]:
    with COMPANIES_CSV.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if only:
        rows = [r for r in rows if any(o in r["company"].lower() for o in only)]
    return rows


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
_local = threading.local()


def session() -> requests.Session:
    s = getattr(_local, "s", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        _local.s = s
    return s


def get(url: str, **kw) -> requests.Response:
    r = session().get(url, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def post_json(url: str, payload: dict) -> dict:
    r = session().post(url, json=payload, timeout=TIMEOUT,
                       headers={"Content-Type": "application/json", "Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def html_to_text(s: str) -> str:
    if not s:
        return ""
    return " ".join(BeautifulSoup(htmllib.unescape(s), "html.parser").get_text(" ").split())


# --------------------------------------------------------------------------- #
# Source handlers: each returns list[Job]
# --------------------------------------------------------------------------- #
def fetch_greenhouse(company, token, cfg):
    data = get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true").json()
    return parse_greenhouse(company, data)


def parse_greenhouse(company, data):
    return [Job(company, j.get("title", ""), j.get("absolute_url", ""),
                (j.get("location") or {}).get("name", ""), (j.get("updated_at") or "")[:10],
                description=html_to_text(j.get("content", "")))
            for j in data.get("jobs", [])]


def fetch_lever(company, handle, cfg):
    return parse_lever(company, get(f"https://api.lever.co/v0/postings/{handle}?mode=json").json())


def parse_lever(company, data):
    out = []
    for j in data:
        created = j.get("createdAt")
        posted = (datetime.fromtimestamp(created / 1000, tz=timezone.utc).date().isoformat()
                  if isinstance(created, (int, float)) else "")
        desc = " ".join([j.get("descriptionPlain", "") or ""] +
                        [html_to_text(l.get("content", "")) for l in j.get("lists", []) or []] +
                        [j.get("additionalPlain", "") or ""])
        job = Job(company, j.get("text", ""), j.get("hostedUrl", ""),
                  (j.get("categories") or {}).get("location", ""), posted, description=desc)
        sr = j.get("salaryRange") or {}
        if sr.get("min") or sr.get("max"):
            job.salary = format_range(sr.get("min"), sr.get("max"), sr.get("currency", "USD"), sr.get("interval", ""))
        out.append(job)
    return out


def fetch_workday(company, base_url, cfg):
    p = urlparse(base_url)
    tenant = p.netloc.split(".")[0]
    site = [s for s in p.path.split("/") if s and not re.fullmatch(r"[a-z]{2}-[A-Z]{2}", s)][0]
    api = f"https://{p.netloc}/wday/cxs/{tenant}/{site}"
    jobs: dict[str, Job] = {}
    for kw in search_terms():
        data = post_json(api + "/jobs", {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": kw})
        for j in parse_workday(company, f"https://{p.netloc}/{site}", api, data):
            jobs[j.key] = j
        time.sleep(cfg["request_delay_seconds"])
    return list(jobs.values())


def parse_workday(company, site_url, api, data):
    return [Job(company, j.get("title", ""), site_url + j.get("externalPath", ""),
                j.get("locationsText", ""), j.get("postedOn", ""),
                detail_url=api + j.get("externalPath", ""))
            for j in data.get("jobPostings", [])]


def fetch_oracle(company, target, cfg):
    host, site = target.split("|", 1)
    jobs: dict[str, Job] = {}
    for kw in search_terms():
        url = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
               f"?onlyData=true&expand=requisitionList"
               f"&finder=findReqs;siteNumber={site},facetsList=NONE,limit=50,"
               f"keyword=%22{quote(kw)}%22,sortBy=POSTING_DATES_DESC")
        for j in parse_oracle(company, host, site, get(url, headers={"Accept": "application/json"}).json()):
            jobs[j.key] = j
        time.sleep(cfg["request_delay_seconds"])
    return list(jobs.values())


def parse_oracle(company, host, site, data):
    out = []
    for item in data.get("items", []):
        for r in item.get("requisitionList", []) or []:
            rid = r.get("Id")
            out.append(Job(company, r.get("Title", ""),
                           f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{rid}",
                           r.get("PrimaryLocation", ""), r.get("PostedDate", ""),
                           detail_url=(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                                       f"?expand=all&onlyData=true&finder=ById;Id=%22{rid}%22,siteNumber={site}")))
    return out


def fetch_rss(company, url, cfg):
    return parse_rss(company, get(url).content)


def parse_rss(company, xml_bytes):
    out = []
    for item in ET.fromstring(xml_bytes).iter("item"):
        title, link = (item.findtext("title") or "").strip(), (item.findtext("link") or "").strip()
        if title and link:
            out.append(Job(company, title, link, "", (item.findtext("pubDate") or "").strip(),
                           description=html_to_text(item.findtext("description") or "")))
    return out


JOB_PATH = re.compile(
    r"/(job|jobs|job-detail|jobdetail|position|positions|opening|openings|"
    r"requisition|requisitions|vacancy|vacancies|posting|postings|career|careers)(/|-|_|\?|$)", re.I)
HAS_ID = re.compile(r"(\d{3,}|[A-Z]{1,3}-?\d{3,}|[0-9a-f]{8}-[0-9a-f]{4})", re.I)
JUNK_TEXT = re.compile(
    r"^(search|view|see|browse|apply|learn|explore|all|join|sign|log|read|more|find|back|next|"
    r"previous|home|careers?|jobs?|talent|saved)\b", re.I)


def fetch_html(company, url, cfg):
    return parse_html(company, url, get(url).text)


def parse_html(company, page_url, page):
    soup = BeautifulSoup(page, "html.parser")
    seen: dict[str, Job] = {}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        full = urljoin(page_url, href)
        u = urlparse(full)
        path = u.path + ("?" + u.query if u.query else "")
        if not JOB_PATH.search(path) or not HAS_ID.search(path):
            continue
        text = " ".join(a.get_text(" ", strip=True).split()) or (a.get("title") or a.get("aria-label") or "").strip()
        if len(text) < 4 or len(text) > 160 or JUNK_TEXT.match(text):
            continue
        job = Job(company, text, full)
        seen.setdefault(job.key, job)
    return list(seen.values())


HANDLERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever, "workday": fetch_workday,
            "oracle": fetch_oracle, "rss": fetch_rss, "html": fetch_html}


def search_terms():
    # Broad server-side searches for API sources; the title filter decides what's kept.
    return ["data analyst", "business intelligence", "power bi", "bi developer"]


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #
def matches(job: Job, cfg: dict) -> bool:
    t = job.title.lower()
    if not any(r.search(t) for r in cfg["_role_res"]):
        return False
    if any(re.search(rf"\b{re.escape(k.strip(' ,'))}\b", t) for k in cfg["exclude_keywords"]):
        return False
    if job.location and cfg["location_keywords"]:
        if not any(k in job.location.lower() for k in cfg["location_keywords"]):
            return False
    return True


# --------------------------------------------------------------------------- #
# Job details: salary, sponsorship, E-Verify
# --------------------------------------------------------------------------- #
def fetch_details(job: Job) -> None:
    """Fill job.description (and salary if structured) from the posting itself."""
    try:
        if job.detail_url and "/wday/cxs/" in job.detail_url:
            info = get(job.detail_url, headers={"Accept": "application/json"}).json().get("jobPostingInfo", {})
            job.description = html_to_text(info.get("jobDescription", ""))
            return
        if job.detail_url and "recruitingCEJobRequisitionDetails" in job.detail_url:
            items = get(job.detail_url, headers={"Accept": "application/json"}).json().get("items", [{}])
            it = items[0] if items else {}
            job.description = html_to_text(" ".join(str(it.get(k, "") or "") for k in (
                "ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr",
                "CorporateDescriptionStr", "OrganizationDescriptionStr")))
            return
        if job.description:          # greenhouse / lever / rss already gave it
            return
        page = get(job.url).text
        ld = find_jobposting_jsonld(page)
        if ld:
            job.description = html_to_text(str(ld.get("description", "")))
            if not job.salary:
                job.salary = salary_from_jsonld(ld)
            if not job.posted:
                job.posted = str(ld.get("datePosted", ""))[:10]
        if not job.description:
            soup = BeautifulSoup(page, "html.parser")
            for t in soup(["script", "style", "nav", "header", "footer"]):
                t.decompose()
            job.description = " ".join(soup.get_text(" ").split())[:30000]
    except Exception:
        pass  # details are best-effort; the job still gets reported


def find_jobposting_jsonld(page: str) -> dict | None:
    soup = BeautifulSoup(page, "html.parser")
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(s.string or "")
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                if d.get("@type") == "JobPosting" or (isinstance(d.get("@type"), list) and "JobPosting" in d["@type"]):
                    return d
                stack.extend(v for v in d.values() if isinstance(v, (dict, list)))
            elif isinstance(d, list):
                stack.extend(d)
    return None


def format_range(lo, hi, currency="USD", interval="") -> str:
    def f(v):
        try:
            v = float(v)
        except (TypeError, ValueError):
            return ""
        return f"${v:,.2f}" if v < 1000 else f"${v:,.0f}"
    lo_s, hi_s = f(lo), f(hi)
    s = f"{lo_s} – {hi_s}" if lo_s and hi_s and lo_s != hi_s else (lo_s or hi_s)
    unit = {"hour": "/hr", "hourly": "/hr", "per-hour-wage": "/hr", "year": "/yr", "yearly": "/yr",
            "per-year-salary": "/yr", "annual": "/yr", "month": "/mo"}.get(str(interval).lower(), "")
    if currency and currency.upper() != "USD":
        s += f" {currency}"
    return (s + unit) if s else ""


def salary_from_jsonld(ld: dict) -> str:
    bs = ld.get("baseSalary") or ld.get("estimatedSalary")
    if isinstance(bs, list):
        bs = bs[0] if bs else None
    if not isinstance(bs, dict):
        return ""
    v = bs.get("value", {})
    if isinstance(v, dict):
        return format_range(v.get("minValue") or v.get("value"), v.get("maxValue"),
                            bs.get("currency", "USD"), v.get("unitText", ""))
    return format_range(v, None, bs.get("currency", "USD"))


_NUM = r"\$\s?\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?\s?[kK]?"
SALARY_RE = re.compile(
    rf"({_NUM})(?:\s*(?:-|–|—|to)\s*({_NUM}))?(?:\s*(?:USD))?"
    r"(?:\s*(?:(?:per|/|an?)\s*)?(hourly|hour|hr|year|yr|annum|annually)\b)?", re.I)
PAY_WORDS = re.compile(r"(salary|pay|compensation|range|wage|base|hourly|annual)", re.I)


def salary_from_text(text: str) -> str:
    best = ""
    for m in SALARY_RE.finditer(text or ""):
        lo, hi, unit = m.group(1), m.group(2), (m.group(3) or "").lower()

        def val(s):
            s = s.replace("$", "").replace(",", "").strip()
            mult = 1000 if s.lower().endswith("k") else 1
            return float(s.rstrip("kK")) * mult
        try:
            v = val(lo)
        except ValueError:
            continue
        context = text[max(0, m.start() - 120): m.start()]
        plausible = (15 <= v <= 150) or (25_000 <= v <= 400_000)
        if not plausible or not (hi or unit or PAY_WORDS.search(context)):
            continue
        s = lo.replace(" ", "") + (f" – {hi.replace(' ', '')}" if hi else "")
        if unit:
            s += "/hr" if unit in ("hour", "hr", "hourly") else "/yr"
        if hi:
            return s          # a range near pay words is the best signal
        best = best or s
    return best


SPONSOR_NO = re.compile("|".join([
    r"(not|unable to|cannot|can ?not|won'?t|will not|does not|do not|is not able to)\s+(be\s+)?(able\s+to\s+)?(offer|provide|sponsor|support)\w*\s*(\w+\s+){0,3}(visa|sponsor|h-?1b)",
    r"no\s+(visa\s+|immigration\s+)?sponsorship",
    r"sponsorship\s+(is\s+|will\s+)?not\s+(be\s+)?(available|offered|provided|considered)",
    r"without\s+(the\s+)?(need\s+for\s+)?(current\s+or\s+future\s+|future\s+)?(visa\s+|employer\s+|immigration\s+)?sponsorship",
    r"not\s+eligible\s+for\s+(visa\s+|immigration\s+)?sponsorship",
    r"(must|required to)\s+be\s+(a\s+)?u\.?s\.?\s+citizen",
    r"u\.?s\.?\s+citizenship\s+(is\s+)?required",
    r"(active|current)\s+(secret|top secret|ts/sci|security)\s+clearance",
]), re.I)
SPONSOR_YES = re.compile("|".join([
    r"(visa|h-?1b|immigration)\s+sponsorship\s+(is\s+)?(available|offered|provided|considered)",
    r"(will|can|may|able to|happy to|open to)\s+sponsor",
    r"sponsorship\s+(is\s+)?(available|offered|provided)",
    r"we\s+sponsor",
]), re.I)
AUTH_ONLY = re.compile(r"(authorized|eligible)\s+to\s+work\s+in\s+the\s+(u\.?s\.?|united states)", re.I)


def classify_sponsorship(text: str) -> str:
    if not text:
        return "Not stated (open link)"
    if SPONSOR_NO.search(text):
        return "No"
    if SPONSOR_YES.search(text):
        return "Yes"
    if AUTH_ONLY.search(text):
        return "Unclear (asks for US work authorization)"
    return "Not stated"


EVERIFY_RE = re.compile(r"\be\s?-?\s?verify\b", re.I)


def classify_everify(text: str, company_flag: str) -> str:
    if text and EVERIFY_RE.search(text):
        return "Yes (in posting)"
    flag = (company_flag or "").strip().lower()
    if flag in ("yes", "y", "true", "enrolled"):
        return "Yes (company enrolled)"
    if flag in ("no", "n", "false"):
        return "No"
    return "Not stated"


def enrich(job: Job, company_row: dict) -> Job:
    fetch_details(job)
    if not job.salary:
        job.salary = salary_from_text(job.description)
    job.salary = job.salary or "Not listed"
    job.sponsorship = classify_sponsorship(job.description)
    job.everify = classify_everify(job.description, company_row.get("e_verify", ""))
    return job


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #
def render_email(jobs: list[Job]) -> tuple[str, str]:
    jobs = sorted(jobs, key=lambda j: (j.company.lower(), j.title.lower()))
    text_lines = [f"{len(jobs)} new job(s) — {datetime.now():%Y-%m-%d %H:%M}", ""]
    rows = []
    for j in jobs:
        text_lines.append(f"• {j.company} — {j.title} ({j.location or 'location n/a'})\n"
                          f"  Salary: {j.salary} | Sponsorship: {j.sponsorship} | E-Verify: {j.everify}\n  {j.url}")
        e = htmllib.escape
        rows.append(
            f"<tr><td>{e(j.company)}</td><td><a href=\"{e(j.url)}\">{e(j.title)}</a></td>"
            f"<td>{e(j.location or '—')}</td><td>{e(j.salary)}</td><td>{e(j.sponsorship)}</td>"
            f"<td>{e(j.everify)}</td><td>{e(j.posted or '—')}</td></tr>")
    th = "".join(f"<th style='text-align:left;padding:6px;border-bottom:2px solid #ccc'>{h}</th>" for h in
                 ["Company", "Role (link)", "Location", "Salary", "Sponsorship", "E-Verify", "Posted"])
    html_body = (
        "<div style='font-family:Arial,sans-serif;font-size:13px'>"
        f"<p><b>{len(jobs)} new matching job(s)</b> found {datetime.now():%b %d, %Y %I:%M %p}.</p>"
        "<table style='border-collapse:collapse' cellpadding='6'>"
        f"<tr>{th}</tr>{''.join(rows)}</table>"
        "<p style='color:#666;font-size:12px'>Salary, sponsorship and E-Verify are read from each posting's text. "
        "'Not stated' means the posting doesn't say. Always confirm on the posting. "
        f"Check any employer's E-Verify enrollment at <a href='{EVERIFY_SEARCH}'>e-verify.gov</a>.</p></div>")
    return "\n".join(text_lines), html_body


def log_jobs(jobs: list[Job]) -> None:
    write_header = not NEW_JOBS_CSV.exists()
    with NEW_JOBS_CSV.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if write_header:
            w.writerow(["found_at", "company", "title", "location", "salary", "sponsorship", "everify", "posted", "url"])
        now = datetime.now(timezone.utc).isoformat(timespec="minutes")
        for j in jobs:
            w.writerow([now, j.company, j.title, j.location, j.salary, j.sponsorship, j.everify, j.posted, j.url])


def send_email(jobs: list[Job], summary: str = "") -> None:
    if jobs:
        text_body, html_body = render_email(jobs)
        subject = f"{len(jobs)} new Atlanta Data/BI job(s): " + ", ".join(sorted({j.company for j in jobs}))[:120]
    else:
        text_body = "No new matching jobs this run. Email delivery is working."
        html_body = f"<p style='font-family:Arial,sans-serif'>{text_body}</p>"
        subject = "Job watcher test run: email is working"
    if summary:
        text_body += "\n\n" + summary
        html_body += f"<pre style='font-size:12px;color:#555'>{htmllib.escape(summary)}</pre>"
    print(text_body)
    host, to = os.getenv("SMTP_HOST"), os.getenv("ALERT_TO")
    if not (host and to):
        print("(SMTP not configured; not emailing)")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = os.getenv("SMTP_USER", to)
    msg["To"] = to
    msg.attach(MIMEText(text_body, "plain"))
    msg.attach(MIMEText(html_body, "html"))
    with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587"))) as s:
        s.starttls()
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(msg)
    print(f"Emailed {to}")


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def check_company(row: dict, cfg: dict) -> tuple[dict, list[Job] | None, str]:
    method, target = row["watch_method"].strip(), row["watch_target"].strip()
    handler = HANDLERS.get(method)
    if not handler or not target:
        return row, None, f"skipped (method={method!r})"
    try:
        jobs = handler(row["company"], target, cfg)
    except Exception as e:
        return row, None, f"ERROR {type(e).__name__}: {str(e)[:120]}"
    return row, jobs, ""


def run(only: set[str] | None, health: bool, alert_on_first_run: bool, always_email: bool = False) -> int:
    cfg = load_config()
    state = load_state()
    rows = [r for r in load_companies(only) if r["watch_method"].strip() != "none"]
    report: list[tuple[str, str]] = []
    fresh: list[tuple[Job, dict]] = []
    now = datetime.now(timezone.utc).isoformat(timespec="minutes")

    with ThreadPoolExecutor(max_workers=cfg["max_workers"]) as pool:
        results = list(pool.map(lambda r: check_company(r, cfg), rows))

    for row, jobs, err in results:
        name = row["company"]
        if jobs is None:
            report.append((name, err))
            continue
        hits = [j for j in jobs if matches(j, cfg)]
        first_time = name not in state["initialized_companies"]
        new = [j for j in hits if j.key not in state["seen"]]
        for j in hits:
            state["seen"].setdefault(j.key, now)
        if first_time:
            state["initialized_companies"].append(name)
        if new and (not first_time or alert_on_first_run):
            fresh.extend((j, row) for j in new)
        status = f"{len(jobs)} postings, {len(hits)} match, {len(new)} new"
        if not jobs:
            status += "  <- 0 found: page may be JavaScript-built; use a search-results URL or an API method"
        report.append((name, status))

    fresh = fresh[: cfg["max_jobs_per_email"]]
    with ThreadPoolExecutor(max_workers=cfg["max_workers"]) as pool:
        new_jobs = list(pool.map(lambda jr: enrich(*jr), fresh))

    save_state(state)
    errors = sum(1 for _, st in report if st.startswith("ERROR"))
    empty = sum(1 for _, st in report if "0 found" in st)
    matched = sum(int(m.group(1)) for _, st in report if (m := re.search(r"(\d+) match", st)))
    summary = (f"Run summary: {len(rows)} companies checked, {matched} matching job(s) open, "
               f"{len(new_jobs)} new, {errors} sites errored, {empty} sites showed no job links.")
    print(summary)
    if new_jobs:
        log_jobs(new_jobs)
        send_email(new_jobs, summary if always_email else "")
    elif always_email:
        send_email([], summary)
    else:
        print("No new matching jobs this run.")
    if health:
        print("\nSource health:")
        for name, status in sorted(report):
            print(f"  {name[:45]:45s} {status}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="comma-separated company names (substring match)")
    ap.add_argument("--health", action="store_true", help="print per-company status")
    ap.add_argument("--alert-on-first-run", action="store_true",
                    help="the first time a company is checked, email its current matches instead of silently recording them")
    ap.add_argument("--always-email", action="store_true",
                    help="send an email even when nothing is new (used for manual test runs)")
    a = ap.parse_args()
    only = {s.strip().lower() for s in a.only.split(",")} if a.only else None
    sys.exit(run(only, a.health, a.alert_on_first_run, a.always_email))
