"""
The Root Cause Check — Render service.

Serves the diagnostic, stores completed runs, and gives the team two protected views of them.
Storage is a convenience, never a startup dependency: if the disk is missing the app still boots,
still serves, still logs and still emails, and says so honestly through /api/config.

Start command:  gunicorn app --bind 0.0.0.0:$PORT --workers 2 --timeout 60
(`gunicorn app` resolves the module-level `application` below; `gunicorn app:app` also works.)
"""

import csv
import hmac
import html
import io
import json
import os
import re
import threading
import urllib.request
from datetime import datetime, timezone

from flask import Flask, Response, jsonify, request, send_from_directory

# ---------------------------------------------------------------- per build --
DIAGNOSTIC_NAME = "The Root Cause Check"
CLIENT_NAME = "Returnalyze"
SIGNATURE_LABEL = "Returns a year with no known root cause"   # e.g. "Systems outside the region", "Manual workarounds"

# ------------------------------------------------------------------ config --
APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")
REQUESTED_DIR = os.environ.get("DATA_DIR", "/var/data")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
LEAD_TO = os.environ.get("LEAD_TO", "")
LEAD_FROM = os.environ.get("LEAD_FROM", "onboarding@resend.dev")

MAX_BODY_BYTES = 64 * 1024
MAX_TEXT = 300          # a single short field
MAX_LONG = 1200         # a question or an answer sentence
MAX_LIST = 60           # gaps, answers, not-sure entries
MAX_REASONS = 20

EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9]([A-Za-z0-9.-]{0,190}[A-Za-z0-9])?\.[A-Za-z]{2,24}$")

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_BODY_BYTES
application = app  # so `gunicorn app` works


# ----------------------------------------------------------------- storage --
def pick_data_dir():
    candidates = [REQUESTED_DIR, "/var/data", os.path.join(APP_DIR, "data"), "/tmp/leads"]
    seen = []
    for c in candidates:
        if not c or c in seen:
            continue
        seen.append(c)
        try:
            os.makedirs(c, exist_ok=True)
            probe = os.path.join(c, ".write_test")
            with open(probe, "w") as fh:
                fh.write("ok")
            os.remove(probe)
            print("[storage] using " + c, flush=True)
            return c
        except Exception as exc:
            print("[storage] cannot use " + c + ": " + repr(exc), flush=True)
    print("[storage] no writable directory found; leads will still be logged and emailed", flush=True)
    return None


DATA_DIR = pick_data_dir()
LEADS_PATH = os.path.join(DATA_DIR, "leads.json") if DATA_DIR else None
EPHEMERAL = bool(DATA_DIR) and os.path.abspath(DATA_DIR) != os.path.abspath(REQUESTED_DIR)
_lock = threading.Lock()


def read_leads():
    if not LEADS_PATH or not os.path.exists(LEADS_PATH):
        return []
    try:
        with open(LEADS_PATH) as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception as exc:
        print("[storage] could not read leads: " + repr(exc), flush=True)
        return []


def write_lead(lead):
    if not LEADS_PATH:
        raise RuntimeError("no writable storage")
    with _lock:
        leads = read_leads()
        leads.append(lead)
        tmp = LEADS_PATH + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(leads, fh, indent=1)
        os.replace(tmp, LEADS_PATH)


# -------------------------------------------------------------- validation --
def clip(value, limit):
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    value = value.replace("\r", " ").strip()
    return value[:limit]


def num(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return round(f, 2)


def clean_gaps(raw):
    out = []
    if not isinstance(raw, list):
        return out
    for g in raw[:MAX_LIST]:
        if not isinstance(g, dict):
            continue
        out.append({
            "area": clip(g.get("area"), MAX_TEXT),
            "question": clip(g.get("question"), MAX_LONG),
            "answer": clip(g.get("answer"), MAX_LONG),
            "score": num(g.get("score")),
            "severity": clip(g.get("severity"), 20),
        })
    return out


def clean_answers(raw):
    out = []
    if not isinstance(raw, list):
        return out
    for a in raw[:MAX_LIST]:
        if not isinstance(a, dict):
            continue
        out.append({
            "question": clip(a.get("question"), MAX_LONG),
            "answer": clip(a.get("answer"), MAX_LONG),
            "effect": clip(a.get("effect"), MAX_LONG),
        })
    return out


def clean_meta(raw):
    """Client-specific extras: a small flat map of scalars, bounded on both sides."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in list(raw.items())[:20]:
        key = clip(k, 40)
        if not key:
            continue
        out[key] = num(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else clip(v, MAX_TEXT)
    return out


def validate_lead(data):
    """Returns (lead, error). Nothing reaches storage that did not come through here."""
    if not isinstance(data, dict):
        return None, "body must be a JSON object"

    name = clip(data.get("name"), MAX_TEXT)
    org = clip(data.get("org"), MAX_TEXT)
    email = clip(data.get("email"), MAX_TEXT).lower()

    if not name:
        return None, "name is required"
    if not org:
        return None, "organisation is required"
    if not EMAIL_RE.match(email):
        return None, "a valid work email is required"

    lead = {
        "name": name,
        "org": org,
        "email": email,
        "seat": clip(data.get("seat"), MAX_TEXT),
        "verdict": clip(data.get("verdict"), MAX_TEXT),
        "headline": clip(data.get("headline"), MAX_LONG),
        "weakest": clip(data.get("weakest"), MAX_TEXT),
        "weakest_score": num(data.get("weakest_score")),
        "overall": num(data.get("overall")),
        "signature_label": clip(data.get("signature_label"), MAX_TEXT) or SIGNATURE_LABEL,
        "signature_value": num(data.get("signature_value")) if num(data.get("signature_value")) is not None
                           else clip(data.get("signature_value"), MAX_TEXT),
        "goal": clip(data.get("goal"), MAX_LONG),
        "decider": clip(data.get("decider"), MAX_LONG),
        "gaps": clean_gaps(data.get("gaps")),
        "not_sure": [clip(x, MAX_LONG) for x in (data.get("not_sure") or [])[:MAX_LIST]]
                    if isinstance(data.get("not_sure"), list) else [],
        "answers": clean_answers(data.get("answers")),
        "meta": clean_meta(data.get("meta")),
        "fit_band": clip(data.get("fit_band"), 20).upper(),
        "fit_points": num(data.get("fit_points")),
        "fit_reasons": [clip(x, MAX_LONG) for x in (data.get("fit_reasons") or [])[:MAX_REASONS]]
                       if isinstance(data.get("fit_reasons"), list) else [],
        "fit_motion": clip(data.get("fit_motion"), MAX_LONG),
        "received": datetime.now(timezone.utc).isoformat(),
    }
    if lead["fit_band"] not in ("PRIORITY", "CORE", "POSSIBLE", "WATCH", ""):
        lead["fit_band"] = ""
    return lead, None


# ------------------------------------------------------------------- email --
def send_email(lead):
    if not (RESEND_API_KEY and LEAD_TO):
        return
    lines = [
        "New " + DIAGNOSTIC_NAME + " completion",
        "",
        "Name: " + lead["name"],
        "Organisation: " + lead["org"],
        "Email: " + lead["email"],
        "Seat: " + lead["seat"],
        "Verdict: " + lead["verdict"],
        "Weakest: " + lead["weakest"] + " at " + str(lead["weakest_score"]),
        (lead["signature_label"] or "Signature figure") + ": " + str(lead["signature_value"]),
        "Fit: " + lead["fit_band"] + " (" + str(lead["fit_points"]) + ")",
        "Next move: " + lead["fit_motion"],
        "",
        "Gaps:",
    ]
    for g in lead["gaps"]:
        lines.append("  " + g["area"] + " " + str(g["score"]) + " : " + g["answer"])
    lines.append("")
    lines.append("Could not answer:")
    for n in lead["not_sure"]:
        lines.append("  " + n)
    body = {
        "from": LEAD_FROM,
        "to": [LEAD_TO],
        "subject": DIAGNOSTIC_NAME + " lead: " + (lead["org"] or lead["name"]),
        "text": "\n".join(lines),
    }
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + RESEND_API_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print("[email] resend status " + str(resp.status), flush=True)
    except Exception as exc:
        print("[email] failed: " + repr(exc), flush=True)


# ------------------------------------------------------------------ routes --
@app.after_request
def harden(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    return resp


@app.errorhandler(413)
def too_large(_):
    return jsonify({"ok": False, "error": "payload too large"}), 413


@app.route("/healthz")
def healthz():
    return "ok", 200


@app.route("/api/config")
def config():
    return jsonify({
        "mode": "live",
        "diagnostic": DIAGNOSTIC_NAME,
        "client": CLIENT_NAME,
        "email_enabled": bool(RESEND_API_KEY and LEAD_TO),
        "storage": "none" if not DATA_DIR else ("ephemeral" if EPHEMERAL else "disk"),
    })


@app.route("/api/lead", methods=["POST"])
def lead():
    data = request.get_json(silent=True)
    lead_row, err = validate_lead(data)
    if err:
        return jsonify({"ok": False, "error": err}), 400

    # Minimal log line: enough to know a lead arrived, no PII beyond the organisation.
    print("LEAD " + json.dumps({
        "org": lead_row["org"], "verdict": lead_row["verdict"],
        "fit": lead_row["fit_band"], "points": lead_row["fit_points"],
        "gaps": len(lead_row["gaps"]),
    }), flush=True)

    stored = False
    try:
        write_lead(lead_row)
        stored = True
    except Exception as exc:
        print("[storage] lead not stored: " + repr(exc), flush=True)

    threading.Thread(target=send_email, args=(lead_row,), daemon=True).start()
    return jsonify({
        "ok": True,
        "stored": stored,
        "emailed": bool(RESEND_API_KEY and LEAD_TO),
    })


def guard():
    """Constant-time key check. Header preferred, query string still accepted."""
    supplied = request.headers.get("X-Admin-Key") or request.args.get("key", "")
    if not ADMIN_KEY or not supplied or not hmac.compare_digest(str(supplied), str(ADMIN_KEY)):
        return Response("unauthorised", status=401, mimetype="text/plain")
    return None


BAND_ORDER = {"PRIORITY": 0, "CORE": 1, "POSSIBLE": 2, "WATCH": 3}


def sorted_leads():
    return sorted(
        read_leads(),
        key=lambda l: (BAND_ORDER.get(str(l.get("fit_band")), 9), -(l.get("fit_points") or 0)),
    )


def esc(value):
    """Everything respondent-supplied passes through here before it reaches HTML."""
    return html.escape("" if value is None else str(value), quote=True)


ADMIN_CSS = (
    "body{background:#12161f;color:#eef1f7;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;margin:0;padding:28px}"
    "h1{font-size:20px;margin:0 0 6px}.sub{color:#9aa3b8;font-size:13px;margin-bottom:20px}"
    ".card{background:#1a2030;border:1px solid #2b3348;border-radius:14px;padding:16px;margin-bottom:14px;max-width:860px}"
    ".hd{display:flex;justify-content:space-between;gap:12px;font-size:17px;flex-wrap:wrap}"
    ".band{font-size:12px;border-radius:999px;padding:3px 10px;background:#2b3348}"
    ".bPRIORITY{background:#b3402a}.bCORE{background:#2a49b3}.bPOSSIBLE{background:#0f7f8a}.bWATCH{background:#39415c}"
    ".m{color:#9aa3b8;font-size:13px;margin-top:6px}.ts{opacity:.6}"
    ".sec{margin-top:12px;font-size:11px;letter-spacing:.1em;color:#79839e}"
    ".g{font-size:13px;margin-top:4px}"
    ".warn{background:#4a3208;border:1px solid #a97a10;border-radius:12px;padding:12px;margin-bottom:18px;max-width:860px;font-size:13px}"
)


@app.route("/admin/sheet")
def sheet():
    bad = guard()
    if bad:
        return bad

    rows = []
    for l in sorted_leads():
        gaps = "".join(
            "<div class='g'>" + esc(g.get("area")) + " &middot; " + esc(g.get("score"))
            + " &middot; " + esc(g.get("answer")) + "</div>"
            for g in (l.get("gaps") or [])
        )
        ns = "".join("<div class='g'>" + esc(n) + "</div>" for n in (l.get("not_sure") or []))
        meta = "".join(
            "<div class='g'>" + esc(k) + ": " + esc(v) + "</div>"
            for k, v in (l.get("meta") or {}).items()
        )
        band = str(l.get("fit_band") or "")
        band_class = band if band in BAND_ORDER else "WATCH"
        rows.append(
            "<div class='card'>"
            + "<div class='hd'><b>" + esc(l.get("org") or "unknown") + "</b>"
            + "<span class='band b" + esc(band_class) + "'>" + esc(band or "unscored")
            + " " + esc(l.get("fit_points")) + "</span></div>"
            + "<div class='m'>" + esc(l.get("name")) + " &middot; " + esc(l.get("email"))
            + " &middot; " + esc(l.get("seat")) + "</div>"
            + "<div class='m'>Verdict " + esc(l.get("verdict"))
            + " &middot; weakest " + esc(l.get("weakest")) + " at " + esc(l.get("weakest_score"))
            + " &middot; " + esc(l.get("signature_label")) + " " + esc(l.get("signature_value")) + "</div>"
            + "<div class='m'>Goal: " + esc(l.get("goal")) + "</div>"
            + "<div class='m'>Next move: " + esc(l.get("fit_motion")) + "</div>"
            + "<div class='sec'>WORST ANSWERS</div>" + (gaps or "<div class='g'>none</div>")
            + "<div class='sec'>COULD NOT ANSWER</div>" + (ns or "<div class='g'>none</div>")
            + ("<div class='sec'>FIGURES</div>" + meta if meta else "")
            + "<div class='m ts'>" + esc(l.get("received")) + "</div>"
            + "</div>"
        )

    banner = ""
    if not DATA_DIR:
        banner = ("<div class='warn'>No writable storage on this instance. Leads are logged and "
                  "emailed only, and nothing on this page will persist.</div>")
    elif EPHEMERAL:
        banner = ("<div class='warn'>Storage is ephemeral. The requested disk at "
                  + esc(REQUESTED_DIR) + " was not available, so leads are written to "
                  + esc(DATA_DIR) + " and a redeploy will wipe them.</div>")

    page = ("<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>" + esc(DIAGNOSTIC_NAME) + " leads</title><style>" + ADMIN_CSS + "</style></head>"
            "<body><h1>" + esc(DIAGNOSTIC_NAME) + " leads</h1>"
            "<div class='sub'>" + str(len(rows)) + " completed, best fit first. "
            "CSV at /admin/leads.csv with the same key.</div>"
            + banner + ("".join(rows) or "<div class='card'>No leads yet.</div>")
            + "</body></html>")
    resp = Response(page, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/admin/leads.csv")
def leads_csv():
    bad = guard()
    if bad:
        return bad
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["received", "fit_band", "fit_points", "name", "org", "email", "seat", "verdict",
                "weakest", "weakest_score", "overall", "signature_label", "signature_value",
                "goal", "decider", "gap_count", "not_sure_count", "next_move"])
    for l in sorted_leads():
        w.writerow([l.get("received"), l.get("fit_band"), l.get("fit_points"), l.get("name"),
                    l.get("org"), l.get("email"), l.get("seat"), l.get("verdict"), l.get("weakest"),
                    l.get("weakest_score"), l.get("overall"), l.get("signature_label"),
                    l.get("signature_value"), l.get("goal"), l.get("decider"),
                    len(l.get("gaps") or []), len(l.get("not_sure") or []), l.get("fit_motion")])
    resp = Response(buf.getvalue(), mimetype="text/csv")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Disposition"] = "attachment; filename=leads.csv"
    return resp


@app.route("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/<path:path>")
def static_files(path):
    return send_from_directory(STATIC_DIR, path)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
