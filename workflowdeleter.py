"""
Deletes GitHub Actions workflow run history in dokkarrr/adultinfo.
Never touches or deletes any repository files (.yml, .json, .py, .txt, .js, etc.).
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

API = "https://api.github.com"


def gh_request(method: str, path: str, token: str):
    req = urllib.request.Request(
        f"{API}{path}",
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "workflowdeleter",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read().decode("utf-8", "ignore")
        return resp.status, (json.loads(body) if body else {})


def delete_all_runs(repo: str, token: str, current_run_id: str) -> int:
    deleted = 0
    failed = 0
    page = 1
    while True:
        _, data = gh_request("GET", f"/repos/{repo}/actions/runs?per_page=100&page={page}", token)
        runs = data.get("workflow_runs") or []
        if not runs:
            break
        batch_deleted = 0
        for run in runs:
            rid = str(run.get("id", ""))
            if not rid or rid == current_run_id:
                continue
            status = run.get("status", "")
            if status in ("queued", "in_progress"):
                try:
                    gh_request("POST", f"/repos/{repo}/actions/runs/{rid}/cancel", token)
                except Exception:
                    pass
            try:
                gh_request("DELETE", f"/repos/{repo}/actions/runs/{rid}", token)
                deleted += 1
                batch_deleted += 1
                print(f"Deleted run {rid} ({run.get('name', '')})", flush=True)
            except urllib.error.HTTPError as exc:
                failed += 1
                print(f"WARN: could not delete run {rid}: HTTP {exc.code}", flush=True)
        if batch_deleted == 0:
            page += 1
            if page > 20:
                break
    print(f"Done: deleted {deleted} workflow run(s), {failed} failed.", flush=True)
    return 0


def main() -> int:
    repo = os.environ.get("GITHUB_REPOSITORY", "dokkarrr/adultinfo")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    current_run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not token:
        print("ERROR: Missing GITHUB_TOKEN / GH_TOKEN.", file=sys.stderr)
        return 1
    return delete_all_runs(repo, token, current_run_id)


if __name__ == "__main__":
    raise SystemExit(main())
