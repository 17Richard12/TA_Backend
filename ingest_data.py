from services.rag_service import collection, ingest_pdfs_from_directory

if __name__ == "__main__":
    print("Memulai proses ekstraksi per paragraf dan pembaruan metadata jurnal PDF...")
    summary = ingest_pdfs_from_directory()
    print(
        f"Ringkasan ingest: {len(summary['processed'])} diproses, "
        f"{len(summary['corrupted_or_unreadable'])} rusak/tidak terbaca, "
        f"{len(summary['skipped_empty'])} kosong, "
        f"{len(summary.get('obsolete_chunks_removed', []))} chunk usang dihapus, "
        f"{len(summary.get('rolled_back', []))} di-rollback."
    )
    print(f"Total chunk paragraf aktif di ChromaDB: {collection.count()}")
    print("Proses Ingest Selesai! Database vektor siap digunakan.")
