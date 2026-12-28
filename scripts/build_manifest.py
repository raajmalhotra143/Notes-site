#!/usr/bin/env python3
"""Bundle documents from Mait-notes, optionally optimize large PDFs, and build manifest.json."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

MIB = 1024 * 1024
HEAVY_PDF_BYTES = 70 * MIB
DEFAULT_PAGES_CAP_MB = 920
DEFAULT_RELEASE_REPO = "raajmalhotra143/Notes-site"
DEFAULT_RELEASE_TAG = "notes-assets"
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"
SUPPORTED_EXTS = {".pdf", ".docx", ".xlsx"}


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
    ext = Path(filename).suffix.lower() or ".pdf"
    stem = Path(filename).stem
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")
    if not slug:
        slug = "document"
    slug = slug[:90]
    return f"{sha256_hex[:12]}-{slug}{ext}"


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


def scan_documents(source_dir: Path) -> list[dict]:
    records: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(source_dir):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in sorted(filenames):
            ext = Path(fname).suffix.lower()
            if ext not in SUPPORTED_EXTS:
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
                    "file_type": ext.lstrip("."),
                    "size_bytes": size_bytes,
                    "sha256": file_hash,
                }
            )
    records.sort(key=lambda r: r["rel_posix"].lower())
    return records


def optimize_single_pdf(
    gs_bin: str,
    file_hash: str,
    src_path: Path,
    orig_size: int,
    opt_cache_dir: Path,
) -> tuple[str, Path, int, bool]:
    """Compress an oversized PDF using Ghostscript if beneficial."""
    cached_pdf = opt_cache_dir / f"{file_hash}.pdf"
    skip_marker = opt_cache_dir / f"{file_hash}.skip"

    if cached_pdf.is_file() and cached_pdf.stat().st_size < orig_size:
        return (file_hash, cached_pdf, cached_pdf.stat().st_size, True)
    if skip_marker.is_file():
        return (file_hash, src_path, orig_size, False)

    # Use tighter 115 DPI for very large (>20 MiB) scanned PDFs so more fit on Pages
    dpi = 115 if orig_size > 20 * MIB else 150
    mono_dpi = 250 if orig_size > 20 * MIB else 300
    tmp_out = opt_cache_dir / f"{file_hash}.tmp.pdf"
    cmd = [
        gs_bin,
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.4",
        "-dPDFSETTINGS=/ebook",
        "-dDownsampleColorImages=true",
        f"-dColorImageResolution={dpi}",
        "-dDownsampleGrayImages=true",
        f"-dGrayImageResolution={dpi}",
        "-dDownsampleMonoImages=true",
        f"-dMonoImageResolution={mono_dpi}",
        "-dDetectDuplicateImages=true",
        "-dCompressFonts=true",
        "-dSubsetFonts=true",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        f"-sOutputFile={tmp_out}",
        str(src_path),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=180, check=False)
        if res.returncode == 0 and tmp_out.is_file():
            new_size = tmp_out.stat().st_size
            with tmp_out.open("rb") as f:
                valid_pdf = f.read(5) == b"%PDF-"
            if valid_pdf and 1024 < new_size < orig_size:
                tmp_out.replace(cached_pdf)
                print(
                    f"  Optimized {src_path.name}: "
                    f"{orig_size / MIB:.2f} -> {new_size / MIB:.2f} MiB ({dpi} DPI)"
                )
                return (file_hash, cached_pdf, new_size, True)
    except Exception as exc:
        print(f"  ::warning::Optimization skipped for {src_path.name}: {exc}")

    tmp_out.unlink(missing_ok=True)
    skip_marker.write_text("skip", encoding="utf-8")
    return (file_hash, src_path, orig_size, False)


def maybe_optimize_pdfs(
    unique_blobs: list[dict],
    optimize_above_mb: int,
    opt_cache_dir: Path | None,
) -> None:
    if optimize_above_mb <= 0 or opt_cache_dir is None:
        return
    gs_bin = shutil.which("gs") or shutil.which("gswin64c")
    if not gs_bin:
        print("Ghostscript not installed; skipping PDF web optimization.")
        return

    opt_cache_dir.mkdir(parents=True, exist_ok=True)
    threshold_bytes = optimize_above_mb * MIB
    max_opt_bytes = 130 * MIB
    targets = [
        b
        for b in unique_blobs
        if b["canonical"]["file_type"] == "pdf"
        and threshold_bytes < b["orig_size_bytes"] <= max_opt_bytes
    ]
    if not targets:
        return

    print(
        f"Web-optimizing {len(targets)} unique PDFs > {optimize_above_mb} MiB "
        f"(cache: {opt_cache_dir})..."
    )
    by_hash = {b["sha256"]: b for b in targets}
    workers = min(4, os.cpu_count() or 2)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(
                optimize_single_pdf,
                gs_bin,
                b["sha256"],
                b["canonical"]["full_path"],
                b["orig_size_bytes"],
                opt_cache_dir,
            )
            for b in targets
        ]
        for fut in as_completed(futures):
            file_hash, eff_path, eff_size, did_opt = fut.result()
            blob = by_hash[file_hash]
            blob["effective_path"] = eff_path
            blob["effective_size_bytes"] = eff_size
            blob["optimized"] = did_opt


def encrypt_manifest_bytes(plaintext: bytes, passcode: str) -> dict:
    """Encrypt manifest JSON using PBKDF2-SHA256 + AES-256-GCM for Web Crypto decryption."""
    iterations = 200_000
    salt = os.urandom(16)
    iv = os.urandom(12)
    key = hashlib.pbkdf2_hmac("sha256", passcode.encode("utf-8"), salt, iterations, dklen=32)

    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        ct_and_tag = AESGCM(key).encrypt(iv, plaintext, None)
    except ImportError:
        from Cryptodome.Cipher import AES

        cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
        ct, tag = cipher.encrypt_and_digest(plaintext)
        ct_and_tag = ct + tag

    return {
        "v": 1,
        "kdf": "PBKDF2-SHA256",
        "iterations": iterations,
        "salt": base64.b64encode(salt).decode("ascii"),
        "iv": base64.b64encode(iv).decode("ascii"),
        "ct": base64.b64encode(ct_and_tag).decode("ascii"),
    }


def build_site(
    source_dir: Path,
    output_dir: Path,
    static_src: Path,
    pages_cap_mb: int,
    release_repo: str,
    release_tag: str,
    release_plan_path: Path | None,
    pages_only: bool,
    optimize_above_mb: int,
    opt_cache_dir: Path | None,
    passcode: str | None = None,
) -> dict:
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source directory does not exist: {source_dir}")

    records = scan_documents(source_dir)
    if not records:
        raise RuntimeError(f"No supported documents found under {source_dir}")

    # Group by SHA-256 to deduplicate identical files while keeping all folder entries
    by_hash: dict[str, list[dict]] = {}
    for rec in records:
        by_hash.setdefault(rec["sha256"], []).append(rec)

    unique_blobs: list[dict] = []
    for file_hash, group in by_hash.items():
        canonical = min(group, key=lambda r: (len(r["rel_posix"]), r["rel_posix"].lower()))
        unique_blobs.append(
            {
                "sha256": file_hash,
                "orig_size_bytes": canonical["size_bytes"],
                "effective_size_bytes": canonical["size_bytes"],
                "effective_path": canonical["full_path"],
                "optimized": False,
                "canonical": canonical,
                "count": len(group),
            }
        )

    maybe_optimize_pdfs(unique_blobs, optimize_above_mb, opt_cache_dir)

    # Pack <65 MiB PDFs first (so all <=65 MiB PDFs preview inline), then remaining PDFs & DOCX
    pages_cap_bytes = pages_cap_mb * MIB
    inline_priority_limit = 65 * MIB
    unique_blobs.sort(
        key=lambda b: (
            0 if (b["canonical"]["file_type"] == "pdf" and b["effective_size_bytes"] < inline_priority_limit) else 1,
            b["effective_size_bytes"],
            b["canonical"]["rel_posix"].lower(),
        )
    )

    blob_assignment: dict[str, dict] = {}
    pages_bytes = 0
    release_bytes = 0
    release_plan: list[dict] = []

    for blob in unique_blobs:
        h = blob["sha256"]
        eff_sz = blob["effective_size_bytes"]
        eff_path = blob["effective_path"]
        canonical = blob["canonical"]
        if pages_bytes + eff_sz <= pages_cap_bytes:
            pages_bytes += eff_sz
            blob_assignment[h] = {
                "storage": "pages",
                "rel_url": f"notes/{canonical['rel_posix']}",
                "copy_src": eff_path,
                "copy_dest_rel": Path("notes") / Path(*canonical["rel_posix"].split("/")),
                "served_size_bytes": eff_sz,
                "optimized": blob["optimized"],
            }
        else:
            if pages_only:
                blob_assignment[h] = {
                    "storage": "skipped",
                    "rel_url": "",
                    "served_size_bytes": eff_sz,
                    "optimized": blob["optimized"],
                }
            else:
                release_bytes += eff_sz
                asset = safe_asset_name(h, canonical["filename"])
                url = f"https://github.com/{release_repo}/releases/download/{release_tag}/{asset}"
                blob_assignment[h] = {
                    "storage": "release",
                    "rel_url": url,
                    "asset_name": asset,
                    "served_size_bytes": eff_sz,
                    "optimized": blob["optimized"],
                }
                release_plan.append(
                    {
                        "asset_name": asset,
                        "source_path": str(eff_path),
                        "rel_posix": canonical["rel_posix"],
                        "size_bytes": eff_sz,
                        "sha256": h,
                    }
                )

    notes_dir = output_dir / "notes"
    if notes_dir.exists():
        shutil.rmtree(notes_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    notes_dir.mkdir(parents=True, exist_ok=True)

    for static_name in ("index.html", "favicon.svg"):
        src_file = static_src / static_name
        dst_file = output_dir / static_name
        if src_file.is_file() and src_file.resolve() != dst_file.resolve():
            shutil.copy2(src_file, dst_file)
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")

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
        folder_parts, folder_label, semester_label, subject_label = parse_hierarchy(
            rec["rel_posix"]
        )
        served_bytes = assign["served_size_bytes"]
        orig_bytes = rec["size_bytes"]
        entry = {
            "id": f"{rec['sha256'][:10]}-{idx}",
            "title": clean_title(rec["filename"]),
            "filename": rec["filename"],
            "file_type": rec["file_type"],
            "rel_path": rec["rel_posix"],
            "folder_parts": folder_parts,
            "folder": folder_label,
            "semester": semester_label,
            "subject": subject_label,
            "size_bytes": served_bytes,
            "size_mb": round(served_bytes / MIB, 2),
            "orig_size_bytes": orig_bytes,
            "orig_size_mb": round(orig_bytes / MIB, 2),
            "optimized": assign["optimized"],
            "is_heavy": served_bytes > HEAVY_PDF_BYTES,
            "storage": assign["storage"],
            "url": assign["rel_url"],
            "sha256": rec["sha256"][:16],
        }
        if assign["storage"] == "skipped":
            skipped_entries.append(entry)
            continue
        notes_entries.append(entry)
        folder_counts[folder_label] = folder_counts.get(folder_label, 0) + 1

    total_bytes = sum(n["size_bytes"] for n in notes_entries)
    unique_bytes = sum(b["effective_size_bytes"] for b in unique_blobs)
    orig_unique_bytes = sum(b["orig_size_bytes"] for b in unique_blobs)
    pages_entries = [n for n in notes_entries if n["storage"] == "pages"]
    release_entries = [n for n in notes_entries if n["storage"] == "release"]
    pdf_count = sum(1 for n in notes_entries if n["file_type"] == "pdf")
    docx_count = sum(1 for n in notes_entries if n["file_type"] == "docx")
    xlsx_count = sum(1 for n in notes_entries if n["file_type"] == "xlsx")

    manifest = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_count": len(notes_entries),
        "pdf_count": pdf_count,
        "docx_count": docx_count,
        "xlsx_count": xlsx_count,
        "unique_count": len(unique_blobs) if not pages_only else len(copied_hashes),
        "raw_total_count": len(records),
        "total_size_mb": round(total_bytes / MIB, 2),
        "unique_size_mb": round(unique_bytes / MIB, 2),
        "orig_unique_size_mb": round(orig_unique_bytes / MIB, 2),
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
    enc_manifest_path = output_dir / "manifest.enc.json"
    if passcode:
        plaintext = json.dumps(manifest, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        envelope = encrypt_manifest_bytes(plaintext, passcode)
        enc_manifest_path.write_text(
            json.dumps(envelope, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        manifest_path.unlink(missing_ok=True)
        print("Encrypted manifest written to manifest.enc.json (plaintext manifest omitted).")
    else:
        manifest_path.write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        enc_manifest_path.unlink(missing_ok=True)

    if release_plan_path is not None:
        release_plan_path.parent.mkdir(parents=True, exist_ok=True)
        release_plan_path.write_text(
            json.dumps(release_plan, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    xlsx_summary = f", {xlsx_count} XLSX" if xlsx_count else ""
    print(
        f"Manifest built: {len(notes_entries)} files ({pdf_count} PDFs, {docx_count} DOCX{xlsx_summary}; "
        f"{len(unique_blobs)} unique, {manifest['unique_size_mb']:.2f} MiB served / "
        f"{manifest['orig_unique_size_mb']:.2f} MiB original)"
    )
    print(
        f"  GitHub Pages bundle: {len(copied_hashes)} unique files "
        f"({len(pages_entries)} folder entries), {manifest['pages_size_mb']:.2f} MiB "
        f"(cap {pages_cap_mb} MiB)"
    )
    if release_plan:
        print(
            f"  ::warning::Overflow beyond {pages_cap_mb} MiB cap: "
            f"{len(release_plan)} unique files ({len(release_entries)} entries, "
            f"{manifest['release_size_mb']:.2f} MiB) routed to Release '{release_tag}'."
        )
    if skipped_entries:
        print(
            f"  ::warning::Skipped {len(skipped_entries)} entries exceeding {pages_cap_mb} MiB cap."
        )

    return manifest


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Build MAIT Notes static site bundle and manifest."
    )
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
        "--optimize-above-mb",
        type=int,
        default=0,
        help="Compress PDFs larger than this MiB threshold using Ghostscript.",
    )
    parser.add_argument(
        "--opt-cache",
        type=Path,
        default=None,
        help="Cache directory for web-optimized PDFs.",
    )
    parser.add_argument(
        "--pages-only",
        action="store_true",
        help="Skip overflow files instead of routing them to GitHub Releases.",
    )
    parser.add_argument(
        "--passcode-env",
        default=None,
        help="Environment variable name holding a passcode to encrypt manifest.enc.json.",
    )
    args = parser.parse_args()

    passcode = os.environ.get(args.passcode_env, "") if args.passcode_env else ""
    if args.passcode_env and not passcode:
        print(f"ERROR: Environment variable {args.passcode_env} is empty or unset.", file=sys.stderr)
        return 1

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
            optimize_above_mb=args.optimize_above_mb,
            opt_cache_dir=args.opt_cache.resolve() if args.opt_cache else None,
            passcode=passcode or None,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
