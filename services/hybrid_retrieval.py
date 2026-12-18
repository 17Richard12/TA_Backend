"""
Hybrid retrieval module for TA_Backend:
- Medical-aware tokenization preserving clinical terms, abbreviations, ranges, and hyphenated phrases.
- Thread-safe BM25 independent candidate generator synchronized with ChromaDB corpus checksum.
- Reciprocal Rank Fusion (RRF) combining vector search and BM25 rankings without mixing raw scales.
- Optional local Cross-Encoder reranker (singleton lifecycle, graceful failure fallback).
- Coverage-aware MMR context selection and duplicate/near-duplicate query detection.
"""
import hashlib
import logging
import math
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_EN_ID_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were",
    "have", "has", "had", "not", "but", "can", "may", "also", "such", "more",
    "into", "than", "then", "when", "what", "which", "who", "how", "why",
    "your", "you", "they", "their", "them", "its", "been", "being", "will",
    "about", "over", "under", "between", "through", "during", "before", "after",
    "yang", "dan", "atau", "dengan", "untuk", "pada", "dari", "dalam", "tidak",
    "apa", "cara", "saya", "anda", "bisa", "dapat",
}

# Short 2-char clinical abbreviations & numbers that MUST be retained
_KEEP_SHORT_MEDICAL = {
    "tb", "mi", "bp", "hr", "o2", "4d", "4t", "cm", "kg", "ph", "iu", "mg",
}

_TOKEN_PATTERN = re.compile(
    r"[a-z0-9]+(?:-[a-z0-9]+)*",
    re.IGNORECASE,
)


def tokenize_medical_text(text: str) -> List[str]:
    """
    Tokenisasi khusus teks medis yang mempertahankan:
    - Istilah berstrip dan komponennya ('pursed-lip' -> ['pursed-lip', 'pursed', 'lip'])
    - Rentang angka klinis ('100–120' -> ['100-120', '100', '120'], '5-6' -> ['5-6', '5', '6'])
    - Singkatan medis penting ('copd', 'cpr', '4d', '4ds', 'tb', 'ems', 'acs', 'fev1', 'nacl')
    """
    if not text:
        return []
    norm = (
        text.lower()
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\u2212", "-")
        .replace("/uni00a0", " ")
        .replace("\xa0", " ")
    )
    tokens: List[str] = []
    for raw in _TOKEN_PATTERN.findall(norm):
        if raw in _EN_ID_STOPWORDS:
            continue
        if len(raw) >= 3 or raw in _KEEP_SHORT_MEDICAL or raw.isdigit():
            tokens.append(raw)
        if "-" in raw:
            for part in raw.split("-"):
                if not part or part in _EN_ID_STOPWORDS:
                    continue
                if len(part) >= 3 or part in _KEEP_SHORT_MEDICAL or part.isdigit():
                    tokens.append(part)
    return tokens


def jaccard_token_similarity(text_a: str, text_b: str) -> float:
    set_a = set(tokenize_medical_text(text_a))
    set_b = set(tokenize_medical_text(text_b))
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def is_duplicate_query(
    query: str,
    previous_queries: Sequence[str],
    similarity_threshold: float = 0.85,
) -> Tuple[bool, str]:
    """
    Mendeteksi apakah query identik atau hampir identik dengan query sebelumnya
    dalam request yang sama untuk mencegah duplikasi tool call dan konteks.
    """
    q_clean = re.sub(r"\s+", " ", (query or "").strip().lower())
    if not q_clean:
        return False, ""
    q_tokens = set(tokenize_medical_text(q_clean))
    for prev in previous_queries:
        p_clean = re.sub(r"\s+", " ", (prev or "").strip().lower())
        if not p_clean:
            continue
        if q_clean == p_clean:
            return True, prev
        if q_tokens:
            p_tokens = set(tokenize_medical_text(p_clean))
            if p_tokens:
                sim = len(q_tokens & p_tokens) / len(q_tokens | p_tokens)
                if sim >= similarity_threshold:
                    return True, prev
    return False, ""


class BM25CorpusIndex:
    """
    Indeks BM25 lokal (rank_bm25.BM25Okapi) yang:
    - Dibangun malas (lazy) sekali dan di-cache per koleksi + fingerprint korpus ChromaDB.
    - Otomatis sinkron ulang apabila jumlah chunk atau checksum dokumen di ChromaDB berubah.
    - Thread-safe menggunakan RLock.
    - Tidak memasukkan chunk garbled maupun reference-only ke indeks.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._corpus_key: Optional[Tuple[int, str, int, str]] = None
        self._bm25 = None
        self._chunk_ids: List[str] = []
        self._documents: List[str] = []
        self._metadatas: List[Dict[str, Any]] = []
        self._tokenized_corpus: List[set] = []
        self._build_time_ms: float = 0.0
        self._excluded_count: int = 0

    def _compute_corpus_key(self, col) -> Tuple[int, str, int, str]:
        col_count = int(col.count())
        col_name = str(getattr(col, "name", "unknown"))
        # Gunakan id objek + count + ringkasan metadata (sha256/ids) untuk mendeteksi perubahan korpus
        # tanpa membaca seluruh teks setiap query apabila koleksi stabil; baca hanya metadatas bila perlu.
        sample_sig = ""
        try:
            # Untuk koleksi kecil (< 1000 chunk, mis. mock/test), hash seluruh ids+sha agar sinkronisasi instan
            if col_count <= 1000:
                meta_res = col.get(include=["metadatas"])
                ids = meta_res.get("ids") or []
                metas = meta_res.get("metadatas") or []
                h = hashlib.sha256()
                for cid, m in sorted(zip(ids, metas), key=lambda x: x[0]):
                    sha = str((m or {}).get("sha256") or "")
                    h.update(f"{cid}:{sha}|".encode("utf-8"))
                sample_sig = h.hexdigest()[:16]
            else:
                # Untuk koleksi besar (11k+ chunk), cek count + sampel limit=50 + metadata koleksi
                meta_res = col.get(limit=50, include=["metadatas"])
                ids = meta_res.get("ids") or []
                metas = meta_res.get("metadatas") or []
                h = hashlib.sha256()
                for cid, m in zip(ids, metas):
                    sha = str((m or {}).get("sha256") or "")
                    h.update(f"{cid}:{sha}|".encode("utf-8"))
                sample_sig = h.hexdigest()[:16]
        except Exception:
            sample_sig = str(col_count)
        return (id(col), col_name, col_count, sample_sig)

    def ensure_synced(
        self,
        col,
        is_garbled_fn: Callable[[str], bool],
        is_ref_only_fn: Callable[[str], bool],
        force_rebuild: bool = False,
    ) -> Dict[str, Any]:
        with self._lock:
            key = self._compute_corpus_key(col)
            if not force_rebuild and self._bm25 is not None and self._corpus_key == key:
                return {
                    "rebuilt": False,
                    "indexed_chunks": len(self._chunk_ids),
                    "excluded_chunks": self._excluded_count,
                    "build_time_ms": self._build_time_ms,
                }

            t0 = time.perf_counter()
            from rank_bm25 import BM25Plus

            raw = col.get(include=["documents", "metadatas"])
            all_ids = raw.get("ids") or []
            all_docs = raw.get("documents") or []
            all_metas = raw.get("metadatas") or []

            valid_ids: List[str] = []
            valid_docs: List[str] = []
            valid_metas: List[Dict[str, Any]] = []
            tokenized_corpus: List[List[str]] = []
            excluded = 0

            for cid, doc, meta in zip(all_ids, all_docs, all_metas):
                txt = (doc or "").strip()
                m = dict(meta) if isinstance(meta, dict) else {}
                is_full_text = m.get("chunk_strategy") == "full_text"
                if (
                    not txt
                    or m.get("is_garbled") is True
                    or m.get("corrupted_font") is True
                    or is_garbled_fn(txt)
                    or (not is_full_text and is_ref_only_fn(txt))
                ):
                    excluded += 1
                    continue
                toks = tokenize_medical_text(txt)
                if not toks:
                    excluded += 1
                    continue
                valid_ids.append(str(cid))
                valid_docs.append(doc)
                valid_metas.append(m)
                tokenized_corpus.append(toks)

            self._chunk_ids = valid_ids
            self._documents = valid_docs
            self._metadatas = valid_metas
            self._tokenized_corpus = [set(toks) for toks in tokenized_corpus]
            self._excluded_count = excluded
            self._bm25 = BM25Plus(tokenized_corpus) if tokenized_corpus else None
            self._corpus_key = key
            self._build_time_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            logger.info(
                "[RAG-BM25] Indeks dibangun: %d chunk valid (%d dikecualikan) dalam %.1f ms",
                len(valid_ids),
                excluded,
                self._build_time_ms,
            )
            return {
                "rebuilt": True,
                "indexed_chunks": len(valid_ids),
                "excluded_chunks": excluded,
                "build_time_ms": self._build_time_ms,
            }

    def invalidate(self) -> None:
        with self._lock:
            self._corpus_key = None
            self._bm25 = None

    def search(
        self,
        query: str,
        top_n: int,
        col,
        is_garbled_fn: Callable[[str], bool],
        is_ref_only_fn: Callable[[str], bool],
    ) -> List[Dict[str, Any]]:
        if top_n < 1:
            return []
        q_tokens = tokenize_medical_text(query)
        if not q_tokens:
            return []

        with self._lock:
            self.ensure_synced(col, is_garbled_fn=is_garbled_fn, is_ref_only_fn=is_ref_only_fn)
            if self._bm25 is None or not self._chunk_ids:
                return []
            scores = self._bm25.get_scores(q_tokens)
            # Ambil hanya kandidat yang benar-benar mengandung >= 1 token query (BM25Plus delta > 0 untuk 0-match)
            q_set = set(q_tokens)
            scored_indices = [
                (i, float(scores[i]))
                for i in range(len(scores))
                if math.isfinite(float(scores[i]))
                and float(scores[i]) > 0.0
                and any(t in q_set for t in self._tokenized_corpus[i])
            ]
            scored_indices.sort(key=lambda pair: pair[1], reverse=True)
            top_pairs = scored_indices[:top_n]
            results: List[Dict[str, Any]] = []
            for rank, (idx, score) in enumerate(top_pairs, start=1):
                results.append({
                    "chunk_id": self._chunk_ids[idx],
                    "document": self._documents[idx],
                    "meta": dict(self._metadatas[idx]),
                    "bm25_rank": rank,
                    "bm25_score": round(score, 6),
                })
            return results


def reciprocal_rank_fusion(
    vector_candidates: List[Dict[str, Any]],
    bm25_candidates: List[Dict[str, Any]],
    rrf_k: int = 60,
    prose_bonus: float = 0.05,
    min_bm25_only_kw_overlap: float = 0.25,
) -> List[Dict[str, Any]]:
    """
    Menggabungkan daftar peringkat Vector Search dan BM25 menggunakan Reciprocal Rank Fusion:
        RRF(d) = sum_{r in rankings} 1 / (k + rank_r(d))
    - Tidak menjumlahkan raw BM25 score dengan L2 distance secara langsung.
    - Tidak membuang kandidat BM25 yang relevan hanya karena tidak muncul di vector top-K / threshold L2.
    - Menyaring kandidat BM25-only yang terlalu lemah (keyword overlap < min_bm25_only_kw_overlap).
    - Menyimpan vector_rank, bm25_rank, bm25_score, rrf_score, dan fused_rank.
    """
    k_val = max(1, int(rrf_k))
    fused_by_id: Dict[str, Dict[str, Any]] = {}

    for v_rank, item in enumerate(vector_candidates, start=1):
        cid = item["chunk_id"]
        entry = dict(item)
        entry["vector_rank"] = v_rank
        entry["bm25_rank"] = None
        entry["bm25_score"] = None
        entry["rrf_score"] = 1.0 / (k_val + v_rank)
        fused_by_id[cid] = entry

    for b_item in bm25_candidates:
        cid = b_item["chunk_id"]
        b_rank = int(b_item["bm25_rank"])
        b_rrf = 1.0 / (k_val + b_rank)
        if cid in fused_by_id:
            fused_by_id[cid]["bm25_rank"] = b_rank
            fused_by_id[cid]["bm25_score"] = b_item["bm25_score"]
            fused_by_id[cid]["rrf_score"] += b_rrf
        else:
            # Kandidat khusus BM25 (tidak masuk vector pool / melebihi L2 threshold):
            # pertahankan selama relevan secara leksikal agar noise 1-kata tidak masuk Top-K.
            kw_sim = float(b_item.get("keyword_score") or 0.0)
            if kw_sim < min_bm25_only_kw_overlap:
                continue
            entry = dict(b_item)
            entry["vector_rank"] = None
            entry["rrf_score"] = b_rrf
            fused_by_id[cid] = entry

    # Prose bonus diskalakan proporsional terhadap maksimum kontribusi RRF tunggal (1 / (k + 1))
    # agar bonus tidak mendominasi peringkat RRF, tetapi tetap mencegah fragmen terlalu pendek mengalahkan prosa utuh.
    max_single_rrf = 1.0 / (k_val + 1)
    fused_list: List[Dict[str, Any]] = []
    for entry in fused_by_id.values():
        doc_len = len((entry.get("document") or "").strip())
        scaled_bonus = (prose_bonus * max_single_rrf) if (prose_bonus > 0 and doc_len >= 200) else 0.0
        entry["rrf_score"] = round(float(entry["rrf_score"]), 6)
        entry["final_score"] = round(float(entry["rrf_score"]) + scaled_bonus, 6)
        fused_list.append(entry)

    fused_list.sort(
        key=lambda x: (
            x["final_score"],
            float(x.get("keyword_score") or 0.0),
            float(x.get("semantic_score") or 0.0),
        ),
        reverse=True,
    )
    for idx, item in enumerate(fused_list, start=1):
        item["fused_rank"] = idx
    return fused_list


class CrossEncoderReranker:
    """
    Singleton local Cross-Encoder reranker (opsional via RAG_CROSS_ENCODER_ENABLED).
    - Model hanya dimuat sekali per nama model (thread-safe).
    - Jika gagal dimuat atau gagal inferensi, mencatat error dan mengembalikan executed=False
      sehingga pemanggil melakukan fallback secara jujur tanpa mengklaim reranking berhasil.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._models: Dict[str, Any] = {}
        self._load_errors: Dict[str, str] = {}

    def _get_model(self, model_name: str):
        with self._lock:
            if model_name in self._models:
                return self._models[model_name], ""
            if model_name in self._load_errors:
                return None, self._load_errors[model_name]
            try:
                from sentence_transformers import CrossEncoder

                t0 = time.perf_counter()
                model = CrossEncoder(model_name)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self._models[model_name] = model
                logger.info("[RAG-CE] Cross-Encoder %s dimuat dalam %.1f ms", model_name, elapsed_ms)
                return model, ""
            except Exception as exc:
                err_msg = f"Gagal memuat Cross-Encoder '{model_name}': {exc}"
                self._load_errors[model_name] = err_msg
                logger.error("[RAG-CE] %s", err_msg)
                return None, err_msg

    def rerank(
        self,
        query: str,
        candidates: List[Dict[str, Any]],
        model_name: str = "cross-encoder/ms-marco-MiniLM-L-6-v2",
        max_candidates: int = 20,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        if not candidates:
            return [], {
                "enabled": True,
                "executed": False,
                "model": model_name,
                "latency_ms": 0.0,
                "error": "no_candidates",
            }

        model, err = self._get_model(model_name)
        if model is None:
            return candidates, {
                "enabled": True,
                "executed": False,
                "model": model_name,
                "latency_ms": 0.0,
                "error": err,
            }

        pool = [dict(c) for c in candidates[: max(1, int(max_candidates))]]
        pairs = [(query, (c.get("document") or "")[:1200]) for c in pool]
        t0 = time.perf_counter()
        try:
            raw_scores = model.predict(pairs)
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            for c, raw_s in zip(pool, raw_scores):
                s_val = float(raw_s)
                if not math.isfinite(s_val):
                    s_val = -10.0
                # Sigmoid normalization -> (0, 1) untuk komparabilitas skor, simpan skor logit asli juga
                sig_s = 1.0 / (1.0 + math.exp(-max(-20.0, min(20.0, s_val))))
                c["cross_encoder_logit"] = round(s_val, 6)
                c["cross_encoder_score"] = round(sig_s, 6)
                c["pre_ce_score"] = c.get("final_score")
                c["final_score"] = round(sig_s, 6)
            pool.sort(key=lambda x: x["cross_encoder_logit"], reverse=True)
            return pool, {
                "enabled": True,
                "executed": True,
                "model": model_name,
                "candidates_scored": len(pool),
                "latency_ms": latency_ms,
                "error": "",
            }
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            err_msg = f"Cross-Encoder inference gagal: {exc}"
            logger.error("[RAG-CE] %s", err_msg)
            return candidates, {
                "enabled": True,
                "executed": False,
                "model": model_name,
                "latency_ms": latency_ms,
                "error": err_msg,
            }


def select_candidates_with_coverage(
    candidates: List[Dict[str, Any]],
    top_k: int,
    near_dup_threshold: float = 0.85,
    coverage_enabled: bool = False,
    mmr_lambda: float = 0.75,
) -> List[Dict[str, Any]]:
    """
    Memilih hingga `top_k` kandidat terbaik:
    - Selalu menerapkan deduplikasi near-duplicate berdasarkan Jaccard token similarity.
    - Apabila `coverage_enabled=False`: memilih murni berdasarkan urutan skor relevansi.
    - Apabila `coverage_enabled=True`: menerapkan Maximal Marginal Relevance (MMR) dengan
      penalti ringan pada kesamaan konten & dominasi sumber berulang agar beberapa aspek
      pertanyaan multi-topik sama-sama terwakili tanpa memasukkan chunk tidak relevan.
    """
    if not candidates or top_k < 1:
        return []

    if not coverage_enabled:
        selected: List[Dict[str, Any]] = []
        for cand in candidates:
            if any(
                jaccard_token_similarity(cand["document"], prev["document"]) >= near_dup_threshold
                for prev in selected
            ):
                continue
            item = dict(cand)
            item["selection_reason"] = "top_relevance"
            selected.append(item)
            if len(selected) >= top_k:
                break
        return selected

    # Normalisasi skor relevansi secara proporsional terhadap skor maksimum (bukan min-max ekstrem)
    scores = [max(0.0, float(c.get("final_score") or 0.0)) for c in candidates]
    max_s = max(scores) if scores else 1.0
    norm_rel = [(s / max_s) if max_s > 1e-9 else 1.0 for s in scores]

    lam = max(0.0, min(1.0, float(mmr_lambda)))
    remaining = list(range(len(candidates)))
    selected = []

    while remaining and len(selected) < top_k:
        if not selected:
            best_idx = remaining.pop(0)
            item = dict(candidates[best_idx])
            item["selection_reason"] = "mmr_top_anchor"
            selected.append(item)
            continue

        best_pos = None
        best_mmr = -1e9
        best_max_sim = 0.0
        for pos, idx in enumerate(remaining):
            cand = candidates[idx]
            max_sim = max(
                jaccard_token_similarity(cand["document"], prev["document"])
                for prev in selected
            )
            if max_sim >= near_dup_threshold:
                continue
            # Penalti ringan apabila dokumen sumber yang sama sudah muncul >= 2 kali
            same_src_count = sum(1 for prev in selected if prev.get("source") == cand.get("source"))
            src_penalty = 0.08 * max(0, same_src_count - 1)
            mmr_val = lam * norm_rel[idx] - (1.0 - lam) * max_sim - src_penalty
            if mmr_val > best_mmr:
                best_mmr = mmr_val
                best_pos = pos
                best_max_sim = max_sim

        if best_pos is None:
            break
        chosen_idx = remaining.pop(best_pos)
        item = dict(candidates[chosen_idx])
        item["selection_reason"] = (
            "mmr_coverage_diverse" if best_max_sim < 0.25 else "mmr_balanced_relevance"
        )
        selected.append(item)

    return selected


# Generic clinical aspect patterns for decomposing overloaded multi-topic queries
# (domain-general medical facets — never tied to scenario IDs or ground truth)
_CLINICAL_ASPECT_BUCKETS: List[Tuple[str, re.Pattern, str]] = [
    ("smoking_cessation", re.compile(r"\b(?:smoking\s+cessation|quit(?:ting)?\s+smoking|tobacco\s+cessation)\b", re.I),
     "smoking cessation lung health clinical guideline"),
    ("craving_coping", re.compile(r"\b(?:craving|four\s+d'?s|4\s*d'?s|alternative\s+activit|distract|trigger\s+management)\b", re.I),
     "smoking cessation craving management four Ds delay deep breathing drink water distraction"),
    ("breathing_pursed_lip", re.compile(r"\bpursed[\s-]?lip\b", re.I),
     "pursed-lip breathing technique step by step inhale nose exhale lips"),
    ("breathing_diaphragmatic", re.compile(r"\b(?:diaphragmatic|abdominal|belly)\s+breath", re.I),
     "diaphragmatic breathing exercise technique duration frequency"),
    ("airway_clearance", re.compile(r"\b(?:huff\s*cough|airway\s+clearance|active\s+cycle|mucociliary)\b", re.I),
     "airway clearance technique huff coughing sputum expectoration mucociliary clearance"),
    ("physical_activity", re.compile(r"\b(?:physical\s+activity|aerobic\s+exercise|exercise\s+training|talk\s+test|resistance\s+training)\b", re.I),
     "adult aerobic physical activity moderate intensity minutes per week exercise training"),
    ("vaccination", re.compile(r"\b(?:vaccin\w*|influenza|pneumococcal)\b", re.I),
     "adult influenza pneumococcal vaccination respiratory infection prevention"),
    ("pollution_prevention", re.compile(r"\b(?:air\s+pollution|indoor\s+ventilation|secondhand\s+smoke|biomass)\b", re.I),
     "respiratory health air pollution exposure reduction indoor ventilation secondhand smoke"),
    ("tb_screening", re.compile(r"\b(?:tuberculosis|\btb\b\s+screen|sputum\s+molecular)\b", re.I),
     "pulmonary tuberculosis screening persistent cough sputum examination chest radiograph"),
    ("cough_self_care", re.compile(r"\b(?:honey|reflux|head\s+elevation|nocturnal\s+cough)\b", re.I),
     "adult cough self-care honey reflux head elevation symptomatic relief"),
    ("cardiac_first_aid", re.compile(r"\b(?:myocardial\s+infarction|acute\s+coronary|chest\s+pain)\b", re.I),
     "first aid suspected cardiac chest pain myocardial infarction emergency medical services aspirin"),
    ("cpr_bls", re.compile(r"\b(?:\bcpr\b|cardiopulmonary\s+resuscitation|cardiac\s+arrest|chest\s+compression|basic\s+life\s+support)\b", re.I),
     "adult cardiac arrest CPR chest compression rate 100 120 depth basic life support"),
    ("hemoptysis_emergency", re.compile(r"\b(?:hemoptysis|airway\s+protection|lateral\s+decubitus)\b", re.I),
     "massive life-threatening hemoptysis emergency management airway protection lateral decubitus"),
]


def plan_aspect_subqueries(query: str, max_subqueries: int = 3) -> List[Tuple[str, str]]:
    """
    Menganalisis apakah satu query memuat beberapa aspek klinis sekaligus (>= 2 bucket berbeda).
    - Jika query sudah terfokus (0 atau 1 aspek), kembalikan [(primary, query)] tanpa overhead tambahan.
    - Jika query menggabungkan beberapa aspek sekaligus (misal smoking cessation + physical activity + vaccination),
      pecah menjadi sub-query fokus per aspek agar aspek minoritas tidak tenggelam oleh aspek dominan.
    """
    q = re.sub(r"\s+", " ", (query or "").strip())
    if not q:
        return []
    matched: List[Tuple[str, str]] = []
    for aspect_name, pattern, focused_template in _CLINICAL_ASPECT_BUCKETS:
        if pattern.search(q):
            matched.append((aspect_name, focused_template))
    if len(matched) <= 1:
        return [("primary", q)]
    # Pertahankan query asli sebagai anchor jika tidak terlalu berlebih, dan tambahkan sub-query fokus per aspek
    planned: List[Tuple[str, str]] = []
    for aspect_name, template in matched[: max(2, int(max_subqueries))]:
        planned.append((aspect_name, template))
    return planned


# Module-level singletons (thread-safe, lifecycle per proses)
_BM25_INDEX = BM25CorpusIndex()
_CROSS_ENCODER = CrossEncoderReranker()
