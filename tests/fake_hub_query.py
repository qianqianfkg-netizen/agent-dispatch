#!/usr/bin/env python3
"""Test-local Hub pool-status fixture script (never touches host plugin data)."""
import json
import os
import sys

provider = sys.argv[1] if len(sys.argv) > 1 else ""
model = sys.argv[2] if len(sys.argv) > 2 else ""
path = os.environ.get("FAKE_HUB_FIXTURE")
data = {}
if path and os.path.isfile(path):
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
entry = (data.get("providers") or {}).get(provider) if isinstance(data, dict) else None
if not isinstance(entry, dict):
    entry = {"status": "unknown", "tryableAccounts": 0, "totalAccounts": 0, "reasons": []}
report = {
    "provider": provider,
    "model": model,
    "status": entry.get("status", "unknown"),
    "tryableAccounts": entry.get("tryableAccounts", 0),
    "totalAccounts": entry.get("totalAccounts", 0),
    "reasons": entry.get("reasons", []),
}
for key in ("earliestRetryAtMs", "updatedAtMs"):
    if entry.get(key) is not None:
        report[key] = entry[key]
sys.stdout.write(json.dumps(report, ensure_ascii=False) + "\n")
