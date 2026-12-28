#!/usr/bin/env python3
"""Download source PDFs referenced by .release-manifests/*.json into Mait-notes working tree."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


class _StripAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Ensure Authorization headers are not forwarded to cross-origin Release storage URLs."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and redirected.host != req.host:
            redirected.remove_header("Authorization")
            redirected.headers.pop("Authorization", None)
            redirected.unredirected_hdrs.pop("Authorization", None)
        return redirected


_OPENER = urllib.request.build_opener(_StripAuthRedirectHandler())


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def fetch_release_assets_index(repo: str, tag: str, token: str) -> dict[str, dict]:
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/releases/tags/{tag}",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "Notes-site-builder",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"GitHub API error {exc.code} fetching release '{tag}' from {repo}: {body[:300]}"
        ) from exc

    return {
        a["name"]: {
            "id": a["id"],
            "url": a["url"],
            "size": int(a["size"]),
        }
        for a in data.get("assets", [])
    }


def download_asset(asset_url: str, token: str, dest: Path, expected_sha: str, expected_size: int) -> None:
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(
                asset_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/octet-stream",
                    "User-Agent": "Notes-site-builder",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
            with _OPENER.open(req, timeout=300) as resp, tmp.open("wb") as out:
                shutil.copyfileobj(resp, out, length=1024 * 1024)

            actual_size = tmp.stat().st_size
            actual_sha = sha256_file(tmp)
            if actual_size != expected_size or actual_sha != expected_sha:
                raise RuntimeError(
                    f"Integrity mismatch for {dest.name}: "
                    f"size {actual_size}/{expected_size}, sha {actual_sha[:12]}/{expected_sha[:12]}"
                )
            tmp.replace(dest)
            return
        except Exception as exc:
            tmp.unlink(missing_ok=True)
            if attempt == 3:
                raise RuntimeError(f"Failed downloading {dest.name}: {exc}") from exc
            time.sleep(attempt * 4)


def link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def process_manifest(manifest_path: Path, source_root: Path, cache_root: Path, token: str, workers: int) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    repo = manifest["release_repo"]
    tag = manifest["release_tag"]
    entries = manifest.get("entries", [])
    if not entries:
        print(f"No entries in {manifest_path.name}; skipping.")
        return

    cache_dir = cache_root / tag
    cache_dir.mkdir(parents=True, exist_ok=True)

    unique_needed: dict[str, dict] = {}
    for entry in entries:
        name = entry["asset_name"]
        if name not in unique_needed:
            unique_needed[name] = {
                "asset_name": name,
                "sha256": entry["sha256"],
                "size_bytes": int(entry["size_bytes"]),
            }

    to_download: list[dict] = []
    for name, info in sorted(unique_needed.items()):
        cached = cache_dir / name
        if cached.is_file() and cached.stat().st_size == info["size_bytes"]:
            if sha256_file(cached) == info["sha256"]:
                continue
        to_download.append(info)

    print(
        f"Manifest '{manifest_path.name}' ({repo}@{tag}): "
        f"{len(entries)} entries, {len(unique_needed)} unique, "
        f"{len(unique_needed) - len(to_download)} cached, {len(to_download)} to download."
    )

    if to_download:
        assets_idx = fetch_release_assets_index(repo, tag, token)
        missing = [info["asset_name"] for info in to_download if info["asset_name"] not in assets_idx]
        if missing:
            raise RuntimeError(f"Release '{tag}' on {repo} is missing assets: {missing[:10]}")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {}
            for info in to_download:
                meta = assets_idx[info["asset_name"]]
                if meta["size"] != info["size_bytes"]:
                    raise RuntimeError(
                        f"Asset size mismatch on release '{tag}' for {info['asset_name']}: "
                        f"{meta['size']} != {info['size_bytes']}"
                    )
                dest = cache_dir / info["asset_name"]
                futs[
                    pool.submit(
                        download_asset,
                        meta["url"],
                        token,
                        dest,
                        info["sha256"],
                        info["size_bytes"],
                    )
                ] = info["asset_name"]

            done = 0
            for fut in as_completed(futs):
                name = futs[fut]
                fut.result()
                done += 1
                print(f"  [{done}/{len(to_download)}] Downloaded & verified {name}")

    for entry in entries:
        src = cache_dir / entry["asset_name"]
        rel_parts = entry["rel_path"].split("/")
        if any(p in {"", ".", ".."} for p in rel_parts):
            raise RuntimeError(f"Unsafe rel_path in manifest: {entry['rel_path']}")
        dst = source_root.joinpath(*rel_parts)
        link_or_copy(src, dst)

    print(f"Materialized {len(entries)} files from '{tag}' into {source_root}.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch external GitHub Release PDFs into source tree.")
    parser.add_argument("--source", type=Path, required=True, help="Path to checked-out Mait-notes repo.")
    parser.add_argument("--manifests-dir", type=Path, default=None, help="Directory containing *.json manifests.")
    parser.add_argument("--cache-dir", type=Path, required=True, help="Cache dir for downloaded release assets.")
    parser.add_argument("--token-env", default="MAIT_NOTES_READ_TOKEN", help="Env var holding read-only PAT.")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    source_root = args.source.resolve()
    manifests_dir = (args.manifests_dir or (source_root / ".release-manifests")).resolve()
    if not manifests_dir.is_dir():
        print("No .release-manifests directory found; nothing external to fetch.")
        return 0

    manifests = sorted(manifests_dir.glob("*.json"))
    if not manifests:
        print("No release manifests found; nothing external to fetch.")
        return 0

    token = os.environ.get(args.token_env, "").strip()
    if not token:
        print(
            f"ERROR: Secret/env '{args.token_env}' is empty or unset.\n"
            "Create a fine-grained Personal Access Token with 'Contents: Read-only' "
            "scoped to raajmalhotra143/Mait-notes and add it as repository secret "
            f"'{args.token_env}' in Notes-site.",
            file=sys.stderr,
        )
        return 1

    try:
        for mf in manifests:
            process_manifest(mf, source_root, args.cache_dir.resolve(), token, args.workers)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
