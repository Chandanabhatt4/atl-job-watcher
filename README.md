# Atlanta Data / BI job watcher

Every hour this checks **472 Atlanta-area employers** (large, mid-size and small, within ~30 miles)
and emails you **new** postings for:

- Data Analyst
- Power BI Analyst / Power BI Developer
- Business Intelligence Analyst / Business Intelligence Developer (incl. "BI Analyst", "BI Developer")

Each email lists **company, role (linked), location, salary, sponsorship, E-Verify and posted date**.

## Set it up (about 15 minutes, free)
1. **Create a private GitHub repo** and upload everything in this folder (keep the `.github` folder).
2. **Make a Gmail app password**: Google Account → Security → 2-Step Verification → App passwords →
   create one called "job watcher". Copy the 16-character password.
3. **Add three secrets** in the repo: Settings → Secrets and variables → Actions → New repository secret
   - `SMTP_USER`: your Gmail address
   - `SMTP_PASS`: the app password
   - `ALERT_TO`: the address that should get the alerts (can be the same Gmail)
4. **Turn it on**: Actions tab → enable workflows → "Hourly job watch" → **Run workflow**.
   Your first email shows every matching job that's open right now. After that you only get
   **new** postings, at most once an hour, and no email when nothing new appears.

GitHub can start scheduled runs a few minutes late at busy times, which is normal. A full pass over
all companies takes roughly 5–15 minutes.

## What the columns mean
| Column | How it's found |
|---|---|
| Salary | The posting's structured pay data, else a pay range in the text. Georgia doesn't require pay ranges, so many say **Not listed**. |
| Sponsorship | Read from the posting text: **No** (e.g. "unable to sponsor", "without sponsorship", "US citizen required"), **Yes** ("sponsorship available"), **Unclear** (only asks for US work authorization), or **Not stated**. |
| E-Verify | **Yes (in posting)** if the posting mentions E-Verify; **Yes (company enrolled)** if you marked the company `Yes` in the `e_verify` column; otherwise **Not stated**. Look employers up at https://www.e-verify.gov/e-verify-employer-search |

Always confirm details on the posting before applying, especially sponsorship.

## Files
| File | What it is |
|---|---|
| `companies.csv` | The company list (same as the Sheet). Edit links, `watch_method`, `e_verify` here |
| `config.json` | Which job titles count (`role_patterns`), title words to skip, locations to keep |
| `watcher.py` | The checker |
| `.github/workflows/hourly.yml` | Runs it every hour |
| `seen_jobs.json`, `new_jobs_log.csv` | Created by the runs: what's been seen, and a log of every job emailed |
| `test_watcher.py` | Offline tests (`python -m pytest -q`) |

Updated the Sheet? Download it as CSV, rename it `companies.csv`, and replace the file in the repo.

## How each company is checked (`watch_method`)
| Method | When to use | `watch_target` |
|---|---|---|
| `greenhouse` | URL contains `greenhouse.io/<token>` | the token, e.g. `qgenda` |
| `lever` | URL contains `jobs.lever.co/<handle>` | the handle |
| `workday` | URL contains `myworkdayjobs.com` | `https://<tenant>.wdN.myworkdayjobs.com/<Site>` |
| `oracle` | URL contains `oraclecloud.com/hcmUI/CandidateExperience` | `<host>\|<siteNumber>` |
| `rss` | site offers a jobs feed | feed URL |
| `html` | everything else | a careers or **search-results** page URL |
| `none` | careers page not found yet (link is a web search) | leave blank until you find the page |

API methods (greenhouse, lever, workday, oracle, rss) are the most reliable and give the best
salary/sponsorship detail. `html` collects links that look like job postings.

## Tune it after the first run
Open the run log (Actions → latest run → "Check career pages") and look at "Source health":
- **`0 found`**: the page builds its job list with JavaScript. On the company's site, search
  "data analyst" in Atlanta and paste **that results URL** into `watch_target`. If the job links go
  to `myworkdayjobs.com`, `greenhouse.io`, `lever.co` or `oraclecloud.com`, switch `watch_method` to match.
- **`ERROR ... 404 / 403`**: the link moved or the site blocks bots: fix the URL.
- **75 rows use `none`**: small firms whose careers page wasn't found. Paste one in and set `html`.

To try it on your laptop first:
```bash
pip install -r requirements.txt
python watcher.py --only "QGenda,Equifax,Cox" --health --alert-on-first-run
```
Without the SMTP variables set, it prints the digest instead of emailing.

Be polite to sites: hourly is fine; keep `request_delay_seconds` at 1 or more.
