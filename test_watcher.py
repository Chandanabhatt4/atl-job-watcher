"""Offline tests: python -m pytest -q"""
import json
import pytest
import watcher as w


@pytest.fixture
def cfg():
    return w.load_config() | {"request_delay_seconds": 0}


def J(title, loc=""):
    return w.Job("C", title, "https://x.com/jobs/1", loc)


# ---------------- role matching ----------------
@pytest.mark.parametrize("title", [
    "Data Analyst", "Senior Data Analyst", "Data Analyst II", "Healthcare Data Analyst (Hybrid)",
    "Power BI Analyst", "Power BI Developer", "Sr. PowerBI Developer", "Analyst, Power BI Reporting",
    "Business Intelligence Analyst", "Business Intelligence Developer III", "BI Analyst", "BI Developer",
    "Developer - Business Intelligence", "Internal Audit Data Analyst",
])
def test_target_roles_match(cfg, title):
    assert w.matches(J(title, "Atlanta, GA"), cfg), title


@pytest.mark.parametrize("title", [
    "Data Engineer", "Software Developer", "Financial Analyst", "Director, Business Intelligence",
    "Data Analyst Intern", "Business Analyst", "Bilingual Customer Service Rep", "Principal Data Analyst",
])
def test_other_roles_rejected(cfg, title):
    assert not w.matches(J(title, "Atlanta, GA"), cfg), title


def test_location_filter(cfg):
    assert w.matches(J("Data Analyst", "Remote - US"), cfg)
    assert w.matches(J("Data Analyst", ""), cfg)            # unknown location is kept
    assert not w.matches(J("Data Analyst", "Austin, TX"), cfg)


# ---------------- sources ----------------
def test_greenhouse_parses_description():
    data = {"jobs": [{"title": "BI Developer", "absolute_url": "https://job-boards.greenhouse.io/q/jobs/1",
                      "location": {"name": "Atlanta"}, "updated_at": "2026-12-01T10:00:00Z",
                      "content": "&lt;p&gt;Pay range: $85,000 - $105,000. We are unable to sponsor visas.&lt;/p&gt;"}]}
    j = w.parse_greenhouse("Q", data)[0]
    assert j.posted == "2026-12-01" and "unable to sponsor" in j.description


def test_lever_salary_range():
    data = [{"text": "Power BI Developer", "hostedUrl": "https://jobs.lever.co/x/abc", "createdAt": 1764547200000,
             "categories": {"location": "Atlanta, GA"}, "descriptionPlain": "Build dashboards.",
             "salaryRange": {"min": 90000, "max": 115000, "currency": "USD", "interval": "per-year-salary"}}]
    j = w.parse_lever("X", data)[0]
    assert j.salary == "$90,000 – $115,000/yr"


def test_workday_detail_url():
    data = {"jobPostings": [{"title": "Data Analyst", "externalPath": "/job/Atlanta/Data-Analyst_JR-1",
                             "locationsText": "Atlanta, GA"}]}
    j = w.parse_workday("Acme", "https://acme.wd1.myworkdayjobs.com/Ext",
                        "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Ext", data)[0]
    assert j.url == "https://acme.wd1.myworkdayjobs.com/Ext/job/Atlanta/Data-Analyst_JR-1"
    assert j.detail_url == "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Ext/job/Atlanta/Data-Analyst_JR-1"


def test_oracle():
    data = {"items": [{"requisitionList": [{"Id": "19686", "Title": "BI Analyst", "PrimaryLocation": "Atlanta, GA"}]}]}
    j = w.parse_oracle("S", "h.oraclecloud.com", "SiteJobs", data)[0]
    assert j.url.endswith("/sites/SiteJobs/job/19686") and "ById;Id=%2219686%22" in j.detail_url


def test_rss():
    xml = b"""<rss><channel><item><title>Data Analyst</title>
      <link>https://careers.equifax.com/en/jobs/j1/data-analyst/</link></item></channel></rss>"""
    assert w.parse_rss("Equifax", xml)[0].title == "Data Analyst"


def test_html_generic(cfg):
    page = """<a href="/en/jobs/">Search Jobs</a>
      <a href="/job/21837311/bi-analyst-atlanta-ga">Business Intelligence Analyst</a>
      <a href="/jobs/R0073138-0">Power BI Developer</a>
      <a href="/jobs/R0073139-0">Senior Director, Analytics</a>"""
    jobs = w.parse_html("T", "https://jobs.example.com/en/jobs/", page)
    assert [j.title for j in jobs if w.matches(j, cfg)] == ["Business Intelligence Analyst", "Power BI Developer"]


# ---------------- salary ----------------
@pytest.mark.parametrize("text,expected", [
    ("The pay range for this role is $85,000 - $105,000 per year.", "$85,000 – $105,000/yr"),
    ("Compensation: $45.00 – $55.00 per hour", "$45.00 – $55.00/hr"),
    ("Salary: $95K to $120K", "$95K – $120K"),
    ("Base salary $110,000 annually plus bonus", "$110,000/yr"),
    ("We offer $5,000 tuition reimbursement and a $500 wellness stipend.", ""),
    ("No pay info here.", ""),
])
def test_salary_from_text(text, expected):
    assert w.salary_from_text(text) == expected


def test_salary_from_jsonld():
    page = """<script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting",
      "title":"BI Developer","datePosted":"2026-12-03","description":"&lt;p&gt;E-Verify employer.&lt;/p&gt;",
      "baseSalary":{"@type":"MonetaryAmount","currency":"USD",
      "value":{"@type":"QuantitativeValue","minValue":80000,"maxValue":100000,"unitText":"YEAR"}}}</script>"""
    ld = w.find_jobposting_jsonld(page)
    assert w.salary_from_jsonld(ld) == "$80,000 – $100,000/yr"


# ---------------- sponsorship / E-Verify ----------------
@pytest.mark.parametrize("text,expected", [
    ("We are unable to sponsor visas for this position.", "No"),
    ("Candidates must be authorized to work in the US without current or future sponsorship.", "No"),
    ("Visa sponsorship is not available.", "No"),
    ("This role does not offer H-1B sponsorship.", "No"),
    ("The company will not provide sponsorship.", "No"),
    ("Must be a U.S. citizen.", "No"),
    ("H-1B sponsorship is available for qualified candidates.", "Yes"),
    ("We are open to sponsoring the right candidate. We can sponsor.", "Yes"),
    ("Applicants must be authorized to work in the United States.", "Unclear (asks for US work authorization)"),
    ("Great benefits and hybrid work.", "Not stated"),
    ("", "Not stated (open link)"),
])
def test_sponsorship(text, expected):
    assert w.classify_sponsorship(text) == expected


def test_everify():
    assert w.classify_everify("We participate in E-Verify.", "") == "Yes (in posting)"
    assert w.classify_everify("This employer uses E Verify", "") == "Yes (in posting)"
    assert w.classify_everify("nothing", "Yes") == "Yes (company enrolled)"
    assert w.classify_everify("nothing", "") == "Not stated"
    assert w.classify_everify("Please verify your email", "") == "Not stated"


# ---------------- end to end ----------------
def test_end_to_end(tmp_path, monkeypatch, cfg):
    monkeypatch.setattr(w, "STATE_JSON", tmp_path / "seen.json")
    monkeypatch.setattr(w, "NEW_JOBS_CSV", tmp_path / "log.csv")
    csv_path = tmp_path / "companies.csv"
    csv_path.write_text("company,careers_url,location,size,industry,platform,link_checked,notes,watch_method,watch_target,e_verify\n"
                        "Acme,u,Atlanta,Large (500+),x,Greenhouse,Yes,,greenhouse,acme,Yes\n"
                        "Nope,u,Atlanta,Small (<150),x,,No,,none,,\n")
    monkeypatch.setattr(w, "COMPANIES_CSV", csv_path)
    monkeypatch.setattr(w, "CONFIG_JSON", tmp_path / "none.json")
    sent = []
    monkeypatch.setattr(w, "send_email", lambda jobs: sent.append(jobs))
    feed = {"jobs": [{"title": "Data Analyst", "absolute_url": "https://g.io/acme/jobs/1", "location": {"name": "Atlanta"},
                      "content": "Salary range $70,000 - $85,000. Sponsorship is not available."},
                     {"title": "Account Executive", "absolute_url": "https://g.io/acme/jobs/9", "location": {"name": "Atlanta"}}]}
    monkeypatch.setitem(w.HANDLERS, "greenhouse", lambda c, t, cfg: w.parse_greenhouse(c, feed))

    w.run(None, False, alert_on_first_run=True)          # first run with alert: current matches sent
    assert len(sent) == 1 and len(sent[0]) == 1
    j = sent[0][0]
    assert (j.company, j.title, j.salary, j.sponsorship, j.everify) == \
           ("Acme", "Data Analyst", "$70,000 – $85,000", "No", "Yes (company enrolled)")

    w.run(None, False, alert_on_first_run=True)          # nothing new: no email
    assert len(sent) == 1

    feed["jobs"].append({"title": "Power BI Developer", "absolute_url": "https://g.io/acme/jobs/2",
                         "location": {"name": "Alpharetta, GA"}, "content": "We participate in E-Verify."})
    w.run(None, False, alert_on_first_run=True)
    assert [x.title for x in sent[1]] == ["Power BI Developer"] and sent[1][0].everify == "Yes (in posting)"
    assert sent[1][0].salary == "Not listed" and sent[1][0].sponsorship == "Not stated"


def test_email_render():
    j = w.Job("Acme & Co", "BI Analyst", "https://x.com/j/1", "Atlanta, GA", "2026-12-05",
              "$80,000 – $90,000/yr", "No", "Yes (in posting)")
    text, html = w.render_email([j])
    for s in ("Acme &amp; Co", "https://x.com/j/1", "$80,000 – $90,000/yr", "Yes (in posting)", "Sponsorship"):
        assert s in html
    assert "BI Analyst" in text


def test_companies_csv_is_valid():
    rows = w.load_companies()
    assert len(rows) >= 400
    names = [r["company"] for r in rows]
    assert len(names) == len(set(names))
    for r in rows:
        assert r["watch_method"] in w.HANDLERS or r["watch_method"] == "none", r
        assert r["careers_url"].startswith("https://"), r
        assert "e_verify" in r
        if r["watch_method"] != "none":
            assert r["watch_target"], r


class _Resp:
    def __init__(self, text="", data=None):
        self.text, self._data = text, data
    def json(self):
        return self._data


def test_fetch_details_html_jsonld(monkeypatch):
    page = """<html><script type="application/ld+json">[{"@type":"Organization"},{"@type":"JobPosting",
      "datePosted":"2026-12-04","description":"<p>Hybrid in Atlanta. We will not sponsor visas. E-Verify participant.</p>",
      "baseSalary":{"currency":"USD","value":{"minValue":40,"maxValue":48,"unitText":"HOUR"}}}]</script></html>"""
    monkeypatch.setattr(w, "get", lambda url, **kw: _Resp(text=page))
    j = w.enrich(w.Job("Acme", "BI Analyst", "https://jobs.acme.com/job/123"), {"e_verify": ""})
    assert (j.salary, j.sponsorship, j.everify, j.posted) == ("$40.00 – $48.00/hr", "No", "Yes (in posting)", "2026-12-04")


def test_fetch_details_workday(monkeypatch):
    data = {"jobPostingInfo": {"jobDescription": "<p>Salary range: $75,000 - $95,000 per year. Sponsorship available.</p>"}}
    monkeypatch.setattr(w, "get", lambda url, **kw: _Resp(data=data))
    j = w.Job("Acme", "Data Analyst", "https://a.wd1.myworkdayjobs.com/Ext/job/x",
              detail_url="https://a.wd1.myworkdayjobs.com/wday/cxs/a/Ext/job/x")
    w.enrich(j, {})
    assert (j.salary, j.sponsorship) == ("$75,000 – $95,000/yr", "Yes")


def test_unreachable_posting_still_reported(monkeypatch):
    def boom(url, **kw):
        raise ConnectionError("down")
    monkeypatch.setattr(w, "get", boom)
    j = w.enrich(w.Job("Acme", "Data Analyst", "https://x.com/job/1"), {})
    assert (j.salary, j.sponsorship, j.everify) == ("Not listed", "Not stated (open link)", "Not stated")
