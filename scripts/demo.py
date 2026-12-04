"""End to end demo against a running stack (docker compose up).

  1. sends a CrashLoopBackOff alert the way Alertmanager would
  2. waits for the agents to analyse it
  3. prints what each agent found and the proposed fix
  4. approves it and waits for the Celery remediation task to finish

Usage: python scripts/demo.py [--base-url http://localhost:8000] [--api-key change-me]
"""

import argparse
import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def wait_for(client: httpx.Client, inc_id: str, statuses: set[str], timeout: float = 90) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        inc = client.get(f"/v1/incidents/{inc_id}").json()
        if inc["status"] in statuses:
            return inc
        time.sleep(1)
    sys.exit(f"timed out waiting for {statuses}, last status {inc['status']}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--api-key", default="change-me")
    ap.add_argument("--alert", default=str(ROOT / "fixtures/alerts/crashloop_payments.json"))
    args = ap.parse_args()

    payload = json.loads(Path(args.alert).read_text())
    # fresh start time so each demo run is a new incident instead of a duplicate
    payload["alerts"][0]["startsAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    with httpx.Client(base_url=args.base_url, timeout=10) as c:
        t0 = time.time()
        r = c.post("/v1/alerts/alertmanager", json=payload)
        r.raise_for_status()
        inc_id = r.json()["incidents"][0]["incident_id"]
        print(f"alert accepted -> {inc_id}")

        inc = wait_for(c, inc_id, {"awaiting_approval", "failed"})
        print(f"\nanalysed in {time.time() - t0:.1f}s, category={inc['category']}")
        for f in inc["findings"]:
            print(f"  [{f['agent']}] {f['summary']}")
        p = inc["proposal"]
        print(f"\nproposal: {p['action']} on {p['target']} {p['params']} (risk {p['risk']})")
        print(f"  why: {p['rationale']}")
        print(f"  tokens: {inc['llm_usage'] or 'none (rules fallback)'}")

        r = c.post(f"/v1/incidents/{inc_id}/approve", json={"approver": "demo", "comment": "looks right"},
                   headers={"X-API-Key": args.api_key})
        r.raise_for_status()
        print(f"\napproved, celery task {r.json()['task_id']}")
        inc = wait_for(c, inc_id, {"resolved", "failed"})
        print(f"final status: {inc['status']}  (dry_run={(inc.get('remediation_result') or {}).get('dry_run')})")
        print("\nhistory:")
        for h in inc["history"]:
            print(f"  {h['at'][:19]}  {h['from']:>18} -> {h['to']:<18} {h['note']}")


if __name__ == "__main__":
    main()
