"""Fill your *approved* applications in a visible browser. You press Submit.

    pip install playwright && playwright install chromium     (once; not needed on the server)
    set GRADIENT_ADMIN_TOKEN=...            (the owner password, same as the /apply page)
    python scripts/apply_assist.py --api https://gradient-fau6.onrender.com

For each approved role it opens the employer's own application form (Greenhouse, Lever,
Ashby), fills the fields your CV answers, attaches the CV prepared for that role, and pastes
the cover letter. Consent and acknowledgement checkboxes are left for you. Then it stops. You read the form, answer anything listed under "needs you",
handle any CAPTCHA or login yourself, and click Submit. Back in this window press Enter to mark
it applied, or type s to skip it for now. The script never clicks Submit.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import urllib.request
from pathlib import Path

LEVER = {"full_name": "name", "email": "email", "phone": "phone", "location": "location",
         "linkedin": "urls[LinkedIn]", "github": "urls[GitHub]", "portfolio": "urls[Portfolio]", "cover_letter": "comments"}
ASHBY = {"full_name": "_systemfield_name", "email": "_systemfield_email"}
GREENHOUSE = {"first_name": "first_name", "last_name": "last_name", "email": "email", "phone": "phone"}
LABELS = {"full_name": r"^\s*(full |legal )?name", "first_name": r"first name", "last_name": r"last name", "email": r"e-?mail",
          "phone": r"phone", "linkedin": r"linkedin", "github": r"github", "portfolio": r"portfolio|website",
          "location": r"location|city"}


def api(base: str, token: str, path: str, method: str = "GET", body: dict | None = None):
    req = urllib.request.Request(base.rstrip("/") + "/api/owner" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"X-Admin-Token": token, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    return data if path.endswith(".pdf") or "cv.pdf" in path else json.loads(data)


def fill(page, selector: str, value: str) -> bool:
    if not value:
        return False
    loc = page.locator(selector)
    if loc.count() and loc.first.is_visible() and loc.first.is_editable():
        if not loc.first.input_value():
            loc.first.fill(value)
        return True
    return False


def fill_by_label(page, pattern: str, value: str) -> bool:
    if not value:
        return False
    loc = page.get_by_label(re.compile(pattern, re.I))
    for i in range(min(loc.count(), 3)):
        el = loc.nth(i)
        try:
            if el.is_visible() and el.is_editable() and not el.input_value():
                el.fill(value)
                return True
        except Exception:
            continue
    return False


def autofill(page, packet: dict, cv_path: Path) -> list[str]:
    ats, answers = packet["target"]["ats"], packet["answers"]
    filled = []
    if ats == "lever":
        for key, name in LEVER.items():
            if fill(page, f'[name="{name}"]', answers.get(key, "")):
                filled.append(key)
    if ats == "ashby":
        for key, name in ASHBY.items():
            if fill(page, f'[name="{name}"]', answers.get(key, "")):
                filled.append(key)
    if ats == "greenhouse":
        for key, name in GREENHOUSE.items():
            if fill(page, f'#{name}, [name="{name}"]', answers.get(key, "")):
                filled.append(key)
        for f in packet.get("fields", []):  # the form's own questions, answered from the CV
            for name in f.get("names") or []:
                if name and f.get("value") and f["value"] != "(attach CV)" and fill(page, f'[name="{name}"], #{name}', f["value"]):
                    filled.append(f["label"][:40])
    for key, pattern in LABELS.items():  # Ashby and anything the named selectors missed
        if key not in filled and fill_by_label(page, pattern, answers.get(key, "")):
            filled.append(key)
    # Ashby's first file input is "autofill from resume", which would overwrite the fields above.
    uploads = page.locator('#_systemfield_resume, #resume, [name="resume"]')
    if not uploads.count():
        uploads = page.locator('input[type="file"]')
    if uploads.count():
        uploads.first.set_input_files(str(cv_path))
        filled.append("CV attached")
    if ats != "lever" and fill_by_label(page, r"cover letter", packet.get("cover_letter", "")):
        filled.append("cover letter")
    return filled


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://127.0.0.1:8270")
    ap.add_argument("--limit", type=int, default=35)
    args = ap.parse_args()
    token = os.environ.get("GRADIENT_ADMIN_TOKEN")
    if not token:
        sys.exit("Set GRADIENT_ADMIN_TOKEN (the owner password) first.")
    items = api(args.api, token, "/batch?status=approved")["items"][: args.limit]
    if not items:
        sys.exit("No approved applications. Prepare a batch and approve it on the /apply page first.")

    from playwright.sync_api import sync_playwright

    tmp = Path(tempfile.mkdtemp(prefix="gradient-cv-"))
    profile = Path.home() / ".gradient-apply-browser"  # your own logins persist here between runs
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(str(profile), headless=False, viewport=None)
        for n, a in enumerate(items, 1):
            job, packet = a["job"], a["packet"] or {}
            print(f"\n[{n}/{len(items)}] {job['title']} at {job['company']}  ({a['score']}% match)")
            cv_path = tmp / f"cv_{a['id']}.pdf"
            cv_path.write_bytes(api(args.api, token, f"/applications/{a['id']}/cv.pdf?which={packet.get('cv', 'master')}"))
            page = ctx.new_page()
            page.goto(packet.get("target", {}).get("form_url") or job["url"], wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            filled = autofill(page, packet, cv_path) if packet.get("target", {}).get("autofill") else []
            print("  filled:", ", ".join(filled) or "nothing (fill it by hand; the answers are on the /apply page)")
            if packet.get("needs_you"):
                print("  needs you:", "; ".join(packet["needs_you"]))
            choice = input("  Review the form, click Submit yourself, then press Enter (s = skip, q = quit): ").strip().lower()
            if choice == "q":
                break
            if choice != "s":
                api(args.api, token, f"/applications/{a['id']}", "PATCH", {"status": "applied"})
                print("  marked applied")
            page.close()
        ctx.close()


if __name__ == "__main__":
    main()
