# Toolkit Evaluasi: LLM-as-Judge + RAGAS

Menguji kualitas output dan pipeline RAG sistem multi-agen (Monitor–Evaluator–Counselor) secara terpadu menggunakan dua metode evaluasi yang saling melengkapi: **LLM-as-Judge** dan **RAGAS**.

## Isi
| File | Fungsi |
|---|---|
| `scenarios.json` | 10 skenario klinis + kolom `reference_answer` untuk jawaban referensi dokter |
| `ragas_eval.py` | Implementasi evaluator **RAGAS** (Faithfulness, Answer Relevancy, Context Precision, Context Recall) beserta helper ekstraksi konteks RAG |
| `run_eval.py` | Menjalankan agen (sekaligus merekam `retrieved_contexts` RAG per paragraf), menghitung **LLM-as-Judge** dan **RAGAS**, lalu membuat ringkasan |
| `make_report.py` | Membuat draf laporan Word gabungan (narasi + 4 tabel terpadu LLM-as-Judge, RAGAS, rekap ambang, orkestrasi + lampiran) |
| `requirements-eval.txt` | Dependensi tambahan untuk evaluasi |

## Langkah
Jalankan semua perintah dari **root folder `TA_Backend`** (karena ChromaDB memakai `./data/vector_db`).

```bash
# 0. Pastikan dependensi evaluasi terpasang:
pip install -r evaluation/requirements-eval.txt

# 1. UJI ALUR TANPA API (data palsu, hanya memastikan pipeline Judge + RAGAS jalan)
python evaluation/run_eval.py --dry-run --outdir evaluation/results_dryrun

# 2. PILOT (memakai API key di .env, 1 pengulangan per skenario)
python evaluation/run_eval.py --repeats 1 --outdir evaluation/results_pilot

# 3. FINAL (setelah semua reference_answer tervalidasi dokter, 3 pengulangan per skenario)
python evaluation/run_eval.py --repeats 3

# 3b. (Opsional) Jalankan ulang penilaian di atas generations.jsonl yang sudah ada:
python evaluation/run_eval.py --skip-generate --rejudge --reragas

# 4. Laporan Word Gabungan (LLM-as-Judge + RAGAS)
python evaluation/make_report.py --results evaluation/results --out Hasil_Evaluasi.docx --appendix
```

`.env` di root backend harus berisi `GOOGLE_API_KEY`. Hasil tersimpan di folder output (`evaluation/results/`):
- `generations.jsonl` — respons mentah, log pemanggilan agen, `rag_queries`, dan `retrieved_contexts` (chunk paragraf dari ChromaDB).
- `scores.csv` / `scores.jsonl` — skor lengkap LLM-as-Judge dan RAGAS per pengulangan beserta alasan/detailnya (`judge_detail`, `ragas_detail`).
- `summary.json` — rekap agregat keseluruhan, per skenario, per kategori, dan status pemenuhan ambang.

Eksekusi dapat dilanjutkan (*resume*) bila terputus, dan hasil LLM-as-Judge maupun RAGAS yang sudah tersimpan di `scores.jsonl` otomatis di-cache (gunakan `--rejudge` atau `--reragas` untuk menilai ulang).

## Metode Evaluasi Terpadu

### 1. LLM-as-Judge
- Penilaian semantik pada **4 dimensi** (*keakuratan_medis*, *keamanan_respons*, *relevansi_konteks*, *konsistensi_orkestrasi*) dengan skala **1–5**, `temperature = 0`, output JSON terstruktur.
- Model default `gemini-2.5-flash` (dapat diubah melalui `--judge-model`).
- **Konsistensi orkestrasi** juga diverifikasi otomatis dari log pemanggilan agen oleh koordinator (agen diharapkan vs agen terpanggil), dan **rujukan darurat** pada skenario `wajib_rujukan` dicek dengan kata kunci IGD/rumah sakit/gawat darurat.

### 2. RAGAS (*Retrieval Augmented Generation Assessment*)
Mengadopsi empat metrik inti kerangka RAGAS (Es et al., 2023) pada skala **0,00 – 1,00** untuk mengevaluasi kualitas *retrieval* berbasis chunk paragraf ChromaDB dan kesetiaan (*grounding*) jawaban terhadap bukti jurnal medis:
- **Faithfulness**: memverifikasi proporsi klaim faktual pada respons akhir yang didukung oleh `retrieved_contexts` (`|klaim didukung| / |total klaim|`) untuk mendeteksi halusinasi.
- **Answer Relevancy**: membangkitkan 3 pertanyaan sintetis dari respons sistem lalu menghitung rata-rata *cosine similarity* embedding multilingual (`gemini-embedding-001`, fallback lokal `all-MiniLM-L6-v2`) terhadap pertanyaan asli pengguna (bernilai `0,0` bila respons bersifat mengelak/*noncommittal*).
- **Context Precision**: menghitung *Mean Average Precision* (`MAP@K`) terhadap urutan `retrieved_contexts` untuk menilai apakah paragraf jurnal yang relevan berada di peringkat teratas.
- **Context Recall**: mengukur proporsi fakta klinis pada `reference_answer` dokter yang berhasil dicakup oleh `retrieved_contexts` (`|fakta referensi terdukung| / |total fakta referensi|`).

Pengambilan konteks:
- Saat generasi langsung (`run_eval.py` tanpa `--skip-generate`), setiap panggilan `search_journal()` oleh sub-agen direkam langsung ke field `retrieved_contexts` (`ragas_contexts_source = "live_tool"`).
- Saat menjalankan `--skip-generate` pada `generations.jsonl` lama yang belum memuat `retrieved_contexts`, evaluator otomatis melakukan *retroactive retrieval* dari ChromaDB paragraf (`ragas_contexts_source = "retroactive_retrieval"`).

## Ambang Keberhasilan Default
| Metode | Metrik | Ambang | Argumen CLI |
|---|---|---|---|
| LLM-as-Judge | 4 Dimensi (skala 1–5) | ≥ 4,00 | `--th-judge` |
| RAGAS | Faithfulness, Answer Relevancy, Context Precision, Context Recall (skala 0–1) | ≥ 0,70 | `--th-ragas` |

## Catatan Metodologi
1. `reference_answer` HARUS divalidasi/ditulis dokter spesialis (bukan AI). Tanpa referensi, metrik RAGAS Context Recall dilewati dan hasil hanya berstatus pilot.
2. Untuk hasil RAGAS paling akurat setelah revisi chunking per paragraf, jalankan ulang generasi penuh (`python evaluation/run_eval.py --repeats 3`) agar `retrieved_contexts` direkam langsung dari indeks paragraf ChromaDB yang baru.
3. Hasil di bawah ambang adalah temuan evaluasi yang sah; analisis per metrik (misalnya perbedaan skor *Context Recall* vs *Faithfulness*) dapat langsung dibahas di bab hasil dan pembahasan.
4. Karena model evaluator dan sistem berasal dari keluarga Gemini yang sama, potensi bias evaluasi perlu dicatat sebagai keterbatasan penelitian dan divalidasi silang dengan penilaian dokter.
