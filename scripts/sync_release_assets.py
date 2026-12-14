#!/usr/bin/env python3
"""Incrementally sync overflow large PDFs to a GitHub Release on Notes-site."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def run_gh(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["gh", *args],
        text=True,
        capture_output=True,
        check=check,
    )


def ensure_release(repo: str, tag: str, target_branch: str) -> dict[str, int]:
    """Return mapping of existing asset name -> size_bytes, creating release if absent."""
    res = run_gh(["release", "view", tag, "-R", repo, "--json", "assets"], check=False)
    if res.returncode != 0:
        print(f"Creating release '{tag}' on {repo} (target: {target_branch})...")
        create = run_gh(
            [
                "release",
                "create",
                tag,
                "-R",
                repo,
                "--target",
                target_branch,
                "--title",
                "Large PDF Assets",
                "--notes",
                "Automated overflow storage for PDFs exceeding GitHub Pages' 1 GB site limit.",
            ],
            check=False,
        )
        if create.returncode != 0:
            raise RuntimeError(f"Failed to create release {tag}: {create.stderr.strip()}")
        return {}

    payload = json.loads(res.stdout or "{}")
    return {a["name"]: int(a["size"]) for a in payload.get("assets", [])}


def upload_with_retries(repo: str, tag: str, staged_file: Path, attempts: int = 3) -> None:
    for attempt in range(1, attempts + 1):
        res = run_gh(
            ["release", "upload", tag, str(staged_file), "-R", repo, "--clobber"],
            check=False,
        )
        if res.returncode == 0:
            return
        msg = (res.stderr or res.stdout).strip()
        if attempt == attempts:
            raise RuntimeError(f"Upload failed for {staged_file.name}: {msg}")
        wait_s = attempt * 5
        print(f"Retry {attempt}/{attempts - 1} for {staged_file.name} in {wait_s}s ({msg})")
        time.sleep(wait_s)


def sync_assets(plan_path: Path, repo: str, tag: str, target_branch: str, prune: bool) -> None:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if not plan:
        print("No overflow release assets to sync.")
        return

    existing = ensure_release(repo, tag, target_branch)
    desired = {item["asset_name"]: item for item in plan}

    to_upload = [
        item
        for item in plan
        if existing.get(item["asset_name"]) != int(item["size_bytes"])
    ]
    print(
        f"Release sync '{tag}': {len(plan)} desired assets, "
        f"{len(plan) - len(to_upload)} already up to date, {len(to_upload)} to upload."
    )

    if to_upload:
        with tempfile.TemporaryDirectory(prefix="release-stage-") as tmp_dir:
            tmp = Path(tmp_dir)
            for idx, item in enumerate(to_upload, 1):
                src = Path(item["source_path"])
                staged = tmp / item["asset_name"]
                try:
                    os.link(src, staged)
                except OSError:
                    shutil.copy2(src, staged)
                mb = int(item["size_bytes"]) / (1024 * 1024)
                print(f"[{idx}/{len(to_upload)}] Uploading {item['asset_name']} ({mb:.2f} MiB)...")
                upload_with_retries(repo, tag, staged)
                staged.unlink(missing_ok=True)

    if prune:
        orphans = sorted(set(existing.keys()) - set(desired.keys()))
        for orphan in orphans:
            print(f"Pruning stale release asset: {orphan}")
            res = run_gh(["release", "delete-asset", tag, orphan, "-y", "-R", repo], check=False)
            if res.returncode != 0:
                print(f"::warning::Failed to delete stale asset {orphan}: {res.stderr.strip()}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync overflow PDFs to GitHub Releases.")
    parser.add_argument("--plan", type=Path, required=True, help="Path to .release-plan.json")
    parser.add_argument("--repo", required=True, help="GitHub owner/repo")
    parser.add_argument("--tag", default="notes-assets", help="Release tag name")
    parser.add_argument("--target", default="main", help="Target branch when creating release")
    parser.add_argument("--prune", action="store_true", help="Delete assets no longer in plan")
    args = parser.parse_args()

    try:
        sync_assets(args.plan.resolve(), args.repo, args.tag, args.target, args.prune)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
