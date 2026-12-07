"""Post WMS receipt events (including the planted duplicates) to the API's signed webhook."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os

import httpx

ap = argparse.ArgumentParser()
ap.add_argument("--api", default=os.getenv("API_BASE_URL", "http://localhost:8000"))
ap.add_argument("--file", default=os.path.join(os.getenv("DATA_DIR", "data"), "wms_events.jsonl"))
ap.add_argument("--limit", type=int, default=200)
ap.add_argument("--prefix", default="", help="eval-run case prefix, e.g. 'run7__'")
a = ap.parse_args()
secret = os.getenv("WMS_WEBHOOK_SECRET", "dev-webhook-secret").encode()

dupes = sent = 0
with httpx.Client(base_url=a.api, timeout=10) as http, open(a.file, encoding="utf-8") as f:
    for i, line in enumerate(f):
        if i >= a.limit:
            break
        ev = json.loads(line)
        ev["case_id"] = a.prefix + ev["case_id"]
        ev["event_id"] = a.prefix + ev["event_id"]
        body = json.dumps(ev).encode()
        sig = hmac.new(secret, body, hashlib.sha256).hexdigest()
        r = http.post("/webhooks/wms", content=body, headers={"X-Signature": sig, "Content-Type": "application/json"})
        sent += 1
        dupes += int(r.json().get("duplicate", False))
print(f"sent {sent} events, {dupes} recognised as duplicates")
