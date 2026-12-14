#!/usr/bin/env python3
"""
Script Audit Knowledge Base RAG (READ-ONLY — tidak mengubah atau menghapus ChromaDB).

Contoh penggunaan (dari root TA_Backend):
    python scripts/audit_rag.py
    python scripts/audit_rag.py --json-out evaluation/rag_audit_report.json
"""
import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services.rag_service import (
    EMBEDDING_MAX_TOKENS,
    _DEFAULT_DATA_DIR,
    collection,
    compute_file_sha256,
    extract_document_metadata,
    extract_pdf_pages_with_fallback,
    get_collection_distance_metric,
    is_garbled_text,
    load_source_metadata_manifest,
    sanitize_doi,
    sanitize_url,
)


def _percentile(sorted_vals: List[int], p: float) -> int:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, int(round((len(sorted_vals) - 1) * p))))
    return int(sorted_vals[idx])


def run_audit(
    data_dir: str = _DEFAULT_DATA_DIR,
    target_collection=None,
    skip_pdf_scan: bool = False,
) -> Dict[str, Any]:
    col = target_collection if target_collection is not None else collection
    manifest_path = os.path.join(data_dir, "source_metadata.json")
    manifest = load_source_metadata_manifest(manifest_path)

    disk_pdfs = sorted(
        (f for f in os.listdir(data_dir) if f.lower().endswith(".pdf")),
        key=lambda x: (0, int(x[:-4])) if x[:-4].isdigit() else (1, x),
    ) if os.path.isdir(data_dir) else []

    distance_metric = get_collection_distance_metric(col)
    raw = col.get(include=["documents", "metadatas"])
    ids = raw.get("ids") or []
    docs = raw.get("documents") or []
    metas = raw.get("metadatas") or []

    chunks_per_pdf: Counter = Counter()
    dois_per_pdf: Dict[str, set] = defaultdict(set)
    titles_per_pdf: Dict[str, set] = defaultdict(set)
    urls_per_pdf: Dict[str, set] = defaultdict(set)
    shas_per_pdf: Dict[str, set] = defaultdict(set)
    parsers_in_collection: Dict[str, set] = defaultdict(set)
    invalid_urls: Dict[str, List[str]] = defaultdict(list)
    malformed_dois: Dict[str, List[str]] = defaultdict(list)
    garbled_chunks_in_collection: List[str] = []

    fp_seen: Dict[str, List[str]] = defaultdict(list)
    char_lengths: List[int] = []
    approx_token_lengths: List[int] = []

    for cid, doc, meta in zip(ids, docs, metas):
        m = meta or {}
        src = str(m.get("source") or (cid.split("_page_")[0] if "_page_" in cid else "unknown"))
        chunks_per_pdf[src] += 1

        doi = str(m.get("doi") or "").strip()
        url = str(m.get("url") or "").strip()
        title = str(m.get("title") or "").strip()
        sha = str(m.get("sha256") or "").strip()
        parser_name = str(m.get("parser_used") or "").strip()

        if doi:
            dois_per_pdf[src].add(doi)
            if sanitize_doi(doi) != doi:
                if doi not in malformed_dois[src]:
                    malformed_dois[src].append(doi)
        if url:
            urls_per_pdf[src].add(url)
            if not sanitize_url(url):
                if url not in invalid_urls[src]:
                    invalid_urls[src].append(url)
        if title:
            titles_per_pdf[src].add(title)
        if sha:
            shas_per_pdf[src].add(sha)
        if parser_name:
            parsers_in_collection[src].add(parser_name)

        txt = doc or ""
        if m.get("is_garbled") is True or is_garbled_text(txt):
            garbled_chunks_in_collection.append(cid)
        char_lengths.append(len(txt))
        # WordPiece approx ~1.3 tokens per word for biomedical English text
        approx_token_lengths.append(int(round(len(txt.split()) * 1.3)))

        norm_fp = re.sub(r"\W+", " ", txt.lower()).strip()[:200]
        if norm_fp:
            fp_seen[norm_fp].append(cid)

    duplicate_groups = [cids for cids in fp_seen.values() if len(cids) > 1]
    duplicate_chunk_count = sum(len(g) - 1 for g in duplicate_groups)

    ingested_docs = sorted(chunks_per_pdf.keys())
    disk_set = set(disk_pdfs)
    ingested_set = set(ingested_docs)

    missing_from_collection = sorted(disk_set - ingested_set)
    zero_valid_chunks = sorted([f for f in disk_pdfs if chunks_per_pdf.get(f, 0) == 0])
    docs_multiple_dois = {s: sorted(ds) for s, ds in sorted(dois_per_pdf.items()) if len(ds) > 1}
    docs_empty_doi = sorted([s for s in ingested_docs if not dois_per_pdf.get(s)])
    docs_inconsistent_titles = {s: sorted(ts) for s, ts in sorted(titles_per_pdf.items()) if len(ts) > 1}

    corrupted_or_unreadable: Dict[str, Any] = {}
    checksum_changed: Dict[str, Dict[str, str]] = {}
    stale_metadata_docs: Dict[str, Dict[str, Any]] = {}
    parsers_used_on_disk: Dict[str, str] = {}

    if not skip_pdf_scan:
        for fn in disk_pdfs:
            fp = os.path.join(data_dir, fn)
            actual_sha = compute_file_sha256(fp)
            man_entry = manifest.get(fn)
            if isinstance(man_entry, dict) and man_entry.get("sha256") and man_entry["sha256"] != actual_sha:
                checksum_changed[fn] = {
                    "manifest_sha256": man_entry["sha256"],
                    "actual_sha256": actual_sha,
                }
            stored_shas = shas_per_pdf.get(fn, set())
            if stored_shas and actual_sha not in stored_shas:
                checksum_changed[fn] = {
                    **checksum_changed.get(fn, {}),
                    "chromadb_sha256": sorted(stored_shas)[0],
                    "actual_sha256": actual_sha,
                }

            try:
                extracted = extract_pdf_pages_with_fallback(fp)
                if extracted["error"] == "encrypted":
                    corrupted_or_unreadable[fn] = {"reason": "encrypted"}
                    continue
                if extracted["error"] and not extracted["pages"]:
                    corrupted_or_unreadable[fn] = {"reason": f"read_error: {extracted['error']}"}
                    continue

                parsers_used_on_disk[fn] = extracted["parser_used"]
                if extracted["garbled_pages"] > 0:
                    corrupted_or_unreadable[fn] = {
                        "garbled_pages": extracted["garbled_pages"],
                        "total_pages": extracted["total_pages"],
                        "parser_used": extracted["parser_used"],
                    }

                expected_meta = extract_document_metadata(
                    fp,
                    reader=None,
                    filename=fn,
                    manifest=manifest,
                    front_pages=extracted["pages"][:2],
                    pdf_metadata=extracted["pdf_metadata"],
                )
                if fn in ingested_set:
                    stored_dois = sorted(dois_per_pdf.get(fn, set()))
                    stored_titles = sorted(titles_per_pdf.get(fn, set()))
                    expected_doi = expected_meta["doi"]
                    expected_title = expected_meta["title"]
                    doi_mismatch = (stored_dois != ([expected_doi] if expected_doi else []))
                    title_mismatch = (stored_titles != [expected_title])
                    sha_missing_or_old = (actual_sha not in stored_shas)
                    if doi_mismatch or title_mismatch or sha_missing_or_old:
                        stale_metadata_docs[fn] = {
                            "stored_dois": stored_dois,
                            "expected_doi": expected_doi,
                            "stored_titles": stored_titles,
                            "expected_title": expected_title,
                            "sha_synced": not sha_missing_or_old,
                        }
            except Exception as exc:
                corrupted_or_unreadable[fn] = {"reason": f"read_error: {exc}"}

    char_lengths.sort()
    approx_token_lengths.sort()
    over_token_limit = sum(1 for t in approx_token_lengths if t > EMBEDDING_MAX_TOKENS)

    report = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "data_dir": data_dir,
        "collection_name": getattr(col, "name", "unknown"),
        "distance_metric": distance_metric,
        "embedding_max_tokens": EMBEDDING_MAX_TOKENS,
        "counts": {
            "pdfs_on_disk": len(disk_pdfs),
            "documents_in_collection": len(ingested_docs),
            "total_chunks": len(ids),
            "pdfs_missing_from_collection": len(missing_from_collection),
            "pdfs_with_zero_valid_chunks": len(zero_valid_chunks),
            "pdfs_with_corrupted_or_garbled_pages": len(corrupted_or_unreadable),
            "garbled_chunks_in_collection": len(garbled_chunks_in_collection),
            "docs_checksum_changed": len(checksum_changed),
            "docs_with_stale_metadata": len(stale_metadata_docs),
            "docs_with_multiple_dois": len(docs_multiple_dois),
            "docs_with_malformed_dois": len(malformed_dois),
            "docs_with_empty_doi": len(docs_empty_doi),
            "docs_with_inconsistent_titles": len(docs_inconsistent_titles),
            "docs_with_invalid_urls": len(invalid_urls),
            "duplicate_chunk_count": duplicate_chunk_count,
            "chunks_exceeding_embedding_token_limit": over_token_limit,
        },
        "chunk_length_distribution_chars": {
            "min": char_lengths[0] if char_lengths else 0,
            "p25": _percentile(char_lengths, 0.25),
            "median": _percentile(char_lengths, 0.50),
            "p75": _percentile(char_lengths, 0.75),
            "p95": _percentile(char_lengths, 0.95),
            "max": char_lengths[-1] if char_lengths else 0,
        },
        "approx_token_distribution": {
            "min": approx_token_lengths[0] if approx_token_lengths else 0,
            "median": _percentile(approx_token_lengths, 0.50),
            "p95": _percentile(approx_token_lengths, 0.95),
            "max": approx_token_lengths[-1] if approx_token_lengths else 0,
            "pct_over_256_tokens": round((over_token_limit / max(len(approx_token_lengths), 1)) * 100.0, 2),
        },
        "chunks_per_pdf": dict(sorted(chunks_per_pdf.items(), key=lambda kv: (0, int(kv[0][:-4])) if kv[0][:-4].isdigit() else (1, kv[0]))),
        "missing_from_collection": missing_from_collection,
        "zero_valid_chunks": zero_valid_chunks,
        "corrupted_or_unreadable": corrupted_or_unreadable,
        "checksum_changed": checksum_changed,
        "stale_metadata_docs": stale_metadata_docs,
        "docs_multiple_dois": docs_multiple_dois,
        "docs_malformed_dois": dict(malformed_dois),
        "docs_empty_doi": docs_empty_doi,
        "docs_inconsistent_titles": docs_inconsistent_titles,
        "docs_invalid_urls": dict(invalid_urls),
        "garbled_chunks_in_collection": garbled_chunks_in_collection[:20],
        "parsers_used_in_collection": {k: sorted(v) for k, v in sorted(parsers_in_collection.items())},
        "parsers_used_on_disk": parsers_used_on_disk,
        "sample_duplicate_groups": duplicate_groups[:15],
    }
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", default=_DEFAULT_DATA_DIR)
    ap.add_argument("--json-out", default=None, help="Simpan laporan audit lengkap dalam format JSON")
    ap.add_argument("--skip-pdf-scan", action="store_true", help="Hanya audit isi ChromaDB tanpa membaca ulang PDF")
    args = ap.parse_args()

    rep = run_audit(data_dir=args.data_dir, skip_pdf_scan=args.skip_pdf_scan)
    c = rep["counts"]
    d = rep["chunk_length_distribution_chars"]
    t = rep["approx_token_distribution"]

    print("=== AUDIT KNOWLEDGE BASE RAG (READ-ONLY) ===")
    print(f"Collection               : {rep['collection_name']} (distance metric: {rep['distance_metric']})")
    print(f"PDF di disk              : {c['pdfs_on_disk']}")
    print(f"Dokumen ter-ingest       : {c['documents_in_collection']}")
    print(f"Total chunk di ChromaDB  : {c['total_chunks']}")
    print(f"PDF belum di collection  : {c['pdfs_missing_from_collection']} {rep['missing_from_collection']}")
    print(f"PDF 0 chunk valid        : {c['pdfs_with_zero_valid_chunks']} {rep['zero_valid_chunks']}")
    print(f"PDF halaman garbled/rusak: {c['pdfs_with_corrupted_or_garbled_pages']} {list(rep['corrupted_or_unreadable'].keys())}")
    print(f"Chunk garbled di indeks  : {c['garbled_chunks_in_collection']}")
    print(f"Checksum berubah         : {c['docs_checksum_changed']}")
    print(f"Metadata usang/mismatch  : {c['docs_with_stale_metadata']}")
    print(f"Dokumen >1 DOI           : {c['docs_with_multiple_dois']}")
    print(f"Dokumen DOI rusak/fig    : {c['docs_with_malformed_dois']}")
    print(f"Dokumen DOI kosong       : {c['docs_with_empty_doi']}")
    print(f"Judul tidak konsisten    : {c['docs_with_inconsistent_titles']}")
    print(f"URL format tidak valid   : {c['docs_with_invalid_urls']}")
    print(f"Chunk duplikat           : {c['duplicate_chunk_count']}")
    print(f"Distribusi panjang (char): min={d['min']} p25={d['p25']} med={d['median']} p75={d['p75']} p95={d['p95']} max={d['max']}")
    print(f"Estimasi token (max 256) : med={t['median']} p95={t['p95']} max={t['max']} (>256 token: {t['pct_over_256_tokens']}%)")

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Laporan JSON tersimpan di: {out_path}")


if __name__ == "__main__":
    main()
