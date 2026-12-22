"""
Deletes GitHub Actions workflow runs (default) or workflow YAML files
in dokkarrr/adultinfo when triggered manually via workflowdeleter.yml.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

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


def delete_workflow_files(keep_self: bool = True) -> int:
    wf_dir = Path(".github/workflows")
    if not wf_dir.exists():
        print("No .github/workflows directory found.", flush=True)
        return 0
    removed = []
    for f in sorted(wf_dir.glob("*.y*ml")):
        if keep_self and f.name == "workflowdeleter.yml":
            continue
        f.unlink()
        removed.append(f.name)
        print(f"Deleted workflow file: {f}", flush=True)
    if not removed:
        print("No workflow files to delete.", flush=True)
        return 0
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"], check=True)
    subprocess.run(["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"], check=True)
    subprocess.run(["git", "add", "-A", ".github/workflows"], check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if diff.returncode != 0:
        subprocess.run(["git", "commit", "-m", f"Delete workflow files ({', '.join(removed)})"], check=True)
        subprocess.run(["git", "push"], check=True)
    print(f"Done: removed {len(removed)} workflow file(s).", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["runs", "files", "both"], default="runs")
    ap.add_argument("--keep-self", action="store_true", help="Keep workflowdeleter.yml when deleting files")
    args = ap.parse_args()

    repo = os.environ.get("GITHUB_REPOSITORY", "dokkarrr/adultinfo")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    current_run_id = os.environ.get("GITHUB_RUN_ID", "")

    if args.mode in ("runs", "both"):
        if not token:
            print("ERROR: Missing GITHUB_TOKEN / GH_TOKEN.", file=sys.stderr)
            return 1
        delete_all_runs(repo, token, current_run_id)

    if args.mode in ("files", "both"):
        delete_workflow_files(keep_self=args.keep_self)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
