#!/usr/bin/env python3
"""Bundle PDFs from Mait-notes and generate manifest.json for Notes-site."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

MIB = 1024 * 1024
HEAVY_PDF_BYTES = 70 * MIB
DEFAULT_PAGES_CAP_MB = 920
DEFAULT_RELEASE_REPO = "raajmalhotra143/Notes-site"
DEFAULT_RELEASE_TAG = "notes-assets"
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_lfs_pointer(path: Path) -> bool:
    with path.open("rb") as f:
        head = f.read(len(LFS_POINTER_PREFIX) + 4)
    return head.startswith(LFS_POINTER_PREFIX)


def clean_title(filename: str) -> str:
    stem = Path(filename).stem
    text = re.sub(r"[_\-]+", " ", stem)
    text = re.sub(r"\s+", " ", text).strip()
    return text or filename


def safe_asset_name(sha256_hex: str, filename: str) -> str:
    stem = Path(filename).stem
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    if not slug:
        slug = "document"
    slug = slug[:90]
    return f"{sha256_hex[:12]}-{slug}.pdf"


def parse_hierarchy(rel_posix: str) -> tuple[list[str], str, str, str]:
    """Return (folder_parts, folder_label, semester_label, subject_label) from a relative POSIX path."""
    parts = rel_posix.split("/")[:-1]
    if parts and parts[0].lower() in {"mait_notes", "mait-notes"}:
        parts = parts[1:]

    if not parts:
        return (["General"], "General", "General", "General")

    folder_label = " / ".join(parts)
    semester_label = parts[0]
    subject_label = parts[1] if len(parts) > 1 else parts[0]
    return (parts, folder_label, semester_label, subject_label)


def build_folder_tree(notes_entries: list[dict]) -> dict:
    """Build a recursive folder tree mirroring the Mait-notes directory hierarchy."""
    root: dict = {
        "name": "Mait_notes",
        "path": "",
        "children_map": {},
        "note_ids": [],
        "direct_bytes": 0,
        "direct_heavy": 0,
    }

    for entry in notes_entries:
        node = root
        parts = entry["folder_parts"]
        if parts == ["General"] and "/" not in entry["rel_path"]:
            parts = []
        prefix: list[str] = []
        for part in parts:
            prefix.append(part)
            children_map = node["children_map"]
            if part not in children_map:
                children_map[part] = {
                    "name": part,
                    "path": "/".join(prefix),
                    "children_map": {},
                    "note_ids": [],
                    "direct_bytes": 0,
                    "direct_heavy": 0,
                }
            node = children_map[part]
        node["note_ids"].append(entry["id"])
        node["direct_bytes"] += entry["size_bytes"]
        if entry["is_heavy"]:
            node["direct_heavy"] += 1

    def finalize(node: dict) -> dict:
        children = [
            finalize(child)
            for child in sorted(node["children_map"].values(), key=lambda c: c["name"].lower())
        ]
        direct_count = len(node["note_ids"])
        total_count = direct_count + sum(c["total_pdf_count"] for c in children)
        total_bytes = node["direct_bytes"] + sum(c["total_bytes"] for c in children)
        heavy_count = node["direct_heavy"] + sum(c["heavy_count"] for c in children)
        return {
            "name": node["name"],
            "path": node["path"],
            "direct_pdf_count": direct_count,
            "total_pdf_count": total_count,
            "total_bytes": total_bytes,
            "total_size_mb": round(total_bytes / MIB, 2),
            "heavy_count": heavy_count,
            "note_ids": node["note_ids"],
            "children": children,
        }

    return finalize(root)


def scan_pdfs(source_dir: Path) -> list[dict]:
    records: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(source_dir):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in sorted(filenames):
            if not fname.lower().endswith(".pdf"):
                continue
            full_path = Path(dirpath) / fname
            if is_lfs_pointer(full_path):
                raise RuntimeError(
                    f"Unresolved Git LFS pointer detected: {full_path}. "
                    "Run 'git lfs pull' before building the manifest."
                )
            rel_posix = full_path.relative_to(source_dir).as_posix()
            size_bytes = full_path.stat().st_size
            file_hash = sha256_file(full_path)
            records.append(
                {
                    "full_path": full_path,
                    "rel_posix": rel_posix,
                    "filename": fname,
                    "size_bytes": size_bytes,
                    "sha256": file_hash,
                }
            )
    records.sort(key=lambda r: r["rel_posix"].lower())
    return records


def build_site(
    source_dir: Path,
    output_dir: Path,
    static_src: Path,
    pages_cap_mb: int,
    release_repo: str,
    release_tag: str,
    release_plan_path: Path | None,
    pages_only: bool,
) -> dict:
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {source_dir}")

    records = scan_pdfs(source_dir)
    if not records:
        raise RuntimeError(f"No PDF files found under {source_dir}")

    # Group by SHA-256 to deduplicate identical PDFs while keeping all folder entries
    by_hash: dict[str, list[dict]] = {}
    for rec in records:
        by_hash.setdefault(rec["sha256"], []).append(rec)

    unique_blobs: list[dict] = []
    for file_hash, group in by_hash.items():
        # Pick shortest/earliest canonical path for deterministic output
        canonical = min(group, key=lambda r: (len(r["rel_posix"]), r["rel_posix"].lower()))
        unique_blobs.append(
            {
                "sha256": file_hash,
                "size_bytes": canonical["size_bytes"],
                "canonical": canonical,
                "count": len(group),
            }
        )

    # Pack smallest unique blobs first into GitHub Pages up to pages_cap_mb
    pages_cap_bytes = pages_cap_mb * MIB
    unique_blobs.sort(key=lambda b: (b["size_bytes"], b["canonical"]["rel_posix"].lower()))

    blob_assignment: dict[str, dict] = {}
    pages_bytes = 0
    release_bytes = 0
    release_plan: list[dict] = []

    for blob in unique_blobs:
        h = blob["sha256"]
        sz = blob["size_bytes"]
        canonical = blob["canonical"]
        if pages_bytes + sz <= pages_cap_bytes:
            pages_bytes += sz
            blob_assignment[h] = {
                "storage": "pages",
                "rel_url": f"notes/{canonical['rel_posix']}",
                "copy_src": canonical["full_path"],
                "copy_dest_rel": Path("notes") / Path(*canonical["rel_posix"].split("/")),
            }
        else:
            if pages_only:
                blob_assignment[h] = {
                    "storage": "skipped",
                    "rel_url": "",
                }
            else:
                release_bytes += sz
                asset = safe_asset_name(h, canonical["filename"])
                url = f"https://github.com/{release_repo}/releases/download/{release_tag}/{asset}"
                blob_assignment[h] = {
                    "storage": "release",
                    "rel_url": url,
                    "asset_name": asset,
                }
                release_plan.append(
                    {
                        "asset_name": asset,
                        "source_path": str(canonical["full_path"]),
                        "rel_posix": canonical["rel_posix"],
                        "size_bytes": sz,
                        "sha256": h,
                    }
                )

    # Prepare clean output directory
    notes_dir = output_dir / "notes"
    if notes_dir.exists():
        shutil.rmtree(notes_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    notes_dir.mkdir(parents=True, exist_ok=True)

    # Copy index.html if building into a separate output directory
    index_src = static_src / "index.html"
    index_dst = output_dir / "index.html"
    if index_src.is_file() and index_src.resolve() != index_dst.resolve():
        shutil.copy2(index_src, index_dst)
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")

    # Copy each unique Pages-assigned PDF once
    copied_hashes: set[str] = set()
    for h, assign in blob_assignment.items():
        if assign["storage"] != "pages" or h in copied_hashes:
            continue
        dest = output_dir / assign["copy_dest_rel"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(assign["copy_src"], dest)
        copied_hashes.add(h)

    notes_entries: list[dict] = []
    skipped_entries: list[dict] = []
    folder_counts: dict[str, int] = {}

    for idx, rec in enumerate(records):
        assign = blob_assignment[rec["sha256"]]
        folder_parts, folder_label, semester_label, subject_label = parse_hierarchy(rec["rel_posix"])
        size_bytes = rec["size_bytes"]
        size_mb = round(size_bytes / MIB, 2)
        entry = {
            "id": f"{rec['sha256'][:10]}-{idx}",
            "title": clean_title(rec["filename"]),
            "filename": rec["filename"],
            "rel_path": rec["rel_posix"],
            "folder_parts": folder_parts,
            "folder": folder_label,
            "semester": semester_label,
            "subject": subject_label,
            "size_bytes": size_bytes,
            "size_mb": size_mb,
            "is_heavy": size_bytes > HEAVY_PDF_BYTES,
            "storage": assign["storage"],
            "url": assign["rel_url"],
            "sha256": rec["sha256"][:16],
        }
        if assign["storage"] == "skipped":
            skipped_entries.append(entry)
            continue
        notes_entries.append(entry)
        folder_counts[folder_label] = folder_counts.get(folder_label, 0) + 1

    total_bytes = sum(r["size_bytes"] for r in records)
    unique_bytes = sum(b["size_bytes"] for b in unique_blobs)
    pages_entries = [n for n in notes_entries if n["storage"] == "pages"]
    release_entries = [n for n in notes_entries if n["storage"] == "release"]

    manifest = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_count": len(notes_entries),
        "unique_count": len(unique_blobs) if not pages_only else len(copied_hashes),
        "raw_total_count": len(records),
        "total_size_mb": round(total_bytes / MIB, 2),
        "unique_size_mb": round(unique_bytes / MIB, 2),
        "pages_count": len(pages_entries),
        "pages_unique_count": len(copied_hashes),
        "pages_size_mb": round(pages_bytes / MIB, 2),
        "pages_cap_mb": pages_cap_mb,
        "release_count": len(release_entries),
        "release_unique_count": len(release_plan),
        "release_size_mb": round(release_bytes / MIB, 2),
        "release_repo": release_repo,
        "release_tag": release_tag,
        "skipped_count": len(skipped_entries),
        "folders": [
            {"name": name, "count": count}
            for name, count in sorted(folder_counts.items(), key=lambda x: x[0].lower())
        ],
        "tree": build_folder_tree(notes_entries),
        "notes": notes_entries,
    }

    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    if release_plan_path is not None:
        release_plan_path.parent.mkdir(parents=True, exist_ok=True)
        release_plan_path.write_text(
            json.dumps(release_plan, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    print(
        f"Manifest built: {len(records)} PDFs ({len(unique_blobs)} unique, "
        f"{manifest['unique_size_mb']:.2f} MiB unique / {manifest['total_size_mb']:.2f} MiB total)"
    )
    print(
        f"  GitHub Pages bundle: {len(copied_hashes)} unique files "
        f"({len(pages_entries)} folder entries), {manifest['pages_size_mb']:.2f} MiB "
        f"(cap {pages_cap_mb} MiB)"
    )
    if release_plan:
        print(
            f"  ::warning::Library exceeds {pages_cap_mb} MiB Pages cap; "
            f"{len(release_plan)} unique large PDFs ({len(release_entries)} entries, "
            f"{manifest['release_size_mb']:.2f} MiB) routed to GitHub Release '{release_tag}'."
        )
    if skipped_entries:
        print(
            f"  ::warning::Skipped {len(skipped_entries)} entries exceeding {pages_cap_mb} MiB cap."
        )

    return manifest


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Build MAIT Notes static site bundle and manifest.")
    parser.add_argument(
        "--source",
        type=Path,
        default=repo_root.parent / "Mait-notes",
        help="Path to checked-out Mait-notes repository.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=repo_root / "site",
        help="Path to output static site directory.",
    )
    parser.add_argument(
        "--static-src",
        type=Path,
        default=repo_root,
        help="Path containing index.html.",
    )
    parser.add_argument(
        "--pages-cap-mb",
        type=int,
        default=DEFAULT_PAGES_CAP_MB,
        help="Maximum MiB budget for GitHub Pages static bundle.",
    )
    parser.add_argument(
        "--release-repo",
        default=DEFAULT_RELEASE_REPO,
        help="GitHub owner/repo hosting overflow Release assets.",
    )
    parser.add_argument(
        "--release-tag",
        default=DEFAULT_RELEASE_TAG,
        help="Release tag for overflow large PDFs.",
    )
    parser.add_argument(
        "--release-plan",
        type=Path,
        default=None,
        help="Optional JSON file path describing release assets to sync.",
    )
    parser.add_argument(
        "--pages-only",
        action="store_true",
        help="Skip overflow files instead of routing them to GitHub Releases.",
    )
    args = parser.parse_args()

    try:
        build_site(
            source_dir=args.source.resolve(),
            output_dir=args.output.resolve(),
            static_src=args.static_src.resolve(),
            pages_cap_mb=args.pages_cap_mb,
            release_repo=args.release_repo,
            release_tag=args.release_tag,
            release_plan_path=args.release_plan.resolve() if args.release_plan else None,
            pages_only=args.pages_only,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
