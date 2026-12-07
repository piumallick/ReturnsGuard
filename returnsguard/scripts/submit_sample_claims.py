"""Submit N claims from the dataset to the running API (demo)."""

from __future__ import annotations

import argparse
import os
import random
import sys

import httpx

sys.path.insert(0, os.path.dirname(__file__))
from claims_from_dataset import load_claims  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--n", type=int, default=25)
ap.add_argument("--api", default=os.getenv("API_BASE_URL", "http://localhost:8000"))
ap.add_argument("--key", default=os.getenv("INTAKE_API_KEY", "dev-intake-key"))
ap.add_argument("--seed", type=int, default=1)
a = ap.parse_args()

claims = load_claims(os.getenv("DATA_DIR", "data"))
picked = random.Random(a.seed).sample(sorted(claims), a.n)
with httpx.Client(base_url=a.api, headers={"X-API-Key": a.key}, timeout=10) as http:
    for cid in picked:
        r = http.post("/claims", json=claims[cid])
        print(cid, r.status_code, r.json().get("status"))
