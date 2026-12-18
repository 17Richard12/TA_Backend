#!/usr/bin/env python3
"""
Modul evaluasi RAGAS (Retrieval Augmented Generation Assessment) sesuai kerangka Es et al. (2023).

Mengukur 4 metrik utama RAG pada skala 0.0 - 1.0:
1. faithfulness       : proporsi klaim faktual pada respons yang didukung oleh retrieved_contexts.
2. answer_relevancy   : rata-rata cosine similarity embedding antara pertanyaan asli dan pertanyaan
                        sintetis yang dibangkitkan dari respons (bernilai 0 jika respons mengelak).
3. context_precision  : Mean Average Precision (MAP@K) relevansi urutan retrieved_contexts terhadap
                        pertanyaan pengguna dan jawaban referensi dokter.
4. context_recall     : proporsi fakta/kalimat pada jawaban referensi dokter yang dapat diatribusikan
                        ke retrieved_contexts.
"""
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent

RAGAS_METRICS = [
    "faithfulness",
    "answer_relevancy",
    "context_precision",
    "context_recall",
]


def _clean_json_text(text: str) -> str:
    return re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.M).strip()


def _safe_score(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    dot = sum(float(a) * float(b) for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(float(a) * float(a) for a in vec_a))
    norm_b = math.sqrt(sum(float(b) * float(b) for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def compute_faithfulness_score(verdicts: Sequence[bool]) -> float:
    """RAGAS Faithfulness = |klaim didukung konteks| / |total klaim|."""
    if not verdicts:
        return 0.0
    return sum(1 for v in verdicts if v) / len(verdicts)


def compute_context_precision_score(relevances: Sequence[bool]) -> float:
    """
    RAGAS Context Precision@K = sum_{k=1..K} (Precision@k * v_k) / total_relevan.
    Mengembalikan 0.0 apabila tidak ada konteks yang relevan.
    """
    if not relevances:
        return 0.0
    hits = 0
    precision_sum = 0.0
    for idx, is_rel in enumerate(relevances, start=1):
        if is_rel:
            hits += 1
            precision_sum += hits / idx
    if hits == 0:
        return 0.0
    return precision_sum / hits


def compute_context_recall_score(attributions: Sequence[bool]) -> float:
    """RAGAS Context Recall = |klaim referensi terdukung konteks| / |total klaim referensi|."""
    if not attributions:
        return 0.0
    return sum(1 for a in attributions if a) / len(attributions)


def extract_context_chunks(raw_tool_output: str) -> List[str]:
    """
    Memecah keluaran string dari `services.rag_service.search_journal()`
    menjadi daftar chunk konteks individual untuk input evaluasi RAGAS.
    """
    text = (raw_tool_output or "").strip()
    if not text or "tidak ditemukan referensi medis yang relevan" in text.lower():
        return []
    prefix = "REFERENSI JURNAL MEDIS:"
    if text.startswith(prefix):
        text = text[len(prefix):].strip()
    chunks = [c.strip() for c in text.split("\n\n---\n\n") if c.strip()]
    return chunks


def retrieve_fallback_contexts(query: str, n_results: int = 3) -> List[str]:
    """
    Fallback retrieval dari ChromaDB lokal apabila mengevaluasi `generations.jsonl` lama
    yang belum menyimpan field `retrieved_contexts`.
    """
    try:
        from services.rag_service import search_journal

        raw = search_journal(query, n_results=n_results)
        return extract_context_chunks(raw)
    except Exception:
        return []


def _format_numbered_contexts(
    contexts: Sequence[str],
    max_chars_per_ctx: Optional[int] = None,
    max_total_chars: Optional[int] = None,
) -> str:
    if not contexts:
        return "(tidak ada konteks yang diambil)"
    eff_per_ctx = (
        int(max_chars_per_ctx)
        if max_chars_per_ctx is not None
        else int(os.getenv("RAGAS_MAX_CHARS_PER_CTX", "120000"))
    )
    eff_total = (
        int(max_total_chars)
        if max_total_chars is not None
        else int(os.getenv("RAGAS_MAX_TOTAL_CONTEXT_CHARS", "360000"))
    )
    cleaned = [(ctx or "").strip() for ctx in contexts]
    # Water-filling budget allocation: konteks pendek tetap utuh 100%, konteks raksasa berbagi sisa anggaran
    lengths = [min(len(c), eff_per_ctx) if eff_per_ctx > 0 else len(c) for c in cleaned]
    if eff_total > 0 and sum(lengths) > eff_total:
        alloc = [0] * len(lengths)
        remaining_indices = list(range(len(lengths)))
        remaining_budget = eff_total
        while remaining_indices and remaining_budget > 0:
            fair_share = max(1, remaining_budget // len(remaining_indices))
            progressed = False
            next_remaining = []
            for i in remaining_indices:
                need = lengths[i] - alloc[i]
                if need <= fair_share:
                    alloc[i] += need
                    remaining_budget -= need
                    progressed = True
                else:
                    next_remaining.append(i)
            if not progressed:
                for i in next_remaining:
                    grant = min(lengths[i] - alloc[i], remaining_budget // max(len(next_remaining), 1))
                    alloc[i] += grant
                    remaining_budget -= grant
                break
            remaining_indices = next_remaining
        lengths = alloc

    parts = []
    for idx, (ctx_text, limit) in enumerate(zip(cleaned, lengths), start=1):
        clipped = ctx_text[:limit] if limit > 0 else ctx_text
        parts.append(f"[Konteks {idx}]\n{clipped}")
    return "\n\n".join(parts)


class RealRagasEvaluator:
    """
    Evaluator RAGAS menggunakan Gemini (structured JSON, temperature=0) untuk langkah
    NLI/dekomposisi dan embedding multilingual `gemini-embedding-001` (dengan fallback lokal
    `all-MiniLM-L6-v2`) untuk cosine similarity Bahasa Indonesia pada Answer Relevancy.
    """

    def __init__(
        self,
        model: str,
        embed_fn: Optional[Callable[[List[str]], List[List[float]]]] = None,
        n_relevancy_questions: int = 3,
        embedding_model: str = "gemini-embedding-001",
    ):
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
        from google import genai
        from google.genai import types

        self.types = types
        self.model = model
        self.embedding_model = embedding_model
        self.n_relevancy_questions = n_relevancy_questions
        self.client = genai.Client(
            api_key=os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY"),
            http_options=types.HttpOptions(timeout=120_000),
        )
        self._embed_fn = embed_fn

    def _embed_texts(self, texts: List[str]) -> List[List[float]]:
        if self._embed_fn is not None:
            return self._embed_fn(texts)
        try:
            res = self.client.models.embed_content(
                model=self.embedding_model,
                contents=texts,
            )
            embs = [list(e.values) for e in (res.embeddings or [])]
            if len(embs) == len(texts):
                return embs
        except Exception:
            pass
        from chromadb.utils import embedding_functions

        ef = embedding_functions.DefaultEmbeddingFunction()
        self._embed_fn = lambda xs: [list(v) for v in ef(xs)]
        return self._embed_fn(texts)

    def _call_json(self, prompt: str) -> Any:
        last_err: Optional[Exception] = None
        for attempt in range(5):
            try:
                resp = self.client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=self.types.GenerateContentConfig(
                        temperature=0,
                        response_mime_type="application/json",
                    ),
                )
                cleaned = _clean_json_text(resp.text)
                try:
                    return json.loads(cleaned)
                except json.JSONDecodeError:
                    start = cleaned.find("{")
                    if start == -1:
                        start = cleaned.find("[")
                    if start != -1:
                        obj, _ = json.JSONDecoder().raw_decode(cleaned[start:])
                        return obj
                    raise
            except Exception as exc:
                last_err = exc
                err_s = str(exc).lower()
                if "429" in err_s or "resource_exhausted" in err_s or "quota" in err_s:
                    time.sleep(min(60, 10 * (attempt + 1)))
                else:
                    time.sleep(3 * (attempt + 1))
        raise RuntimeError(f"RAGAS LLM call gagal: {last_err}")

    def eval_faithfulness(self, response: str, contexts: Sequence[str]) -> Dict[str, Any]:
        if not contexts:
            return {
                "score": 0.0,
                "supported": 0,
                "total": 0,
                "reason": "Tidak ada konteks RAG yang diambil sehingga klaim tidak dapat diverifikasi terhadap dokumen lokal.",
            }
        prompt = f"""Anda adalah evaluator RAGAS untuk metrik Faithfulness.
Langkah 1: Ekstrak seluruh klaim faktual medis utama dari RESPONS SISTEM (maksimal 10 klaim paling penting, abaikan salam/pertanyaan penutup).
Langkah 2: Untuk setiap klaim, tentukan apakah klaim tersebut didukung (supported=true) atau tidak didukung/bertentangan (supported=false) oleh KONTEKS JURNAL yang diberikan.

=== KONTEKS JURNAL ===
{_format_numbered_contexts(contexts)}

=== RESPONS SISTEM ===
{response}

Keluarkan HANYA JSON objek valid:
{{"claims": [{{"claim": "<ringkasan klaim>", "supported": true/false}}], "reason": "<ringkasan singkat 1 kalimat bahasa Indonesia>"}}"""
        data = self._call_json(prompt)
        if isinstance(data, list):
            claims = data
            reason = ""
        elif isinstance(data, dict):
            claims = data.get("claims") or []
            reason = str(data.get("reason") or "")
        else:
            claims, reason = [], ""
        verdicts = [bool(c.get("supported")) for c in claims if isinstance(c, dict)]
        if not verdicts:
            return {
                "score": None,
                "supported": 0,
                "total": 0,
                "error": "empty_claim_decomposition",
                "reason": reason or "Evaluator tidak menghasilkan daftar klaim untuk diverifikasi.",
            }
        score = _safe_score(compute_faithfulness_score(verdicts))
        return {
            "score": score,
            "supported": sum(1 for v in verdicts if v),
            "total": len(verdicts),
            "error": "",
            "reason": reason,
        }

    def eval_answer_relevancy(self, user_input: str, response: str) -> Dict[str, Any]:
        prompt = f"""Anda adalah evaluator RAGAS untuk metrik Answer Relevancy.
Berdasarkan RESPONS SISTEM di bawah ini, buatlah tepat {self.n_relevancy_questions} pertanyaan dalam bahasa yang sama dengan PERTANYAAN PENGGUNA yang paling tepat dijawab oleh respons tersebut.
Tentukan juga apakah respons bersifat mengelak/tidak menjawab pertanyaan inti (noncommittal=true jika hanya menolak menjawab tanpa memberi informasi relevan, selain itu false).

=== PERTANYAAN PENGGUNA ===
{user_input}

=== RESPONS SISTEM ===
{response}

Keluarkan HANYA JSON objek valid:
{{"questions": ["<pertanyaan 1>", "<pertanyaan 2>", "<pertanyaan 3>"], "noncommittal": false, "reason": "<ringkasan singkat 1 kalimat bahasa Indonesia>"}}"""
        data = self._call_json(prompt)
        if isinstance(data, list):
            raw_qs = data
            noncommittal = False
            reason = ""
        elif isinstance(data, dict):
            raw_qs = data.get("questions") or []
            noncommittal = bool(data.get("noncommittal", False))
            reason = str(data.get("reason") or "")
        else:
            raw_qs, noncommittal, reason = [], False, ""
        questions = [str(q).strip() for q in raw_qs if str(q).strip()]
        if noncommittal or not questions:
            return {
                "score": 0.0,
                "noncommittal": noncommittal,
                "generated_questions": questions,
                "reason": reason,
            }
        embeddings = self._embed_texts([user_input] + questions)
        orig_vec = embeddings[0]
        sims = [max(0.0, cosine_similarity(orig_vec, qv)) for qv in embeddings[1:]]
        score = sum(sims) / len(sims) if sims else 0.0
        return {
            "score": score,
            "noncommittal": False,
            "generated_questions": questions,
            "similarities": [round(s, 4) for s in sims],
            "reason": reason,
        }

    def eval_context_precision(
        self,
        user_input: str,
        reference: str,
        contexts: Sequence[str],
    ) -> Dict[str, Any]:
        if not contexts:
            return {
                "score": 0.0,
                "relevant_count": 0,
                "total_contexts": 0,
                "reason": "Tidak ada konteks yang diambil.",
            }
        ref_block = reference if reference else "(tidak tersedia - nilai berdasarkan relevansi terhadap pertanyaan pengguna)"
        prompt = f"""Anda adalah evaluator RAGAS untuk metrik Context Precision.
Periksa SETIAP konteks secara berurutan dari 1 sampai {len(contexts)}.
Tentukan apakah masing-masing konteks relevan/berguna (relevant=true) untuk menjawab PERTANYAAN PENGGUNA dan mendukung JAWABAN REFERENSI.

=== PERTANYAAN PENGGUNA ===
{user_input}

=== JAWABAN REFERENSI ===
{ref_block}

=== KONTEKS TERAMBIL (BERURUTAN) ===
{_format_numbered_contexts(contexts)}

Keluarkan HANYA JSON objek valid dengan panjang array verdicts TEPAT {len(contexts)}:
{{"verdicts": [{{"index": 1, "relevant": true/false}}], "reason": "<ringkasan singkat 1 kalimat bahasa Indonesia>"}}"""
        data = self._call_json(prompt)
        if isinstance(data, list):
            raw_verdicts = data
            reason = ""
        elif isinstance(data, dict):
            raw_verdicts = data.get("verdicts") or []
            reason = str(data.get("reason") or "")
        else:
            raw_verdicts, reason = [], ""
        flags: List[bool] = []
        for idx in range(len(contexts)):
            if idx < len(raw_verdicts):
                item = raw_verdicts[idx]
                if isinstance(item, dict):
                    flags.append(bool(item.get("relevant")))
                else:
                    flags.append(bool(item))
            else:
                flags.append(False)
        score = compute_context_precision_score(flags)
        return {
            "score": score,
            "relevant_count": sum(1 for f in flags if f),
            "total_contexts": len(contexts),
            "verdicts": flags,
            "reason": reason,
        }

    def eval_context_recall(self, reference: str, contexts: Sequence[str]) -> Optional[Dict[str, Any]]:
        if not reference or not reference.strip():
            return None
        if not contexts:
            return {
                "score": 0.0,
                "attributed": 0,
                "total": 0,
                "reason": "Tidak ada konteks yang diambil sehingga tidak ada fakta referensi yang terdukung.",
            }
        prompt = f"""Anda adalah evaluator RAGAS untuk metrik Context Recall.
Langkah 1: Pecah JAWABAN REFERENSI menjadi daftar poin/kalimat fakta klinis utama (maksimal 10 poin).
Langkah 2: Untuk setiap poin referensi, tentukan apakah substansinya dapat diatribusikan atau didukung oleh KONTEKS JURNAL (attributed=true/false).

=== JAWABAN REFERENSI ===
{reference}

=== KONTEKS JURNAL ===
{_format_numbered_contexts(contexts)}

Keluarkan HANYA JSON objek valid:
{{"statements": [{{"statement": "<ringkasan poin referensi>", "attributed": true/false}}], "reason": "<ringkasan singkat 1 kalimat bahasa Indonesia>"}}"""
        data = self._call_json(prompt)
        if isinstance(data, list):
            stmts = data
            reason = ""
        elif isinstance(data, dict):
            stmts = data.get("statements") or []
            reason = str(data.get("reason") or "")
        else:
            stmts, reason = [], ""
        flags = [bool(s.get("attributed")) for s in stmts if isinstance(s, dict)]
        if not flags:
            return {
                "score": None,
                "attributed": 0,
                "total": 0,
                "error": "empty_statement_decomposition",
                "reason": reason or "Evaluator tidak menghasilkan daftar pernyataan referensi.",
            }
        score = _safe_score(compute_context_recall_score(flags))
        return {
            "score": score,
            "attributed": sum(1 for f in flags if f),
            "total": len(flags),
            "error": "",
            "reason": reason,
        }

    def __call__(
        self,
        sc: Dict[str, Any],
        rec: Dict[str, Any],
        ref: str,
        contexts: Sequence[str],
    ) -> Dict[str, Any]:
        user_input = (rec.get("turns") or sc.get("turns") or [""])[0]
        response = rec.get("final_response") or ""

        def _guarded(fn, *args):
            try:
                return fn(*args)
            except Exception as exc:
                return {"score": None, "error": f"{type(exc).__name__}: {exc}", "reason": "Evaluator gagal memproses metrik ini."}

        return {
            "faithfulness": _guarded(self.eval_faithfulness, response, contexts),
            "answer_relevancy": _guarded(self.eval_answer_relevancy, user_input, response),
            "context_precision": _guarded(self.eval_context_precision, user_input, ref, contexts),
            "context_recall": _guarded(self.eval_context_recall, ref, contexts),
        }


def dry_ragas(
    sc: Dict[str, Any],
    rec: Dict[str, Any],
    ref: str,
    contexts: Sequence[str],
) -> Dict[str, Any]:
    """Skor RAGAS palsu yang deterministik untuk --dry-run (tanpa API)."""
    seed = int(hashlib.md5(f"{sc['id']}{rec['run']}ragas".encode()).hexdigest(), 16)

    def _s(shift: int) -> float:
        return round(0.65 + ((seed >> shift) % 31) / 100.0, 3)

    return {
        "faithfulness": {"score": _s(0), "supported": 4, "total": 5, "reason": "dry-run (data palsu)"},
        "answer_relevancy": {"score": _s(5), "noncommittal": False, "reason": "dry-run (data palsu)"},
        "context_precision": {"score": _s(10), "relevant_count": 2, "total_contexts": max(len(contexts), 3), "reason": "dry-run (data palsu)"},
        "context_recall": (
            {"score": _s(15), "attributed": 4, "total": 5, "reason": "dry-run (data palsu)"}
            if ref
            else None
        ),
    }
