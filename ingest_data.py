import argparse
from services.rag_service import DEFAULT_CHUNK_STRATEGY, collection, ingest_pdfs_from_directory

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Ingest jurnal PDF ke ChromaDB")
    ap.add_argument(
        "--strategy",
        choices=["full_text", "paragraph"],
        default=DEFAULT_CHUNK_STRATEGY,
        help="Strategi chunking: full_text (1 dokumen = 1 chunk penuh) atau paragraph",
    )
    args = ap.parse_args()

    label = "per dokumen penuh (full-text)" if args.strategy == "full_text" else "per paragraf"
    print(f"Memulai proses ekstraksi {label} dan pembaruan metadata jurnal PDF...")
    summary = ingest_pdfs_from_directory(chunk_strategy=args.strategy)
    print(
        f"Ringkasan ingest ({summary['chunk_strategy']}): {len(summary['processed'])} diproses, "
        f"{len(summary['corrupted_or_unreadable'])} rusak/tidak terbaca, "
        f"{len(summary['skipped_empty'])} kosong, "
        f"{len(summary.get('obsolete_chunks_removed', []))} chunk usang dihapus, "
        f"{len(summary.get('rolled_back', []))} di-rollback."
    )
    print(f"Total chunk aktif di ChromaDB: {collection.count()}")
    print("Proses Ingest Selesai! Database vektor siap digunakan.")
