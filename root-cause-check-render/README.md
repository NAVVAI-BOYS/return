# The Root Cause Check · Returnalyze

A single-page diagnostic: 13 questions, the full report on screen, and every
completed run delivered to you in three places at once.

## Read this first, it is the one thing that breaks deploys

`render.yaml` only applies when it sits at the **repository root**. If you unzip this into a
subfolder and push that, Render never reads the blueprint, no disk is created, and `DATA_DIR`
points at a mount that does not exist. Two ways to get it right:

1. **Blueprint (recommended).** Put `app.py`, `requirements.txt`, `render.yaml`, `.gitignore` and
   `static/` at the top level of the repo, push, then in Render choose **New → Blueprint** and
   point it at the repo.
2. **By hand.** Create a new Web Service, set the build and start commands below, add a disk under
   **Disks** with mount path `/var/data`, and set the environment variables yourself.

The app boots either way. Storage is a convenience, never a startup dependency: if the disk is
missing it logs the reason, falls back to a writable directory, keeps serving, keeps logging every
lead and keeps emailing. The admin sheet tells you which of the three states it is in.

## Commands

| Setting | Value |
| --- | --- |
| Build command | `pip install -r requirements.txt` |
| Start command | `gunicorn app --bind 0.0.0.0:$PORT --workers 2 --timeout 60` |
| Health check path | `/healthz` |
| Disk mount path | `/var/data` |

## Environment variables

| Variable | Required | What it does |
| --- | --- | --- |
| `ADMIN_KEY` | **yes** | Key for the two admin routes. `render.yaml` generates one for you. Without it both admin routes return 401. |
| `DATA_DIR` | no | Where `leads.json` is written. Defaults to `/var/data`. |
| `RESEND_API_KEY` | no | Set together with `LEAD_TO` to switch on email delivery. |
| `LEAD_TO` | no | Inbox that receives each completed diagnostic. |
| `LEAD_FROM` | no | Verified Resend sender. Defaults to the Resend onboarding address. |

Email is off until both `RESEND_API_KEY` and `LEAD_TO` are set. The page asks `/api/config` when it
loads and tells the reader the truth about where their answers went, so nothing on screen claims an
email was sent when it was not.

## Where completed diagnostics land

1. A `LEAD` line in the Render log — organisation, verdict, fit band, gap count. No personal data
   beyond the organisation name.
2. `leads.json` on the mounted disk.
3. An email through Resend, sent on a background thread so a slow API never delays the page.

## Routes

| Route | What it is |
| --- | --- |
| `/` | The diagnostic. |
| `/healthz` | Returns `ok`. Render pings this. |
| `/api/config` | Delivery state the page reads on load. |
| `/api/lead` | Where a completed diagnostic posts. Validated server-side; 400 on bad input, 413 over 64 KB. |
| `/admin/sheet` | Call-prep sheet, best fit first. Key in the `X-Admin-Key` header or `?key=`. |
| `/admin/leads.csv` | The same leads as CSV. |

Both admin routes return 401 without the key, and every respondent-supplied value on the sheet is
HTML-escaped.

## The fit read

Every lead carries an internal band and score the respondent never sees: PRIORITY, CORE, POSSIBLE, WATCH. It is
weighted so pain outranks size, which keeps healthy prospects out of the top of the sheet. It is
not the same number as the diagnostic verdict the respondent received.

## Local run

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
ADMIN_KEY=dev gunicorn app --bind 127.0.0.1:8000 --workers 2 --timeout 60
# http://127.0.0.1:8000  ·  http://127.0.0.1:8000/admin/sheet?key=dev
```
