import concurrent.futures
import contextlib
import contextvars
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse

import chromadb
from PyPDF2 import PdfReader
from chromadb.utils import embedding_functions

from services.hybrid_retrieval import (
    _BM25_INDEX,
    _CROSS_ENCODER,
    is_duplicate_query,
    jaccard_token_similarity,
    plan_aspect_subqueries,
    reciprocal_rank_fusion,
    select_candidates_with_coverage,
    tokenize_medical_text,
)

logger = logging.getLogger(__name__)

# Base directory of TA_Backend so paths work regardless of current working directory
_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_DATA_DIR = os.path.join(_BACKEND_DIR, "data")
_DEFAULT_VECTOR_DB_DIR = os.path.join(_DEFAULT_DATA_DIR, "vector_db")
_DEFAULT_MANIFEST_PATH = os.path.join(_DEFAULT_DATA_DIR, "source_metadata.json")

# Default Embedding dari Chroma (all-MiniLM-L6-v2, max_seq_length = 256 tokens)
default_ef = embedding_functions.DefaultEmbeddingFunction()
EMBEDDING_MAX_TOKENS = 256

# Inisialisasi Vector DB (Chroma) secara lokal
chroma_client = chromadb.PersistentClient(path=_DEFAULT_VECTOR_DB_DIR)

# Buat atau ambil koleksi jurnal menggunakan model embedding lokal (default distance metric: L2)
collection = chroma_client.get_or_create_collection(
    name="medical_journals",
    embedding_function=default_ef,
)

# Regex ekstraksi DOI & URL
_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[A-Za-z0-9._;()/:+\-]+)")
_HTTP_URL_RE = re.compile(r"(https?://[^\s<>\"'\)\]]+)")
_SPACED_DOI_RE = re.compile(r"(10\.\d{4,9}/\S+\.)\s+(\d{2,5})\b")
_GLUED_DOI_SUFFIX_RE = re.compile(
    r"(?:Copyright|AHA/ASA|Airway|Cigarette|Vascular|Published|Available|Received|Accepted|"
    r"Internet|Introduction|Dysregulated|Smoking).*$",
    re.IGNORECASE,
)
_TRAILING_ISSN_RE = re.compile(r"\.ISSN$", re.IGNORECASE)
_FIG_SUPP_DOI_RE = re.compile(r"\.(?:g|t|s)\d{2,4}$", re.IGNORECASE)

# Verified fallback citations (selalu diprioritaskan setelah manifest berbasis SHA-256,
# dan TIDAK digunakan apabila checksum dokumen di manifest berubah)
KNOWN_SOURCE_CITATIONS: Dict[str, Dict[str, str]] = {
    "23.pdf": {
        "title": "Classification of Cough as a Symptom in Adults and Management Algorithms: CHEST Guideline and Expert Panel Report",
        "doi": "10.1016/j.chest.2017.10.016",
        "url": "https://doi.org/10.1016/j.chest.2017.10.016",
        "source_type": "clinical_guideline",
    },
    "24.pdf": {
        "title": "Revised Korean Cough Guidelines, 2020: Recommendations and Summary Statements",
        "doi": "10.4046/trd.2021.0038",
        "url": "https://doi.org/10.4046/trd.2021.0038",
        "source_type": "clinical_guideline",
    },
    "36.pdf": {
        "title": "Long-Term Oxygen Therapy for Patients With Chronic Obstructive Pulmonary Disease (COPD): An Evidence-Based Analysis",
        "doi": "",
        "url": "https://www.hqontario.ca/en/mas/tech/pdfs/2012/rev_LTOT_March.pdf",
        "source_type": "systematic_review",
    },
    "37.pdf": {
        "title": "Pulmonary Rehabilitation for Patients With Chronic Pulmonary Disease (COPD): An Evidence-Based Analysis",
        "doi": "",
        "url": "https://www.hqontario.ca/en/mas/mas_ohtas_mn.html",
        "source_type": "systematic_review",
    },
    "38.pdf": {
        "title": "Noninvasive Positive Pressure Ventilation for Chronic Respiratory Failure Patients With Stable Chronic Obstructive Pulmonary Disease (COPD)",
        "doi": "",
        "url": "https://www.hqontario.ca/en/mas/mas_ohtas_mn.html",
        "source_type": "systematic_review",
    },
    "39.pdf": {
        "title": "Smoking Cessation for Patients With Chronic Obstructive Pulmonary Disease (COPD): An Evidence-Based Analysis",
        "doi": "",
        "url": "https://www.hqontario.ca/en/mas/mas_ohtas_mn.html",
        "source_type": "systematic_review",
    },
    "40.pdf": {
        "title": "Pulmonary Rehabilitation for Adults with Chronic Respiratory Disease: An Official American Thoracic Society Clinical Practice Guideline",
        "doi": "10.1164/rccm.202306-1066ST",
        "url": "https://doi.org/10.1164/rccm.202306-1066ST",
        "source_type": "clinical_guideline",
    },
    "47.pdf": {
        "title": "Chronic Dyspnea: Diagnosis and Evaluation (American Family Physician, Vol. 101, No. 9, May 2020)",
        "doi": "",
        "url": "https://www.aafp.org/afp",
        "source_type": "clinical_review",
    },
    "53.pdf": {
        "title": "Hemoptysis: Evaluation and Management (American Family Physician, Vol. 105, No. 2, February 2022)",
        "doi": "",
        "url": "https://www.aafp.org/afp",
        "source_type": "clinical_review",
    },
    "55.pdf": {
        "title": "Coexisting Bronchogenic Carcinoma and Pulmonary Tuberculosis in the Same Lobe: Radiologic Findings and Clinical Significance",
        "doi": "10.3348/kjr.2001.2.3.138",
        "url": "https://doi.org/10.3348/kjr.2001.2.3.138",
        "source_type": "original_research",
    },
    "58.pdf": {
        "title": "Smoking is associated with higher risk of contracting bacterial infection and pneumonia, intensive care unit admission and death",
        "doi": "10.1371/journal.pone.0302505",
        "url": "https://doi.org/10.1371/journal.pone.0302505",
        "source_type": "original_research",
    },
    "59.pdf": {
        "title": "Cigarette Smoking and Invasive Pneumococcal Disease",
        "doi": "10.1056/NEJM200003093421002",
        "url": "https://doi.org/10.1056/NEJM200003093421002",
        "source_type": "original_research",
    },
    "68.pdf": {
        "title": "European Resuscitation Council Guidelines 2025: First Aid",
        "doi": "10.1016/j.resuscitation.2025.110752",
        "url": "https://doi.org/10.1016/j.resuscitation.2025.110752",
        "source_type": "clinical_guideline",
    },
    "79.pdf": {
        "title": "European Resuscitation Council Guidelines 2025: Adult Basic Life Support",
        "doi": "10.1016/j.resuscitation.2025.110771",
        "url": "https://doi.org/10.1016/j.resuscitation.2025.110771",
        "source_type": "clinical_guideline",
    },
}

_ALLOWED_UNICODE_TYPOGRAPHY = set("–—‘’“”•·±×÷≤≥≠≈°µαβγδ™©®‑（），。：；")

# Parameter chunking (default: full_text per dokumen PDF; paragraph tetap didukung untuk kompatibilitas)
MIN_CHUNK_CHARS = 50
MIN_PARAGRAPH_CHARS = 80
MAX_PARAGRAPH_CHARS = 1200
_VALID_CHUNK_STRATEGIES = {"full_text", "paragraph"}
DEFAULT_CHUNK_STRATEGY = "full_text"
_CHROMA_WRITE_BATCH_SIZE = 250

_BULLET_START_RE = re.compile(
    r"^(?:[\u2022\u25aa\u25cf\u0178\u00b7\*\u2013\u2014]|-\s+)\s*"
)
_SENTENCE_END_RE = re.compile(
    r"(?:[\.\?\!][\"'”’\)\]]*|\.\s*\d+(?:[\-–,]\d+)*)\s*$"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[\.\?\!])\s+(?=[A-Z0-9\"'“\(])")
_CHUNK_ID_PAGE_PARA_RE = re.compile(r"_page_(\d+)(?:_para_(\d+))?$")
_REF_ENTRY_RE = re.compile(
    r"(?:^\s*\d+[\.\s]+[A-Z][a-z]+\s+[A-Z]{1,3}[,\.]|\bet\s+al\.\s*[^.]{0,120}\b(?:19|20)\d{2}\b)",
    re.IGNORECASE,
)
# Entri daftar pustaka bernomor/tak-bernomor tunggal (kombinasi nama penulis + inisial + metadata publikasi)
_SINGLE_BIB_START_RE = re.compile(
    r"^\s*(?:\d{1,4}[\.\)]\s+)?[A-Z][A-Za-z'’\-]{1,24}(?:\s+(?:van|von|de|del|di|le|la|da)\s+[A-Z][A-Za-z'’\-]{1,24})?\s+[A-Z]{1,3}(?:,\s*[A-Z][A-Za-z'’\-]{1,24}\s+[A-Z]{1,3}|,\s*et\s+al\.|\.)",
)
_BIB_META_SIGNAL_RE = re.compile(
    r"(?:\bet\s+al\.|\b(?:19|20)\d{2}\s*[;:]\s*\d+|\((?:19|20)\d{2}\)\s*\d+\s*:\s*\d+|"
    r"\b(?:19|20)\d{2}\s*[,;.]\s*\d+\s*\(\d+\)|\bdoi\s*:\s*10\.|https?://(?:doi\.org|pubmed\.ncbi\.nlm\.nih\.gov)|"
    r"\b\d{1,5}\s*[–\-]\s*\d{1,5}\s*\.?$)",
    re.IGNORECASE,
)
_CLINICAL_PROSE_VERB_RE = re.compile(
    r"\b(?:should|recommend(?:s|ed)?|inhale|exhale|breathe|compress|avoid|call\s+(?:ems|119|911|emergency)|"
    r"patients?\s+(?:with|who|should|may)|is\s+associated\s+with|we\s+(?:found|suggest|recommend)|"
    r"helps?\s+(?:to|you|reduce|clear)|delay\b|distract\b|drink\s+(?:plenty|water)|first\s+aid\s+provider)\b",
    re.IGNORECASE,
)
_FOREST_PLOT_NOISE_RE = re.compile(
    r"(?:favours\s*\[|std\.\s*mean\s+difference|iv,\s*random,\s*95%\s*ci|total\s+\d+\s+\d+\s+\d+)",
    re.IGNORECASE,
)
_AUTHOR_INITIAL_RE = re.compile(r"\b[A-Z][a-z]{2,}\s+[A-Z]{1,3}(?:,|\.)")
_BOILERPLATE_RE = re.compile(
    r"(?:all\s+rights\s+reserved|downloaded\s+from|creative\s+commons|terms\s+of\s+use|"
    r"copyright\s*[©\(]|correspondence\s+to:|authors['’]?\s*affiliations|"
    r"received\s+\d+\s+[a-z]+\s+\d{4}|accepted\s+\d+\s+[a-z]+\s+\d{4}|"
    r"conflict(?:s)?\s+of\s+interest|competing\s+interests|reprints\s+and\s+permissions|"
    r"available\s+online\s+at|table\s+of\s+contents|objective\s+of\s+analys|"
    r"\{published\s+data\s+only\}|\{unpublished\s+data\s+only\}|"
    r"^\s*references\b|\breferences\s+1[\.\s])",
    re.IGNORECASE,
)
_PAGE_FOOTER_LINE_RE = re.compile(
    r"^(?:©\s*NICE\b.*|COPYRIGHT\s+MATERIAL.*|All\s+rights\s+reserved.*|Downloaded\s+from\s+http.*)$",
    re.IGNORECASE,
)
_DOT_OR_UNDERLINE_RE = re.compile(r"(?:\.{4,}|_{5,})")
_DEGREE_ROSTER_RE = re.compile(r"\b(?:M\.?D\.?|Ph\.?D\.?|B\.?H\.?S\.?C\.?|M\.?P\.?H\.?|M\.?Sc\.?|F\.?R\.?C\.?P\.?)\b")
_SEARCH_STRATEGY_RE = re.compile(r"(?:\b\d+\.(?:MW|TI|AB|TW|SH)\b|\bexp\s+[a-z]+/)", re.IGNORECASE)
_YEAR_VOL_RE = re.compile(r"\b(?:19|20)\d{2}\s*;\s*\d+")
_QUERY_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")
_QUERY_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were",
    "have", "has", "had", "not", "but", "can", "may", "also", "such", "more",
    "yang", "dan", "atau", "dengan", "untuk", "pada", "dari", "dalam", "tidak",
    "apa", "cara", "saya", "anda", "bisa", "dapat",
}
_CLINICAL_INSTRUCTION_RE = re.compile(
    r"\b(?:pursed[\s-]?lip|diaphragmatic\s+breath|huff\s*cough|active\s+cycle|"
    r"airway\s+clearance|four\s+d'?s|4\s*d'?s|delay\b.*\bdeep\s+breath|"
    r"drink\s+water|distract|craving|first\s+aid|chest\s+compression|"
    r"cardiopulmonary\s+resuscitation|\bcpr\b|defibrillat|recovery\s+position|"
    r"lateral\s+decubitus|hemoptysis|acute\s+coronary|myocardial\s+infarction|"
    r"spirometry|sputum|tuberculosis|head\s+elevation|honey\b|talk\s+test|"
    r"aerobic\s+exercise|resistance\s+training|mucociliary)\b",
    re.IGNORECASE,
)

# =====================================================================
# Configurable Retrieval Settings (Env-driven, zero code edits needed)
# =====================================================================
_VALID_RETRIEVAL_MODES = {"vector", "bm25", "hybrid"}


def _parse_bool_env(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class RetrievalConfig:
    top_k: int = 3
    fetch_multiplier: int = 8
    min_candidates: int = 25
    max_distance: float = 1.6
    semantic_weight: float = 0.65
    keyword_weight: float = 0.35
    prose_bonus: float = 0.0
    near_dup_threshold: float = 0.85
    retrieval_mode: str = "hybrid"
    vector_candidates: int = 40
    bm25_candidates: int = 40
    rrf_k: int = 10
    cross_encoder_enabled: bool = False
    cross_encoder_model: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    rerank_candidates: int = 20
    coverage_selection: bool = False
    mmr_lambda: float = 0.75
    query_planning_enabled: bool = False
    dedup_queries: bool = True
    neighbor_window: int = 0
    max_parent_chars: int = 2400
    max_doc_chars: int = 120000
    debug: bool = False


def _parse_int_env(name: str, default: int, min_val: int = 1) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"Konfigurasi {name} tidak valid: {raw!r}") from exc
    if val < min_val:
        raise ValueError(f"Konfigurasi {name} harus >= {min_val}, diterima: {val}")
    return val


def _parse_float_env(name: str, default: float, min_val: float = 0.0, allow_zero: bool = True) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError as exc:
        raise ValueError(f"Konfigurasi {name} tidak valid: {raw!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"Konfigurasi {name} harus finite, diterima: {val}")
    if allow_zero:
        if val < min_val:
            raise ValueError(f"Konfigurasi {name} harus >= {min_val}, diterima: {val}")
    else:
        if val <= min_val:
            raise ValueError(f"Konfigurasi {name} harus > {min_val}, diterima: {val}")
    return val


def validate_retrieval_config(cfg: RetrievalConfig) -> RetrievalConfig:
    if cfg.top_k < 1:
        raise ValueError(f"top_k harus >= 1, diterima: {cfg.top_k}")
    if cfg.fetch_multiplier < 1:
        raise ValueError(f"fetch_multiplier harus >= 1, diterima: {cfg.fetch_multiplier}")
    if cfg.min_candidates < 1:
        raise ValueError(f"min_candidates harus >= 1, diterima: {cfg.min_candidates}")
    if not math.isfinite(cfg.max_distance) or cfg.max_distance <= 0:
        raise ValueError(f"max_distance harus > 0 dan finite, diterima: {cfg.max_distance}")
    if not math.isfinite(cfg.semantic_weight) or cfg.semantic_weight < 0:
        raise ValueError(f"semantic_weight harus >= 0, diterima: {cfg.semantic_weight}")
    if not math.isfinite(cfg.keyword_weight) or cfg.keyword_weight < 0:
        raise ValueError(f"keyword_weight harus >= 0, diterima: {cfg.keyword_weight}")
    if cfg.semantic_weight + cfg.keyword_weight <= 0:
        raise ValueError("Jumlah semantic_weight + keyword_weight harus > 0")
    if not math.isfinite(cfg.prose_bonus) or cfg.prose_bonus < 0:
        raise ValueError(f"prose_bonus harus >= 0, diterima: {cfg.prose_bonus}")
    if not math.isfinite(cfg.near_dup_threshold) or not (0.0 < cfg.near_dup_threshold <= 1.0):
        raise ValueError(f"near_dup_threshold harus dalam (0, 1], diterima: {cfg.near_dup_threshold}")
    if str(cfg.retrieval_mode).lower() not in _VALID_RETRIEVAL_MODES:
        raise ValueError(f"retrieval_mode harus salah satu dari {_VALID_RETRIEVAL_MODES}, diterima: {cfg.retrieval_mode!r}")
    if cfg.vector_candidates < 1:
        raise ValueError(f"vector_candidates harus >= 1, diterima: {cfg.vector_candidates}")
    if cfg.bm25_candidates < 1:
        raise ValueError(f"bm25_candidates harus >= 1, diterima: {cfg.bm25_candidates}")
    if cfg.rrf_k < 1:
        raise ValueError(f"rrf_k harus >= 1, diterima: {cfg.rrf_k}")
    if cfg.rerank_candidates < 1:
        raise ValueError(f"rerank_candidates harus >= 1, diterima: {cfg.rerank_candidates}")
    if not math.isfinite(cfg.mmr_lambda) or not (0.0 <= cfg.mmr_lambda <= 1.0):
        raise ValueError(f"mmr_lambda harus dalam [0, 1], diterima: {cfg.mmr_lambda}")
    if cfg.neighbor_window < 0:
        raise ValueError(f"neighbor_window harus >= 0, diterima: {cfg.neighbor_window}")
    if cfg.max_parent_chars < 200:
        raise ValueError(f"max_parent_chars harus >= 200, diterima: {cfg.max_parent_chars}")
    if cfg.max_doc_chars < 0:
        raise ValueError(f"max_doc_chars harus >= 0, diterima: {cfg.max_doc_chars}")
    return cfg


def get_retrieval_config(strict: bool = False) -> RetrievalConfig:
    try:
        mode = str(os.getenv("RAG_RETRIEVAL_MODE", "hybrid")).strip().lower() or "hybrid"
        ce_model = str(
            os.getenv("RAG_CROSS_ENCODER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")
        ).strip() or "cross-encoder/ms-marco-MiniLM-L-6-v2"
        cfg = RetrievalConfig(
            top_k=_parse_int_env("RAG_TOP_K", 3, min_val=1),
            fetch_multiplier=_parse_int_env("RAG_FETCH_MULTIPLIER", 8, min_val=1),
            min_candidates=_parse_int_env("RAG_MIN_CANDIDATES", 25, min_val=1),
            max_distance=_parse_float_env("RAG_MAX_DISTANCE", 1.6, min_val=0.0, allow_zero=False),
            semantic_weight=_parse_float_env("RAG_SEMANTIC_WEIGHT", 0.65, min_val=0.0, allow_zero=True),
            keyword_weight=_parse_float_env("RAG_KEYWORD_WEIGHT", 0.35, min_val=0.0, allow_zero=True),
            prose_bonus=_parse_float_env("RAG_PROSE_BONUS", 0.0, min_val=0.0, allow_zero=True),
            near_dup_threshold=_parse_float_env("RAG_NEAR_DUP_THRESHOLD", 0.85, min_val=0.0, allow_zero=False),
            retrieval_mode=mode,
            vector_candidates=_parse_int_env("RAG_VECTOR_CANDIDATES", 40, min_val=1),
            bm25_candidates=_parse_int_env("RAG_BM25_CANDIDATES", 40, min_val=1),
            rrf_k=_parse_int_env("RAG_RRF_K", 10, min_val=1),
            cross_encoder_enabled=_parse_bool_env("RAG_CROSS_ENCODER_ENABLED", False),
            cross_encoder_model=ce_model,
            rerank_candidates=_parse_int_env("RAG_RERANK_CANDIDATES", 20, min_val=1),
            coverage_selection=_parse_bool_env("RAG_COVERAGE_SELECTION", False),
            mmr_lambda=_parse_float_env("RAG_MMR_LAMBDA", 0.75, min_val=0.0, allow_zero=True),
            query_planning_enabled=_parse_bool_env("RAG_QUERY_PLANNING_ENABLED", False),
            dedup_queries=_parse_bool_env("RAG_DEDUP_QUERIES", True),
            neighbor_window=_parse_int_env("RAG_NEIGHBOR_WINDOW", 0, min_val=0),
            max_parent_chars=_parse_int_env("RAG_MAX_PARENT_CHARS", 2400, min_val=200),
            max_doc_chars=_parse_int_env("RAG_MAX_DOC_CHARS", 120000, min_val=0),
            debug=_parse_bool_env("RAG_DEBUG", False),
        )
        return validate_retrieval_config(cfg)
    except ValueError as err:
        if strict:
            raise
        logger.warning("[RAG] Konfigurasi env tidak valid (%s); menggunakan default aman.", err)
        return RetrievalConfig()


# =====================================================================
# Request-Scoped Retrieval Trace (Concurrency-Safe via contextvars)
# =====================================================================
_RETRIEVAL_TRACE_CTX: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "rag_retrieval_trace_ctx", default=None
)


@contextlib.contextmanager
def retrieval_trace_scope(request_id: Optional[str] = None, agent_name: str = "") -> Iterator[Dict[str, Any]]:
    """
    Scope request-terisolasi (aman untuk concurrent async tasks & threads) untuk merekam
    seluruh trace pemanggilan tool RAG lintas multi-query dan multi-agent.
    """
    state: Dict[str, Any] = {
        "request_id": request_id or uuid.uuid4().hex[:16],
        "agent_name": agent_name,
        "entries": [],
        "_lock": threading.Lock(),
    }
    token = _RETRIEVAL_TRACE_CTX.set(state)
    try:
        yield state
    finally:
        _RETRIEVAL_TRACE_CTX.reset(token)


def set_current_agent_name(agent_name: str) -> None:
    state = _RETRIEVAL_TRACE_CTX.get()
    if state is not None:
        state["agent_name"] = str(agent_name or "")


def get_current_retrieval_trace() -> List[Dict[str, Any]]:
    state = _RETRIEVAL_TRACE_CTX.get()
    if state is None:
        return []
    return list(state.get("entries") or [])


def _normalize_dedup_text(text: str) -> str:
    return re.sub(r"\W+", " ", (text or "").lower()).strip()


def aggregate_retrieval_contexts(trace_entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Mengagregasi seluruh konteks dari beberapa tool call dan beberapa agent secara deterministik:
    - Memisahkan raw_retrieved_contexts (seluruh chunk sesuai urutan panggilan)
      dan deduplicated_contexts (urutan pertama tetap terjaga, bebas duplikasi lintas query/agent).
    """
    raw_contexts: List[str] = []
    deduplicated_contexts: List[str] = []
    rag_queries: List[str] = []
    seen_ids = set()
    seen_norm = set()
    total_latency_ms = 0.0

    for entry in trace_entries:
        q = str(entry.get("query") or "").strip()
        if q:
            rag_queries.append(q)
        total_latency_ms += float(entry.get("latency_ms") or 0.0)
        for ch in entry.get("chunks") or []:
            formatted = ch.get("formatted_context") or ch.get("document") or ""
            if not formatted:
                continue
            raw_contexts.append(formatted)
            cid = ch.get("chunk_id") or ""
            norm_key = _normalize_dedup_text(ch.get("document") or formatted)[:200]
            if (cid and cid in seen_ids) or (norm_key and norm_key in seen_norm):
                continue
            if cid:
                seen_ids.add(cid)
            if norm_key:
                seen_norm.add(norm_key)
            deduplicated_contexts.append(formatted)

    return {
        "raw_retrieved_contexts": raw_contexts,
        "deduplicated_contexts": deduplicated_contexts,
        "rag_queries": rag_queries,
        "tool_call_count": len(trace_entries),
        "total_retrieval_latency_ms": round(total_latency_ms, 2),
    }


# =====================================================================
# Metadata, Checksum (SHA-256) & DOI/URL Sanitization (P0)
# =====================================================================
def compute_file_sha256(filepath: str) -> str:
    h = hashlib.sha256()
    with open(filepath, "rb") as f:
        for block in iter(lambda: f.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def load_source_metadata_manifest(manifest_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    path = manifest_path or _DEFAULT_MANIFEST_PATH
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.warning("[RAG] Gagal membaca source_metadata.json (%s): %s", path, exc)
        return {}


def sanitize_doi(raw_doi: str) -> str:
    """
    Membersihkan dan memvalidasi DOI artikel utama:
    - Menolak DOI level jurnal berbasis (ISSN).
    - Menolak DOI gambar/tabel/supplementary material (.g001, .t001, .s001).
    - Menghapus teks penerbit yang menempel (Copyright, AHA/ASA, Vascular, Airway, dll.).
    - Menolak prefix jurnal terpotong tanpa kode artikel (misal '10.2147/COPD').
    """
    d = (raw_doi or "").replace("\xa0", " ").replace("/uni00A0", " ").strip()
    if not d:
        return ""
    d = _GLUED_DOI_SUFFIX_RE.sub("", d)
    d = _TRAILING_ISSN_RE.sub("", d)
    d = d.rstrip(".,;)/:'\"")
    if not d:
        return ""
    if "(ISSN)" in d.upper():
        return ""
    if _FIG_SUPP_DOI_RE.search(d):
        return ""
    if not re.match(r"^10\.\d{4,9}/\S+$", d):
        return ""
    suffix = d.split("/", 1)[1]
    if len(suffix) < 5 or suffix.isalpha():
        return ""
    return d


def sanitize_url(raw_url: str) -> str:
    u = (raw_url or "").strip().rstrip(".,;)/")
    if not u:
        return ""
    parsed = urlparse(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    # Larang tautan pencarian PubMed generik sebagai tautan artikel
    if "pubmed.ncbi.nlm.nih.gov" in parsed.netloc.lower() and "term=" in (parsed.query or "").lower():
        return ""
    return u


def _clean_pdf_title(raw_title: str) -> str:
    t = (raw_title or "").replace("\xa0", " ").replace("/uni00A0", " ").strip()
    if not t:
        return ""
    low = t.lower()
    if low.startswith(("microsoft word", "untitled")) or low.endswith((".indd", ".pdf")):
        return ""
    if re.match(r"^[a-z0-9._-]+\s+\d+\.\.\d+$", t, re.IGNORECASE):
        return ""
    return t


def _extract_front_page_doi(text: str, pdf_metadata: Optional[dict] = None) -> str:
    # 1. Prioritaskan field metadata eksplisit DOI artikel dari PDF
    if pdf_metadata:
        for key in ("/WPS-ARTICLEDOI", "/DOI", "/doi", "/Prism:doi", "/prism:doi"):
            val = pdf_metadata.get(key)
            if val:
                cleaned = sanitize_doi(str(val))
                if cleaned:
                    return cleaned

    # 2. Ekstrak dari teks halaman awal saja (JANGAN halaman daftar pustaka)
    front = (text or "").replace("\xa0", " ").replace("/uni00A0", " ")
    # Potong sebelum bagian References apabila muncul di halaman awal
    ref_cut = re.search(r"\b(?:REFERENCES|References)\s*\n", front)
    if ref_cut:
        front = front[: ref_cut.start()]
    front = _SPACED_DOI_RE.sub(r"\1\2", front)

    candidates: List[str] = []
    for m in _DOI_RE.finditer(front):
        cleaned = sanitize_doi(m.group(1))
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    if not candidates:
        return ""
    # Jika satu DOI merupakan prefix dari kandidat lain yang lebih lengkap, pilih yang lebih panjang
    candidates.sort(key=len, reverse=True)
    return candidates[0]


def extract_doi_and_url(text: str, filename: str = "", pdf_metadata: Optional[dict] = None) -> Tuple[str, str, str]:
    """
    Helper kompatibel untuk mengekstrak (doi, url, title) tingkat dokumen dari teks halaman awal
    dan metadata PDF. Tidak menerima DOI gambar/tabel/supplementary atau teks Copyright tercampur.
    """
    title = _clean_pdf_title(str((pdf_metadata or {}).get("/Title") or ""))
    doi = _extract_front_page_doi(text, pdf_metadata=pdf_metadata)
    url = f"https://doi.org/{doi}" if doi else ""

    if not url and text:
        front = (text or "").replace("\xa0", " ").replace("/uni00A0", " ")
        for u_match in _HTTP_URL_RE.finditer(front):
            cand = sanitize_url(u_match.group(1))
            if cand and len(cand) > 15 and "creativecommons.org" not in cand.lower():
                url = cand
                break

    return doi, url, title


def extract_document_metadata(
    filepath: Optional[str],
    reader: Optional[PdfReader] = None,
    filename: str = "",
    manifest: Optional[Dict[str, Dict[str, Any]]] = None,
    front_pages: Optional[List[str]] = None,
    pdf_metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, str]:
    """
    Mengekstrak metadata tingkat dokumen secara konsisten:
    1. Menghitung SHA-256 file PDF apabila filepath tersedia.
    2. Menggunakan entri dari `source_metadata.json` HANYA apabila SHA-256 file cocok.
       Jika checksum berubah, metadata lama TIDAK dipakai (log peringatan + ekstraksi ulang dari PDF baru).
    3. Mengekstrak DOI/URL/Title dari metadata PDF & maksimal 2 halaman awal (BUKAN halaman terakhir/daftar pustaka).
    """
    fname = filename or (os.path.basename(filepath) if filepath else "")
    file_sha = ""
    if filepath and os.path.isfile(filepath):
        try:
            file_sha = compute_file_sha256(filepath)
        except Exception as exc:
            logger.warning("[RAG] Gagal menghitung SHA-256 untuk %s: %s", fname, exc)

    manifest_map = manifest if manifest is not None else load_source_metadata_manifest()
    entry = manifest_map.get(fname)

    if isinstance(entry, dict):
        expected_sha = str(entry.get("sha256") or "").strip()
        if file_sha and expected_sha and expected_sha == file_sha:
            clean_doi = sanitize_doi(str(entry.get("doi") or ""))
            clean_url = sanitize_url(str(entry.get("url") or ""))
            if clean_doi and not clean_url:
                clean_url = f"https://doi.org/{clean_doi}"
            return {
                "doc_id": fname,
                "source": fname,
                "sha256": file_sha,
                "doi": clean_doi,
                "url": clean_url,
                "title": str(entry.get("title") or fname).strip() or fname,
                "source_type": str(entry.get("source_type") or "original_research"),
                "checksum_status": "verified_manifest",
            }
        elif file_sha and expected_sha and expected_sha != file_sha:
            logger.warning(
                "[RAG] Checksum SHA-256 %s berubah (manifest=%s..., aktual=%s...). Metadata lama diabaikan.",
                fname,
                expected_sha[:10],
                file_sha[:10],
            )

    # Ekstraksi bersih dari dokumen PDF aktual (hanya halaman 1-2 & metadata PDF)
    pdf_meta: Dict[str, Any] = dict(pdf_metadata or {})
    front_text = ""
    if front_pages is not None:
        p1 = front_pages[0] if len(front_pages) >= 1 else ""
        p2 = (front_pages[1] or "")[:1500] if len(front_pages) >= 2 else ""
        front_text = f"{p1}\n{p2}"
    elif reader is not None:
        try:
            if not pdf_meta:
                pdf_meta = dict(reader.metadata or {})
        except Exception:
            pdf_meta = {}
        try:
            p1 = (reader.pages[0].extract_text() or "") if len(reader.pages) >= 1 else ""
            p2 = (reader.pages[1].extract_text() or "")[:1500] if len(reader.pages) >= 2 else ""
            front_text = f"{p1}\n{p2}"
        except Exception:
            front_text = ""

    doi, url, title = extract_doi_and_url(front_text, filename=fname, pdf_metadata=pdf_meta)
    return {
        "doc_id": fname,
        "source": fname,
        "sha256": file_sha,
        "doi": sanitize_doi(doi),
        "url": sanitize_url(url),
        "title": title or fname,
        "source_type": "original_research",
        "checksum_status": "checksum_mismatch_reextracted" if (isinstance(entry, dict) and file_sha) else "extracted_from_pdf",
    }


# =====================================================================
# Text Quality, Clinical Preservation & Paragraph Chunking (Section 8)
# =====================================================================
def _normalize_pdf_text(text: str) -> str:
    norm = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    norm = norm.replace("/uni00A0", " ").replace("\xa0", " ")
    norm = re.sub(r"([A-Za-z])-\n([a-z])", r"\1\2", norm)
    return norm


def _has_clinical_instruction(text: str) -> bool:
    return bool(_CLINICAL_INSTRUCTION_RE.search(text or ""))


def _is_single_bibliography_entry(s: str) -> bool:
    """
    Mendeteksi entri daftar pustaka bernomor atau tak-bernomor tunggal menggunakan KOMBINASI
    karakteristik bibliografi (penulis + inisial + tahun/volume/halaman/DOI/PubMed/et al.),
    sehingga tidak pernah menghapus instruksi klinis bernomor (mis. langkah 4D, RJP, pernapasan).
    """
    if len(s) > 1000:
        return False

    # Pola 1: Diawali pola penulis + inisial (mis. '24. Khan BA, Sodhi JS, ...' atau '1823. Yang Y, Wei L...')
    # DAN mengandung sinyal publikasi bibliografi (et al., tahun;vol, (tahun) vol:hal, doi, pubmed, rentang halaman)
    if _SINGLE_BIB_START_RE.match(s) and _BIB_META_SIGNAL_RE.search(s):
        return True

    # Pola 2: Fragmen pendek berisi judul artikel + jurnal + tahun;vol + URL PubMed/DOI tanpa kata kerja prosa klinis
    if len(s) < 520 and _YEAR_VOL_RE.search(s) and not _CLINICAL_PROSE_VERB_RE.search(s):
        if re.search(r"(?:pubmed\.ncbi\.nlm\.nih\.gov|doi\.org|\bdoi\s*:|\b\d{1,5}\s*[–\-]\s*\d{1,5})", s, re.IGNORECASE):
            return True

    # Pola 3: Beberapa entri penulis + inisial beserta tahun publikasi tanpa struktur kalimat prosa klinis
    author_hits = len(_AUTHOR_INITIAL_RE.findall(s))
    if author_hits >= 2 and _BIB_META_SIGNAL_RE.search(s) and len(s) < 700 and not _CLINICAL_PROSE_VERB_RE.search(s):
        return True

    return False


def _is_non_informative_fragment(s: str) -> bool:
    """
    Membedakan fragmen pendek non-informatif (daftar kata kunci murni, baris angka forest-plot/tabel)
    dari instruksi klinis pendek yang informatif.
    """
    # Baris Keywords murni tanpa prosa klinis
    if re.match(r"^\s*keywords?\s*:", s, re.IGNORECASE) and len(s) < 280 and not _CLINICAL_PROSE_VERB_RE.search(s):
        return True

    # Fragmen angka statistik forest plot (mis. '49.5 100.0 Borge 2015 Total 49 30 79 Mean SD ... Favours [DBE]')
    if _FOREST_PLOT_NOISE_RE.search(s) and len(s) < 600:
        return True

    # Fragmen sangat didominasi angka/simbol tabel tanpa kata kerja klinis
    non_space = [c for c in s if not c.isspace()]
    if non_space and len(s) < 380:
        digit_ratio = sum(1 for c in non_space if c.isdigit()) / len(non_space)
        if digit_ratio > 0.38 and not _CLINICAL_PROSE_VERB_RE.search(s) and not _has_clinical_instruction(s):
            return True

    return False


def _is_reference_only_chunk(text: str) -> bool:
    """
    Mendeteksi fragmen non-klinis:
    - Daftar pustaka (baik ganda maupun entri bernomor/tak-bernomor tunggal berbasis kombinasi sinyal bibliografi).
    - Metadata penerbit/hak cipta murni, daftar penulis/gelar, strategi pencarian Cochrane, daftar isi dot-leader,
      dan fragmen non-informatif (Keywords murni, forest plot numerik).
    Instruksi klinis bernomor dan instruksi klinis pendek selalu dipertahankan.
    """
    s = (text or "").replace("/uni00A0", " ").replace("\xa0", " ").strip()
    if not s:
        return True

    # Dokumen full-text panjang (> 2500 karakter) tidak boleh dibuang hanya karena mengandung
    # beberapa kutipan tahun;vol atau strategi pencarian di tengah artikel medis yang substansial.
    if len(s) > 2500:
        has_prose = bool(_CLINICAL_PROSE_VERB_RE.search(s) or _has_clinical_instruction(s))
        if has_prose:
            return False

    # Baris daftar isi dengan titik-titik atau garis bawah panjang yang teks intinya terlalu pendek
    without_leaders = _DOT_OR_UNDERLINE_RE.sub(" ", s).strip()
    if len(without_leaders) <= MIN_CHUNK_CHARS:
        return True

    # Strategi pencarian literatur (misal Cochrane Medline/Embase search string)
    if _SEARCH_STRATEGY_RE.search(s):
        return True

    # Daftar pustaka berulang (tahun;volume >= 2) selalu dibuang
    if len(_YEAR_VOL_RE.findall(s)) >= 2:
        return True

    # Entri daftar pustaka tunggal (walaupun judul artikel mengandung istilah klinis!)
    if _is_single_bibliography_entry(s):
        return True

    # Fragmen non-informatif murni (Keywords header, forest-plot numerik)
    if _is_non_informative_fragment(s):
        return True

    # Jika fragmen memuat instruksi klinis spesifik & substansial, jangan buang hanya karena footer copyright
    has_clinical = _has_clinical_instruction(s)

    if _BOILERPLATE_RE.search(s) and len(s) < 700:
        if not has_clinical:
            return True
        if len(s) < 150 and re.search(r"(?:all\s+rights\s+reserved|copyright|terms\s+of\s+use)", s, re.IGNORECASE):
            return True

    if len(_DEGREE_ROSTER_RE.findall(s)) >= 2 and len(s) < 550 and not has_clinical:
        return True

    letters = [c for c in s if c.isalpha()]
    if letters and (sum(1 for c in letters if c.isupper()) / len(letters)) > 0.55 and len(s) < 550 and not has_clinical:
        return True

    if len(s) < 220 and _REF_ENTRY_RE.search(s) and not has_clinical:
        return True

    author_hits = len(_AUTHOR_INITIAL_RE.findall(s))
    if author_hits >= 3 and (len(s) < 600 or (author_hits / max(len(s.split()), 1)) > 0.12) and not has_clinical:
        return True

    return False


def _compute_keyword_overlap(query: str, doc: str) -> float:
    q_tokens = {w for w in _QUERY_TOKEN_RE.findall((query or "").lower()) if w not in _QUERY_STOPWORDS}
    if not q_tokens:
        return 0.0
    d_tokens = set(_QUERY_TOKEN_RE.findall((doc or "").lower()))
    return len(q_tokens & d_tokens) / len(q_tokens)


def _jaccard_word_similarity(text_a: str, text_b: str) -> float:
    set_a = set(_QUERY_TOKEN_RE.findall((text_a or "").lower()))
    set_b = set(_QUERY_TOKEN_RE.findall((text_b or "").lower()))
    if not set_a or not set_b:
        return 0.0
    return len(set_a & set_b) / len(set_a | set_b)


def split_text_into_paragraphs(
    text: str,
    min_paragraph_chars: int = MIN_PARAGRAPH_CHARS,
    max_paragraph_chars: int = MAX_PARAGRAPH_CHARS,
    min_chunk_chars: int = MIN_CHUNK_CHARS,
) -> List[str]:
    """
    Memecah teks satu halaman PDF menjadi daftar chunk per paragraf:
    1. Normalisasi line ending, /uni00A0, & de-hyphenation.
    2. Pembersihan baris footer copyright murni agar tidak merusak paragraf klinis.
    3. Pemisahan berdasarkan baris kosong (\\n\\s*\\n) dan deteksi batas paragraf pada newline tunggal.
    4. Penggabungan heading terlalu pendek (< min_paragraph_chars) dengan paragraf berdekatan.
    5. Guardrail pemecahan pada batas kalimat apabila blok melebihi max_paragraph_chars.
    """
    if not text or not text.strip():
        return []

    norm = _normalize_pdf_text(text)

    # Hapus baris footer hak cipta yang berdiri sendiri tanpa membuang isi klinis halaman
    filtered_lines = []
    for raw_ln in norm.split("\n"):
        if _PAGE_FOOTER_LINE_RE.match(raw_ln.strip()):
            continue
        filtered_lines.append(raw_ln)
    norm = "\n".join(filtered_lines)

    raw_blocks = [b.strip() for b in re.split(r"\n[ \t]*\n+", norm) if b.strip()]

    paragraphs: List[str] = []
    for block in raw_blocks:
        lines = [ln.strip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        if len(lines) == 1:
            paragraphs.append(lines[0])
            continue

        non_short = [len(ln) for ln in lines if len(ln) >= 20]
        median_len = sorted(non_short)[len(non_short) // 2] if non_short else 60
        short_line_thresh = median_len * 0.82

        buf = [lines[0]]
        for idx in range(1, len(lines)):
            prev = lines[idx - 1]
            curr = lines[idx]

            is_bullet = bool(_BULLET_START_RE.match(curr))
            prev_ends_sent = bool(_SENTENCE_END_RE.search(prev))
            curr_starts_upper = bool(curr and (curr[0].isupper() or curr[0].isdigit()))
            prev_is_short = len(prev) < short_line_thresh
            prev_looks_heading = (
                len(prev) < 75
                and not prev.endswith((",", ";", ":"))
                and not prev_ends_sent
                and curr_starts_upper
                and len(buf) == 1
            )

            should_break = False
            if is_bullet:
                should_break = True
            elif prev_ends_sent and curr_starts_upper and (prev_is_short or len(prev) > 140):
                should_break = True

            if should_break and not prev_looks_heading:
                paragraphs.append(" ".join(buf))
                buf = [curr]
            else:
                buf.append(curr)

        if buf:
            paragraphs.append(" ".join(buf))

    cleaned_paras = [re.sub(r"[ \t]+", " ", p).strip() for p in paragraphs if p and p.strip()]

    merged: List[str] = []
    i = 0
    while i < len(cleaned_paras):
        p = cleaned_paras[i]
        if len(p) < min_paragraph_chars:
            if i + 1 < len(cleaned_paras):
                cleaned_paras[i + 1] = f"{p}\n{cleaned_paras[i + 1]}"
            elif merged:
                merged[-1] = f"{merged[-1]}\n{p}"
            else:
                merged.append(p)
        else:
            merged.append(p)
        i += 1

    final_chunks: List[str] = []
    for p in merged:
        if len(p) <= max_paragraph_chars:
            final_chunks.append(p)
            continue

        sentences = _SENTENCE_SPLIT_RE.split(p)
        cur = ""
        for sent in sentences:
            sent = sent.strip()
            if not sent:
                continue
            if len(sent) > max_paragraph_chars:
                if cur:
                    final_chunks.append(cur)
                    cur = ""
                wbuf = ""
                for word in sent.split():
                    if not wbuf:
                        wbuf = word
                    elif len(wbuf) + 1 + len(word) <= max_paragraph_chars:
                        wbuf = f"{wbuf} {word}"
                    else:
                        final_chunks.append(wbuf)
                        wbuf = word
                if wbuf:
                    cur = wbuf
                continue

            if not cur:
                cur = sent
            elif len(cur) + 1 + len(sent) <= max_paragraph_chars:
                cur = f"{cur} {sent}"
            else:
                final_chunks.append(cur)
                cur = sent

        if cur:
            if (
                len(cur) < min_paragraph_chars
                and final_chunks
                and len(final_chunks[-1]) + 1 + len(cur) <= int(max_paragraph_chars * 1.25)
            ):
                final_chunks[-1] = f"{final_chunks[-1]} {cur}"
            else:
                final_chunks.append(cur)

    return [
        c for c in final_chunks
        if len(c.strip()) > min_chunk_chars or (_has_clinical_instruction(c) and len(c.strip()) >= 35)
    ]


def build_full_document_text(
    pages: List[str],
    title: str = "",
    filename: str = "",
) -> Tuple[str, int, int]:
    """
    Menggabungkan seluruh halaman PDF yang terbaca menjadi satu teks penuh (full-text per dokumen):
    - Melewati halaman kosong (<= MIN_CHUNK_CHARS) atau garbled.
    - Membersihkan header/footer copyright dan fragmen daftar pustaka murni pada tiap halaman
      sebelum digabungkan agar indeks BM25/vektor dan konteks LLM tetap fokus pada konten klinis.
    - Menyertakan penanda [Halaman N] agar sitasi halaman tetap akurat.
    - Menempatkan judul dokumen di awal teks agar 256 token pertama embedding (all-MiniLM-L6-v2)
      merepresentasikan topik utama dokumen.
    Mengembalikan (full_text, readable_pages_used, garbled_pages).
    """
    page_sections: List[str] = []
    garbled_pages = 0

    for i, raw_text in enumerate(pages):
        page_num = i + 1
        if len((raw_text or "").strip()) <= MIN_CHUNK_CHARS:
            continue
        if is_garbled_text(raw_text):
            garbled_pages += 1
            continue

        page_paragraphs = split_text_into_paragraphs(raw_text)
        clean_paras = [
            p for p in page_paragraphs
            if not is_garbled_text(p) and not _is_reference_only_chunk(p)
        ]
        if not clean_paras:
            continue

        page_sections.append(f"[Halaman {page_num}]\n" + "\n\n".join(clean_paras))

    if not page_sections:
        return "", 0, garbled_pages

    clean_title = (title or "").strip()
    header = f"Title: {clean_title}\n\n" if (clean_title and clean_title != filename) else ""
    full_text = header + "\n\n".join(page_sections)
    return full_text, len(page_sections), garbled_pages


def _trim_oversized_full_text(doc: str, query: str, max_chars: int) -> str:
    """
    Apabila satu dokumen full-text melebihi batas `max_chars` (mis. buku pedoman 150+ halaman),
    pertahankan judul + halaman pembuka (~15% anggaran) lalu pilih halaman dengan kecocokan
    istilah query tertinggi hingga mencapai batas `max_chars` sambil mempertahankan urutan halaman.
    Jika `max_chars <= 0` atau `len(doc) <= max_chars`, kembalikan teks penuh tanpa pemotongan.
    """
    if max_chars <= 0 or len(doc) <= max_chars:
        return doc

    parts = re.split(r"(?=\[Halaman \d+\]\n)", doc)
    if len(parts) <= 2:
        return doc[:max_chars]

    header = ""
    page_blocks: List[Tuple[int, str]] = []
    for idx, part in enumerate(parts):
        if idx == 0 and not part.startswith("[Halaman "):
            header = part
        elif part.strip():
            page_blocks.append((len(page_blocks), part))

    if not page_blocks:
        return doc[:max_chars]

    q_tokens = set(tokenize_medical_text(query))
    budget = max_chars - len(header)
    selected_indices: set = set()
    used_chars = 0

    # Selalu prioritaskan halaman pembuka (abstrak/ringkasan) hingga ~15% anggaran
    intro_limit = max(2000, int(budget * 0.15))
    for idx, blk in page_blocks:
        if used_chars + len(blk) <= intro_limit or not selected_indices:
            if used_chars + len(blk) <= budget:
                selected_indices.add(idx)
                used_chars += len(blk)
            else:
                break
        else:
            break

    # Skor halaman tersisa berdasarkan kecocokan token query (unique coverage + frekuensi)
    scored_rest: List[Tuple[float, int, str]] = []
    for idx, blk in page_blocks:
        if idx in selected_indices:
            continue
        if q_tokens:
            blk_tokens = tokenize_medical_text(blk)
            blk_set = set(blk_tokens)
            overlap = len(q_tokens & blk_set)
            tf_hits = sum(1 for t in blk_tokens if t in q_tokens)
            score = overlap * 3.0 + math.log1p(tf_hits)
        else:
            score = 0.0
        scored_rest.append((score, idx, blk))

    scored_rest.sort(key=lambda x: (x[0], -x[1]), reverse=True)
    for _, idx, blk in scored_rest:
        if used_chars + len(blk) <= budget:
            selected_indices.add(idx)
            used_chars += len(blk)

    chosen_blocks = [blk for idx, blk in page_blocks if idx in selected_indices]
    out = header + "".join(chosen_blocks)
    return out[:max_chars] if len(out) > max_chars else out


def _batched_upsert(col, ids: List[str], documents: List[str], metadatas: List[dict]) -> None:
    if len(ids) <= _CHROMA_WRITE_BATCH_SIZE:
        col.upsert(documents=documents, ids=ids, metadatas=metadatas)
        return
    for start in range(0, len(ids), _CHROMA_WRITE_BATCH_SIZE):
        end = start + _CHROMA_WRITE_BATCH_SIZE
        col.upsert(
            documents=documents[start:end],
            ids=ids[start:end],
            metadatas=metadatas[start:end],
        )


def _batched_delete(col, ids: List[str]) -> None:
    if not ids:
        return
    if len(ids) <= _CHROMA_WRITE_BATCH_SIZE:
        col.delete(ids=ids)
        return
    for start in range(0, len(ids), _CHROMA_WRITE_BATCH_SIZE):
        end = start + _CHROMA_WRITE_BATCH_SIZE
        col.delete(ids=ids[start:end])


def is_garbled_text(text: str, max_noise_ratio: float = 0.20) -> bool:
    """
    Mendeteksi apakah teks hasil ekstraksi PDF rusak/garbled (misal akibat font encoding map rusak).
    """
    if not text or not text.strip():
        return True
    normalized = re.sub(r"\.{4,}", "...", text.replace("/uni00A0", " "))
    cleaned = "".join(ch for ch in normalized if not ch.isspace())
    if len(cleaned) < 20:
        return True

    allowed_punct = set(".,;:!?()-/[]'\"%+<>=$#&*@_") | _ALLOWED_UNICODE_TYPOGRAPHY
    weird_count = 0
    alnum_count = 0
    cipher_symbol_count = 0
    for ch in cleaned:
        if ch.isalnum():
            alnum_count += 1
        is_cipher_char = (
            ch in "{}~`|^\\€\ufffd"
            or ord(ch) < 32
            or (ord(ch) > 127 and not ch.isalnum() and ch not in _ALLOWED_UNICODE_TYPOGRAPHY)
        )
        if is_cipher_char:
            cipher_symbol_count += 1
        if is_cipher_char or (not ch.isalnum() and ch not in allowed_punct):
            weird_count += 1

    noise_ratio = weird_count / len(cleaned)
    if noise_ratio > max_noise_ratio or (cipher_symbol_count / len(cleaned)) > 0.08:
        return True
    if alnum_count / len(cleaned) < 0.25:
        return True
    return False


# =====================================================================
# Safe Snapshot, Rollback & Ingestion (Sections 3, 8 & 13)
# =====================================================================
def _snapshot_source_chunks(col, source_filename: str) -> Tuple[bool, List[str], List[str], List[dict]]:
    """
    Mengambil snapshot (ok, ids, documents, metadatas) milik `source_filename`.
    Mengembalikan ok=False bila gagal agar kegagalan snapshot tidak terabaikan.
    """
    try:
        existing = col.get(
            where={"source": source_filename},
            include=["documents", "metadatas"],
        )
        prev_ids = list(existing.get("ids") or [])
        prev_docs = list(existing.get("documents") or [])
        prev_metas = [dict(m or {}) for m in (existing.get("metadatas") or [])]
        return True, prev_ids, prev_docs, prev_metas
    except Exception as exc:
        logger.error("[RAG] Gagal mengambil snapshot chunk untuk %s: %s", source_filename, exc)
        return False, [], [], []


def _rollback_source_chunks(
    col,
    new_ids: List[str],
    prev_ids: List[str],
    prev_docs: List[str],
    prev_metas: List[dict],
) -> bool:
    """
    Memulihkan state dokumen ke snapshot semula apabila operasi upsert/delete gagal.
    """
    try:
        added_only = [cid for cid in new_ids if cid not in set(prev_ids)]
        if added_only:
            _batched_delete(col, added_only)
        if prev_ids and len(prev_ids) == len(prev_docs) == len(prev_metas):
            _batched_upsert(col, prev_ids, prev_docs, prev_metas)
        return True
    except Exception as rollback_err:
        logger.error("[RAG] Gagal melakukan rollback ChromaDB: %s", rollback_err)
        return False


def _evaluate_extracted_pages(pages: List[str]) -> Tuple[int, int, int, float]:
    """
    Mengevaluasi kualitas ekstraksi halaman PDF:
    Mengembalikan (non_empty_pages, readable_pages, garbled_pages, avg_alpha_words_per_readable).
    Memastikan hasil ekstraksi benar-benar berisi kata alfabetik terbaca, bukan hanya rasio noise rendah.
    """
    non_empty = 0
    readable = 0
    garbled = 0
    alpha_word_counts: List[int] = []
    for raw in pages:
        t = (raw or "").strip()
        if len(t) <= MIN_CHUNK_CHARS:
            continue
        non_empty += 1
        if is_garbled_text(t):
            garbled += 1
            continue
        alpha_words = re.findall(r"[A-Za-z\u4e00-\u9fff]{3,}", t)
        # Tolak teks yang menyatu tanpa spasi atau hampir tanpa kata alfabetik bermakna
        spaced_words = len(t.split())
        avg_word_len = len(t) / max(spaced_words, 1)
        if len(alpha_words) < 10 or avg_word_len > 25.0:
            garbled += 1
            continue
        readable += 1
        alpha_word_counts.append(len(alpha_words))
    avg_words = (sum(alpha_word_counts) / len(alpha_word_counts)) if alpha_word_counts else 0.0
    return non_empty, readable, garbled, avg_words


def _extract_with_pypdf2(filepath: str) -> Tuple[List[str], Dict[str, Any], Optional[str]]:
    reader = PdfReader(filepath)
    if getattr(reader, "is_encrypted", False):
        try:
            decrypt_status = reader.decrypt("")
        except Exception:
            decrypt_status = 0
        if not decrypt_status:
            return [], {}, "encrypted"
    pages = [page.extract_text() or "" for page in reader.pages]
    try:
        meta = dict(reader.metadata or {})
    except Exception:
        meta = {}
    return pages, meta, None


def _extract_with_pymupdf(filepath: str) -> Tuple[List[str], Dict[str, Any], Optional[str]]:
    try:
        import pymupdf  # type: ignore
    except ImportError:
        try:
            import fitz as pymupdf  # type: ignore
        except ImportError:
            return [], {}, "pymupdf_not_installed"
    doc = pymupdf.open(filepath)
    try:
        if doc.is_encrypted and not doc.authenticate(""):
            return [], {}, "encrypted"
        pages = [page.get_text("text") or "" for page in doc]
        raw_meta = doc.metadata or {}
        meta: Dict[str, Any] = {}
        if raw_meta.get("title"):
            meta["/Title"] = str(raw_meta["title"])
        if raw_meta.get("author"):
            meta["/Author"] = str(raw_meta["author"])
        return pages, meta, None
    finally:
        doc.close()


def _extract_with_pdfplumber(filepath: str) -> Tuple[List[str], Dict[str, Any], Optional[str]]:
    try:
        import pdfplumber  # type: ignore
    except ImportError:
        return [], {}, "pdfplumber_not_installed"
    with pdfplumber.open(filepath) as pdf:
        pages = [page.extract_text() or "" for page in pdf.pages]
        raw_meta = pdf.metadata or {}
        meta = {f"/{k}" if not str(k).startswith("/") else str(k): v for k, v in raw_meta.items() if v}
        return pages, meta, None


def extract_pdf_pages_with_fallback(filepath: str) -> Dict[str, Any]:
    """
    Mengekstrak teks per halaman PDF secara umum (tanpa hardcoding nama file):
    1. Parser utama: PyPDF2.
    2. Apabila PyPDF2 gagal, menghasilkan 0 halaman terbaca, atau >=30% halaman garbled,
       otomatis menjalankan fallback ke PyMuPDF, lalu pdfplumber apabila masih diperlukan.
    3. Memilih parser dengan jumlah halaman terbaca paling tinggi (memverifikasi kualitas teks
       dan kepadatan kata, bukan hanya noise ratio rendah).
    """
    best: Dict[str, Any] = {
        "pages": [],
        "parser_used": "PyPDF2",
        "fallback_triggered": False,
        "pdf_metadata": {},
        "total_pages": 0,
        "non_empty_pages": 0,
        "readable_pages": 0,
        "garbled_pages": 0,
        "avg_alpha_words": 0.0,
        "error": "",
    }

    pypdf_err = ""
    try:
        p_pages, p_meta, err = _extract_with_pypdf2(filepath)
        if err:
            pypdf_err = err
        else:
            ne, rd, gb, aw = _evaluate_extracted_pages(p_pages)
            best.update({
                "pages": p_pages,
                "parser_used": "PyPDF2",
                "pdf_metadata": p_meta,
                "total_pages": len(p_pages),
                "non_empty_pages": ne,
                "readable_pages": rd,
                "garbled_pages": gb,
                "avg_alpha_words": round(aw, 1),
            })
            # Jika PyPDF2 bersih (ada halaman terbaca dan rasio garbled < 30%), langsung pakai
            if rd > 0 and (gb / max(ne, 1)) < 0.30:
                return best
    except Exception as exc:
        pypdf_err = str(exc)

    if pypdf_err == "encrypted":
        best["error"] = "encrypted"
        return best

    # Fallback umum ke parser alternatif (PyMuPDF -> pdfplumber)
    best["fallback_triggered"] = True
    fallback_parsers = [
        ("PyMuPDF", _extract_with_pymupdf),
        ("pdfplumber", _extract_with_pdfplumber),
    ]
    for parser_name, fn in fallback_parsers:
        try:
            f_pages, f_meta, err = fn(filepath)
            if err or not f_pages:
                continue
            ne, rd, gb, aw = _evaluate_extracted_pages(f_pages)
            if rd <= 0:
                continue
            is_better = (
                rd > best["readable_pages"]
                or (rd == best["readable_pages"] and gb < best["garbled_pages"])
                or (rd == best["readable_pages"] and gb == best["garbled_pages"] and aw > best["avg_alpha_words"])
            )
            if is_better:
                best.update({
                    "pages": f_pages,
                    "parser_used": parser_name,
                    "pdf_metadata": f_meta or best["pdf_metadata"],
                    "total_pages": len(f_pages),
                    "non_empty_pages": ne,
                    "readable_pages": rd,
                    "garbled_pages": gb,
                    "avg_alpha_words": round(aw, 1),
                    "error": "",
                })
                # Jika PyMuPDF sudah mengekstrak seluruh halaman non-kosong tanpa garbled, berhenti
                if gb == 0 and rd >= max(ne, 1):
                    break
        except Exception as exc:
            logger.warning("[RAG] Fallback parser %s gagal untuk %s: %s", parser_name, os.path.basename(filepath), exc)

    if not best["pages"] and pypdf_err:
        best["error"] = pypdf_err
    return best


def ingest_pdfs_from_directory(
    directory_path: Optional[str] = None,
    target_collection=None,
    manifest_path: Optional[str] = None,
    chunk_strategy: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Membaca PDF dari directory_path dan menyimpannya ke Vector DB sesuai `chunk_strategy`:
    - `full_text` (default): 1 chunk = seluruh teks klinis bersih 1 dokumen PDF (per text).
    - `paragraph`: memecah teks per paragraf (mode sebelumnya untuk kompatibilitas/perbandingan).
    - Menggunakan parser utama PyPDF2 dengan fallback umum (PyMuPDF -> pdfplumber) bila rusak/garbled.
    - Menggunakan metadata tingkat dokumen (bukan DOI per paragraf) terverifikasi SHA-256.
    - Mencatat `parser_used` dan `chunk_strategy` pada metadata setiap chunk.
    - Melakukan snapshot terverifikasi sebelum menulis, upsert terlebih dahulu, lalu hapus chunk usang,
      serta rollback otomatis bila terjadi kegagalan.
    - Tidak menandai PDF berhasil apabila tidak ada chunk klinis valid yang tersimpan.
    """
    dir_path = directory_path or _DEFAULT_DATA_DIR
    col = target_collection if target_collection is not None else collection
    manifest = load_source_metadata_manifest(manifest_path or os.path.join(dir_path, "source_metadata.json"))
    strategy = str(chunk_strategy or os.getenv("RAG_CHUNK_STRATEGY", DEFAULT_CHUNK_STRATEGY)).strip().lower()
    if strategy not in _VALID_CHUNK_STRATEGIES:
        raise ValueError(f"chunk_strategy harus salah satu dari {_VALID_CHUNK_STRATEGIES}, diterima: {strategy!r}")

    summary: Dict[str, Any] = {
        "chunk_strategy": strategy,
        "processed": [],
        "corrupted_or_unreadable": [],
        "skipped_empty": [],
        "obsolete_chunks_removed": [],
        "rolled_back": [],
        "snapshot_failed": [],
        "rollback_failed": [],
        "parsers_used": {},
    }

    if not os.path.isdir(dir_path):
        return summary

    for filename in sorted(
        (f for f in os.listdir(dir_path) if f.lower().endswith(".pdf")),
        key=lambda x: (0, int(x[:-4])) if x[:-4].isdigit() else (1, x),
    ):
        filepath = os.path.join(dir_path, filename)

        try:
            extracted = extract_pdf_pages_with_fallback(filepath)
            if extracted["error"] == "encrypted":
                summary["corrupted_or_unreadable"].append(filename)
                print(f"[PERINGATAN] PDF {filename} terenkripsi dan tidak dapat dibaca.")
                continue
            if extracted["error"] and not extracted["pages"]:
                summary["corrupted_or_unreadable"].append(filename)
                print(f"Gagal memproses {filename}. Error: {extracted['error']}")
                continue

            pages = extracted["pages"]
            parser_used = extracted["parser_used"]

            doc_meta = extract_document_metadata(
                filepath=filepath,
                reader=None,
                filename=filename,
                manifest=manifest,
                front_pages=pages[:2],
                pdf_metadata=extracted["pdf_metadata"],
            )

            text_chunks: List[str] = []
            ids: List[str] = []
            metadatas: List[dict] = []
            garbled_pages = 0

            if strategy == "full_text":
                full_text, readable_pages_used, garbled_pages = build_full_document_text(
                    pages=pages,
                    title=doc_meta["title"],
                    filename=filename,
                )
                if full_text and not is_garbled_text(full_text):
                    text_chunks.append(full_text)
                    ids.append(f"{filename}_full_text")
                    metadatas.append({
                        "doc_id": doc_meta["doc_id"],
                        "source": doc_meta["source"],
                        "sha256": doc_meta["sha256"],
                        "page": 1,
                        "total_pages": int(len(pages)),
                        "readable_pages": int(readable_pages_used),
                        "char_length": int(len(full_text)),
                        "chunk_strategy": "full_text",
                        "parser_used": parser_used,
                        "doi": doc_meta["doi"],
                        "url": doc_meta["url"],
                        "title": doc_meta["title"],
                        "source_type": doc_meta["source_type"],
                        "is_garbled": False,
                    })
            else:
                for i, text in enumerate(pages):
                    page_num = i + 1  # 1-indexed page number
                    if len((text or "").strip()) <= MIN_CHUNK_CHARS:
                        continue

                    if is_garbled_text(text):
                        garbled_pages += 1
                        continue

                    page_paragraphs = split_text_into_paragraphs(text)
                    for p_idx, para_text in enumerate(page_paragraphs):
                        if is_garbled_text(para_text) or _is_reference_only_chunk(para_text):
                            continue

                        text_chunks.append(para_text)
                        ids.append(f"{filename}_page_{i}_para_{p_idx}")
                        metadatas.append({
                            "doc_id": doc_meta["doc_id"],
                            "source": doc_meta["source"],
                            "sha256": doc_meta["sha256"],
                            "page": int(page_num),
                            "paragraph": int(p_idx + 1),
                            "chunk_strategy": "paragraph",
                            "parser_used": parser_used,
                            "doi": doc_meta["doi"],
                            "url": doc_meta["url"],
                            "title": doc_meta["title"],
                            "source_type": doc_meta["source_type"],
                            "is_garbled": False,
                        })

            if not text_chunks and garbled_pages > 0:
                summary["corrupted_or_unreadable"].append(filename)
                snap_ok, prev_ids, prev_docs, prev_metas = _snapshot_source_chunks(col, filename)
                if snap_ok:
                    stale_or_garbled_ids = [
                        cid
                        for cid, doc_txt, m in zip(prev_ids, prev_docs, prev_metas)
                        if m.get("is_garbled") is True
                        or m.get("corrupted_font") is True
                        or is_garbled_text(doc_txt or "")
                        or (doc_meta["sha256"] and m.get("sha256") and m.get("sha256") != doc_meta["sha256"])
                    ]
                    if stale_or_garbled_ids:
                        _batched_delete(col, stale_or_garbled_ids)
                        summary["obsolete_chunks_removed"].extend(stale_or_garbled_ids)
                print(
                    f"[PERINGATAN] PDF {filename} memiliki encoding teks rusak ({garbled_pages} halaman garbled) "
                    f"pada seluruh parser dan dikecualikan dari indeks RAG."
                )
                continue

            if not text_chunks:
                summary["skipped_empty"].append(filename)
                print(f"[PERINGATAN] PDF {filename} tidak memiliki chunk klinis valid yang dapat disimpan.")
                continue

            snap_ok, prev_ids, prev_docs, prev_metas = _snapshot_source_chunks(col, filename)
            if not snap_ok:
                summary["snapshot_failed"].append(filename)
                summary["corrupted_or_unreadable"].append(filename)
                continue

            new_id_set = set(ids)
            obsolete_ids = [cid for cid in prev_ids if cid not in new_id_set]

            try:
                _batched_upsert(col, ids, text_chunks, metadatas)
                if obsolete_ids:
                    _batched_delete(col, obsolete_ids)
                    summary["obsolete_chunks_removed"].extend(obsolete_ids)
            except Exception as write_err:
                rb_ok = _rollback_source_chunks(col, ids, prev_ids, prev_docs, prev_metas)
                summary["rolled_back"].append(filename)
                if not rb_ok:
                    summary["rollback_failed"].append(filename)
                summary["corrupted_or_unreadable"].append(filename)
                print(
                    f"[PERINGATAN] Gagal memperbarui indeks untuk {filename} (telah di-rollback): {write_err}"
                )
                continue

            summary["processed"].append(filename)
            summary["parsers_used"][filename] = parser_used
            fb_note = f" [fallback={parser_used}]" if extracted["fallback_triggered"] else ""
            if strategy == "full_text":
                print(
                    f"Berhasil memproses jurnal: {filename} "
                    f"(1 dokumen full-text, {len(text_chunks[0]):,} karakter, parser={parser_used}){fb_note}"
                )
            else:
                print(f"Berhasil memproses jurnal: {filename} ({len(text_chunks)} chunk paragraf valid, parser={parser_used}){fb_note}")
        except Exception as e:
            summary["corrupted_or_unreadable"].append(filename)
            print(f"Gagal memproses {filename}. Error: {str(e)}")

    _BM25_INDEX.invalidate()
    return summary


def enrich_existing_collection_metadata(
    directory_path: Optional[str] = None,
    target_collection=None,
    manifest_path: Optional[str] = None,
) -> dict:
    """
    Memperbarui metadata pada koleksi ChromaDB yang sudah ada menggunakan metadata TINGKAT DOKUMEN
    (terverifikasi SHA-256), tanpa mengambil DOI dari isi chunk maupun mempertahankan DOI lama yang salah.
    Mempertahankan nomor halaman dan paragraf asli setiap chunk.
    """
    dir_path = directory_path or _DEFAULT_DATA_DIR
    col = target_collection if target_collection is not None else collection
    manifest = load_source_metadata_manifest(manifest_path or os.path.join(dir_path, "source_metadata.json"))

    existing = col.get(include=["metadatas", "documents"])
    ids = existing.get("ids") or []
    metas = existing.get("metadatas") or []
    docs = existing.get("documents") or []

    if not ids:
        return {"updated": 0}

    pdf_meta_cache: Dict[str, Dict[str, str]] = {}
    if os.path.isdir(dir_path):
        for fname in sorted(os.listdir(dir_path)):
            if not fname.lower().endswith(".pdf"):
                continue
            fpath = os.path.join(dir_path, fname)
            try:
                reader = PdfReader(fpath)
                pdf_meta_cache[fname] = extract_document_metadata(
                    filepath=fpath, reader=reader, filename=fname, manifest=manifest
                )
            except Exception:
                pdf_meta_cache[fname] = extract_document_metadata(
                    filepath=fpath, reader=None, filename=fname, manifest=manifest
                )

    new_metas = []
    for doc_id, meta, doc_text in zip(ids, metas, docs):
        meta_dict = dict(meta or {})
        source = meta_dict.get("source") or doc_id.split("_page_")[0]

        page_num = meta_dict.get("page")
        para_num = meta_dict.get("paragraph")
        id_match = _CHUNK_ID_PAGE_PARA_RE.search(doc_id)
        if page_num is None:
            page_num = int(id_match.group(1)) + 1 if id_match else 1
        if para_num is None and id_match and id_match.group(2) is not None:
            para_num = int(id_match.group(2)) + 1

        doc_meta = pdf_meta_cache.get(source)
        if doc_meta is None:
            # Dokumen tidak ditemukan di disk: jangan mengekstrak DOI dari chunk maupun mempertahankan DOI rusak
            doc_meta = {
                "doc_id": str(source),
                "source": str(source),
                "sha256": str(meta_dict.get("sha256") or ""),
                "doi": sanitize_doi(str(meta_dict.get("doi") or "")),
                "url": sanitize_url(str(meta_dict.get("url") or "")),
                "title": str(meta_dict.get("title") or source),
                "source_type": str(meta_dict.get("source_type") or "original_research"),
            }

        updated_meta = {
            "doc_id": doc_meta["doc_id"],
            "source": doc_meta["source"],
            "sha256": doc_meta["sha256"],
            "page": int(page_num),
            "doi": doc_meta["doi"],
            "url": doc_meta["url"],
            "title": doc_meta["title"],
            "source_type": doc_meta["source_type"],
            "is_garbled": bool(is_garbled_text(doc_text or "")),
        }
        if para_num is not None:
            updated_meta["paragraph"] = int(para_num)
            updated_meta["chunk_strategy"] = str(meta_dict.get("chunk_strategy") or "paragraph")
        elif meta_dict.get("chunk_strategy"):
            updated_meta["chunk_strategy"] = str(meta_dict["chunk_strategy"])
            if meta_dict.get("total_pages") is not None:
                updated_meta["total_pages"] = int(meta_dict["total_pages"])
            if meta_dict.get("readable_pages") is not None:
                updated_meta["readable_pages"] = int(meta_dict["readable_pages"])
            if meta_dict.get("char_length") is not None:
                updated_meta["char_length"] = int(meta_dict["char_length"])
        if meta_dict.get("parser_used"):
            updated_meta["parser_used"] = str(meta_dict["parser_used"])
        new_metas.append(updated_meta)

    for start in range(0, len(ids), _CHROMA_WRITE_BATCH_SIZE):
        end = start + _CHROMA_WRITE_BATCH_SIZE
        col.update(
            ids=ids[start:end],
            metadatas=new_metas[start:end],
        )

    _BM25_INDEX.invalidate()
    return {"updated": len(ids)}


# =====================================================================
# Distance Metric Awareness & Retrieval / Reranking (P1)
# =====================================================================
def get_collection_distance_metric(col=None) -> str:
    target = col if col is not None else collection
    try:
        meta = getattr(target, "metadata", None) or {}
        if isinstance(meta, dict):
            space = meta.get("hnsw:space")
            if space:
                return str(space).lower()
    except Exception:
        pass
    return "l2"


def compute_semantic_similarity(distance: float, metric: str = "l2") -> float:
    m = (metric or "l2").lower()
    if m == "cosine":
        return max(0.0, min(1.0, 1.0 - distance))
    if m == "ip":
        return max(0.0, min(1.0, 1.0 - distance))
    # Default ChromaDB L2 distance: 0 = identik, semakin besar semakin jauh
    return 1.0 / (1.0 + max(distance, 0.0))


def _format_chunk_citation(
    doc: str,
    meta_dict: Dict[str, Any],
    paragraph_range: Optional[str] = None,
) -> str:
    """
    Memformat satu chunk untuk LLM menggunakan metadata tingkat dokumen yang tersimpan di ChromaDB.
    TIDAK pernah melakukan dynamic DOI extraction dari isi chunk.
    """
    source = meta_dict.get("source", "Jurnal Medis")
    page = meta_dict.get("page")
    paragraph = meta_dict.get("paragraph")
    doi = sanitize_doi(str(meta_dict.get("doi") or ""))
    url = sanitize_url(str(meta_dict.get("url") or ""))
    title = str(meta_dict.get("title") or "").strip()

    if meta_dict.get("chunk_strategy") == "full_text":
        total_pages = meta_dict.get("total_pages")
        page_info = f" (Teks Penuh, {total_pages} Halaman)" if total_pages else " (Teks Penuh)"
    elif page and paragraph_range:
        page_info = f" (Halaman {page}, Paragraf {paragraph_range})"
    elif page and paragraph:
        page_info = f" (Halaman {page}, Paragraf {paragraph})"
    elif page:
        page_info = f" (Halaman {page})"
    else:
        page_info = ""
    title_info = f" — {title}" if title and title != source else ""
    if url:
        link_info = f"Tautan Artikel Asli (DOI/URL): {url}"
    elif doi:
        link_info = f"Tautan Artikel Asli (DOI): https://doi.org/{doi}"
    else:
        link_info = "Tautan Artikel Asli: Tautan DOI langsung tidak tercantum pada dokumen lokal ini"

    return f"[Sumber Jurnal / Dokumen: {source}{page_info}{title_info} | {link_info}]\n{doc}"


def _build_candidate_dict(
    cid: str,
    doc: str,
    meta_dict: Dict[str, Any],
    cleaned_query: str,
    dist_val: Optional[float],
    metric: str,
) -> Dict[str, Any]:
    source = str(meta_dict.get("source") or "Jurnal Medis")
    page = meta_dict.get("page")
    paragraph = meta_dict.get("paragraph")
    vec_sim = compute_semantic_similarity(dist_val, metric=metric) if dist_val is not None else 0.0
    kw_sim = _compute_keyword_overlap(cleaned_query, doc)
    return {
        "chunk_id": str(cid or ""),
        "source": source,
        "page": page,
        "paragraph": paragraph,
        "title": str(meta_dict.get("title") or source),
        "doi": sanitize_doi(str(meta_dict.get("doi") or "")),
        "url": sanitize_url(str(meta_dict.get("url") or "")),
        "document": doc,
        "meta": meta_dict,
        "distance": round(dist_val, 6) if dist_val is not None else None,
        "semantic_score": round(vec_sim, 6),
        "keyword_score": round(kw_sim, 6),
        "vector_rank": None,
        "bm25_rank": None,
        "bm25_score": None,
        "rrf_score": None,
        "fused_rank": None,
        "cross_encoder_score": None,
        "selection_reason": "top_relevance",
        "final_score": 0.0,
    }


def _fetch_vector_candidates(
    col,
    cleaned_query: str,
    fetch_k: int,
    eff_max_dist: float,
    metric: str,
    cfg: RetrievalConfig,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    try:
        results = col.query(
            query_texts=[cleaned_query],
            n_results=fetch_k,
            include=["documents", "metadatas", "distances"],
        )
    except Exception as exc:
        if cfg.debug:
            logger.error("[RAG] Error querying ChromaDB (query=%r): %s", cleaned_query[:80], exc)
        else:
            logger.error("[RAG] Error querying ChromaDB: %s", exc)
        return [], str(exc)

    docs_list = (results.get("documents") or [[]])[0] or []
    if not docs_list:
        return [], None

    ids_list = (results.get("ids") or [[]])[0] or [f"idx_{i}" for i in range(len(docs_list))]
    metas_list = (results.get("metadatas") or [[]])[0] or [{}] * len(docs_list)
    distances_list = (results.get("distances") or [[]])[0] or [None] * len(docs_list)

    weight_sum = cfg.semantic_weight + cfg.keyword_weight
    sem_w = cfg.semantic_weight / weight_sum
    kw_w = cfg.keyword_weight / weight_sum

    candidates: List[Dict[str, Any]] = []
    seen_ids = set()
    seen_loc = set()
    seen_norm = set()

    for cid, doc, meta, dist in zip(ids_list, docs_list, metas_list, distances_list):
        if not doc or not str(doc).strip():
            continue
        if dist is None:
            continue
        try:
            dist_val = float(dist)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(dist_val) or dist_val < 0.0:
            continue
        if dist_val > eff_max_dist:
            continue

        meta_dict = dict(meta) if isinstance(meta, dict) else {}
        is_full_text = meta_dict.get("chunk_strategy") == "full_text"
        if (
            meta_dict.get("is_garbled") is True
            or meta_dict.get("corrupted_font") is True
            or is_garbled_text(doc)
            or (not is_full_text and _is_reference_only_chunk(doc))
        ):
            continue

        source = str(meta_dict.get("source") or "Jurnal Medis")
        page = meta_dict.get("page")
        paragraph = meta_dict.get("paragraph")
        norm_fp = _normalize_dedup_text(doc)[:200]
        loc_key = (source, page, paragraph)

        if (cid and cid in seen_ids) or (page is not None and paragraph is not None and loc_key in seen_loc) or (norm_fp and norm_fp in seen_norm):
            continue
        if cid:
            seen_ids.add(cid)
        if page is not None and paragraph is not None:
            seen_loc.add(loc_key)
        if norm_fp:
            seen_norm.add(norm_fp)

        cand = _build_candidate_dict(str(cid or ""), doc, meta_dict, cleaned_query, dist_val, metric)
        bonus = cfg.prose_bonus if (cfg.prose_bonus > 0 and len(doc.strip()) >= 200) else 0.0
        cand["final_score"] = round(sem_w * cand["semantic_score"] + kw_w * cand["keyword_score"] + bonus, 6)
        candidates.append(cand)

    return candidates, None


def _fetch_bm25_candidates(
    col,
    cleaned_query: str,
    top_n: int,
    metric: str,
) -> List[Dict[str, Any]]:
    raw_hits = _BM25_INDEX.search(
        query=cleaned_query,
        top_n=top_n,
        col=col,
        is_garbled_fn=is_garbled_text,
        is_ref_only_fn=_is_reference_only_chunk,
    )
    out: List[Dict[str, Any]] = []
    seen_ids = set()
    seen_norm = set()
    for hit in raw_hits:
        cid = hit["chunk_id"]
        doc = hit["document"]
        norm_fp = _normalize_dedup_text(doc)[:200]
        if (cid and cid in seen_ids) or (norm_fp and norm_fp in seen_norm):
            continue
        if cid:
            seen_ids.add(cid)
        if norm_fp:
            seen_norm.add(norm_fp)
        cand = _build_candidate_dict(cid, doc, hit["meta"], cleaned_query, None, metric)
        cand["bm25_rank"] = hit["bm25_rank"]
        cand["bm25_score"] = hit["bm25_score"]
        cand["final_score"] = hit["bm25_score"]
        out.append(cand)
    return out


def _parse_chunk_id_coords(chunk_id: str) -> Optional[Tuple[str, int, int]]:
    """
    Mengekstrak (prefix_source, page_0_idx, para_0_idx) dari chunk_id berbentuk
    '{source}_page_{p}_para_{k}'. Mengembalikan None bila pola tidak cocok.
    """
    cid = str(chunk_id or "")
    m = _CHUNK_ID_PAGE_PARA_RE.search(cid)
    if not m or m.group(2) is None:
        return None
    prefix = cid[:m.start()]
    return prefix, int(m.group(1)), int(m.group(2))


def _expand_candidates_with_neighbor_window(
    col,
    chosen: List[Dict[str, Any]],
    neighbor_window: int,
    max_parent_chars: int,
) -> List[Dict[str, Any]]:
    """
    Parent-Child / Neighbor Paragraph Window Expansion (±N paragraf pada halaman & dokumen yang sama):
    - Tetap melakukan pencarian pada child chunk paragraf kecil agar presisi retrieval terjaga.
    - Setelah top-K terpilih, mengambil paragraf tetangga (para-N .. para+N) dalam 1 batch lookup ChromaDB.
    - Menolak tetangga yang garbled, daftar pustaka/boilerplate, berbeda sumber/halaman,
      atau sudah termasuk di chunk terpilih lain (bebas duplikasi antar-window).
    - Mematuhi batas panjang max_parent_chars agar konteks LLM & RAGAS tetap ringkas dan terfokus.
    """
    if neighbor_window <= 0 or not chosen:
        return chosen

    planned_neighbors: List[List[Tuple[int, str]]] = []
    unique_neighbor_ids: List[str] = []
    seen_req = set()
    claimed_ids = {str(c.get("chunk_id") or "") for c in chosen if c.get("chunk_id")}

    for cand in chosen:
        coords = _parse_chunk_id_coords(cand.get("chunk_id") or "")
        if coords is None:
            planned_neighbors.append([])
            continue
        prefix, page0, para0 = coords
        cand_neighbors: List[Tuple[int, str]] = []
        for delta in range(-neighbor_window, neighbor_window + 1):
            if delta == 0:
                continue
            target_para0 = para0 + delta
            if target_para0 < 0:
                continue
            nid = f"{prefix}_page_{page0}_para_{target_para0}"
            if nid in claimed_ids:
                continue
            cand_neighbors.append((delta, nid))
            if nid not in seen_req:
                seen_req.add(nid)
                unique_neighbor_ids.append(nid)
        planned_neighbors.append(cand_neighbors)

    if not unique_neighbor_ids:
        return chosen

    try:
        fetched = col.get(ids=unique_neighbor_ids, include=["documents", "metadatas"])
    except Exception:
        return chosen

    f_ids = fetched.get("ids") or []
    f_docs = fetched.get("documents") or []
    f_metas = fetched.get("metadatas") or []
    neighbor_map: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    for nid, ndoc, nmeta in zip(f_ids, f_docs, f_metas):
        txt = (ndoc or "").strip()
        m = dict(nmeta) if isinstance(nmeta, dict) else {}
        if (
            not txt
            or m.get("is_garbled") is True
            or m.get("corrupted_font") is True
            or is_garbled_text(txt)
            or _is_reference_only_chunk(txt)
        ):
            continue
        neighbor_map[str(nid)] = (txt, m)

    if not neighbor_map:
        return chosen

    used_neighbor_ids = set()
    expanded: List[Dict[str, Any]] = []
    for cand, cand_neighbors in zip(chosen, planned_neighbors):
        core_doc = str(cand.get("document") or "").strip()
        core_source = str(cand.get("source") or "")
        core_page = cand.get("page")
        core_para = cand.get("paragraph")
        coords = _parse_chunk_id_coords(cand.get("chunk_id") or "")
        if not cand_neighbors or coords is None:
            expanded.append(cand)
            continue

        # Prioritaskan paragraf sesudah (+1, +2, ...) lalu sebelum (-1, -2, ...) sesuai jarak
        ordered_candidates = sorted(
            cand_neighbors,
            key=lambda pair: (abs(pair[0]), 0 if pair[0] > 0 else 1),
        )
        accepted: List[Tuple[int, str, str, Optional[int]]] = []
        total_chars = len(core_doc)

        for delta, nid in ordered_candidates:
            if nid in used_neighbor_ids or nid not in neighbor_map:
                continue
            ntxt, nmeta = neighbor_map[nid]
            if core_source and nmeta.get("source") and str(nmeta.get("source")) != core_source:
                continue
            if core_page is not None and nmeta.get("page") is not None and nmeta.get("page") != core_page:
                continue
            if total_chars + 2 + len(ntxt) > max_parent_chars:
                continue
            npara = nmeta.get("paragraph")
            if npara is None and isinstance(core_para, int):
                npara = core_para + delta
            accepted.append((delta, nid, ntxt, npara))
            total_chars += 2 + len(ntxt)
            used_neighbor_ids.add(nid)

        if not accepted:
            expanded.append(cand)
            continue

        # Susun ulang dalam urutan baca dokumen (para-N -> core -> para+N)
        pieces: List[Tuple[int, str]] = [(0, core_doc)] + [(d, t) for d, _, t, _ in accepted]
        pieces.sort(key=lambda pair: pair[0])
        parent_doc = "\n\n".join(t for _, t in pieces)

        para_nums = [p for p in ([core_para] + [np for _, _, _, np in accepted]) if isinstance(p, int)]
        para_range: Optional[str] = None
        if len(para_nums) >= 2:
            p_min, p_max = min(para_nums), max(para_nums)
            if p_max > p_min:
                para_range = f"{p_min}-{p_max}"

        new_cand = dict(cand)
        new_cand["core_document"] = core_doc
        new_cand["document"] = parent_doc
        new_cand["paragraph_range"] = para_range
        new_cand["neighbor_chunk_ids"] = [nid for _, nid, _, _ in sorted(accepted, key=lambda x: x[0])]
        expanded.append(new_cand)

    return expanded


def _execute_single_retrieval(
    col,
    cleaned_query: str,
    eff_top_k: int,
    eff_max_dist: float,
    col_count: int,
    metric: str,
    cfg: RetrievalConfig,
) -> Tuple[str, List[Dict[str, Any]], Dict[str, Any], str]:
    """
    Menjalankan satu siklus retrieval sesuai mode (`vector`, `bm25`, `hybrid`),
    optional Cross-Encoder reranking, dan optional coverage-aware selection.
    Mengembalikan (status, selected_chunks, ce_status, error_msg).
    """
    mode = str(cfg.retrieval_mode).lower()
    ce_status: Dict[str, Any] = {
        "enabled": bool(cfg.cross_encoder_enabled),
        "executed": False,
        "model": cfg.cross_encoder_model if cfg.cross_encoder_enabled else "",
        "latency_ms": 0.0,
        "error": "",
    }

    ranked_pool: List[Dict[str, Any]] = []
    if mode == "bm25":
        bm25_k = min(max(cfg.bm25_candidates, eff_top_k * 4), col_count)
        ranked_pool = _fetch_bm25_candidates(col, cleaned_query, bm25_k, metric)
        for idx, item in enumerate(ranked_pool, start=1):
            item["fused_rank"] = idx
    elif mode == "hybrid":
        vec_k = min(max(cfg.vector_candidates, eff_top_k * cfg.fetch_multiplier, cfg.min_candidates), col_count)
        bm25_k = min(max(cfg.bm25_candidates, eff_top_k * 4), col_count)
        vec_cands, vec_err = _fetch_vector_candidates(col, cleaned_query, vec_k, eff_max_dist, metric, cfg)
        bm25_cands = _fetch_bm25_candidates(col, cleaned_query, bm25_k, metric)
        if vec_err and not bm25_cands:
            return "error", [], ce_status, vec_err
        # Urutkan kandidat vector berdasarkan semantic distance (urutan vector asli) sebelum RRF
        vec_cands_by_dist = sorted(vec_cands, key=lambda x: float(x["distance"] if x["distance"] is not None else 999.0))
        ranked_pool = reciprocal_rank_fusion(
            vector_candidates=vec_cands_by_dist,
            bm25_candidates=bm25_cands,
            rrf_k=cfg.rrf_k,
            prose_bonus=cfg.prose_bonus,
        )
    else:
        # Legacy vector mode (100% backward compatible dengan Baseline / Exp 1-4)
        fetch_k = min(max(eff_top_k * cfg.fetch_multiplier, cfg.min_candidates), col_count)
        vec_cands, vec_err = _fetch_vector_candidates(col, cleaned_query, fetch_k, eff_max_dist, metric, cfg)
        if vec_err:
            return "error", [], ce_status, vec_err
        for v_rank, item in enumerate(
            sorted(vec_cands, key=lambda x: float(x["distance"] if x["distance"] is not None else 999.0)),
            start=1,
        ):
            item["vector_rank"] = v_rank
        ranked_pool = sorted(vec_cands, key=lambda item: item["final_score"], reverse=True)
        for idx, item in enumerate(ranked_pool, start=1):
            item["fused_rank"] = idx

    if not ranked_pool:
        return "no_relevant_chunks", [], ce_status, ""

    # Deduplikasi exact/normalized sebelum Cross-Encoder agar slot rerank tidak habis oleh duplikat
    dedup_pool: List[Dict[str, Any]] = []
    seen_cids = set()
    seen_locs = set()
    seen_fps = set()
    for cand in ranked_pool:
        cid = cand["chunk_id"]
        loc = (cand["source"], cand["page"], cand["paragraph"])
        fp = _normalize_dedup_text(cand["document"])[:200]
        if (cid and cid in seen_cids) or (cand["page"] is not None and cand["paragraph"] is not None and loc in seen_locs) or (fp and fp in seen_fps):
            continue
        if cid:
            seen_cids.add(cid)
        if cand["page"] is not None and cand["paragraph"] is not None:
            seen_locs.add(loc)
        if fp:
            seen_fps.add(fp)
        dedup_pool.append(cand)

    # Optional local Cross-Encoder reranking
    if cfg.cross_encoder_enabled and dedup_pool:
        rerank_k = max(cfg.rerank_candidates, eff_top_k)
        dedup_pool, ce_status = _CROSS_ENCODER.rerank(
            query=cleaned_query,
            candidates=dedup_pool,
            model_name=cfg.cross_encoder_model,
            max_candidates=rerank_k,
        )

    # Final selection (top relevance atau coverage-aware MMR)
    chosen = select_candidates_with_coverage(
        candidates=dedup_pool,
        top_k=eff_top_k,
        near_dup_threshold=cfg.near_dup_threshold,
        coverage_enabled=cfg.coverage_selection,
        mmr_lambda=cfg.mmr_lambda,
    )
    if not chosen:
        return "no_relevant_chunks", [], ce_status, ""

    if cfg.neighbor_window > 0:
        chosen = _expand_candidates_with_neighbor_window(
            col=col,
            chosen=chosen,
            neighbor_window=cfg.neighbor_window,
            max_parent_chars=cfg.max_parent_chars,
        )

    selected: List[Dict[str, Any]] = []
    for cand in chosen:
        doc_text = cand["document"]
        if cand.get("meta", {}).get("chunk_strategy") == "full_text" and cfg.max_doc_chars > 0:
            doc_text = _trim_oversized_full_text(doc_text, cleaned_query, cfg.max_doc_chars)
        formatted_ctx = _format_chunk_citation(
            doc_text,
            cand["meta"],
            paragraph_range=cand.get("paragraph_range"),
        )
        selected.append({
            "rank": len(selected) + 1,
            "chunk_id": cand["chunk_id"],
            "source": cand["source"],
            "page": cand["page"],
            "paragraph": cand["paragraph"],
            "paragraph_range": cand.get("paragraph_range"),
            "neighbor_chunk_ids": cand.get("neighbor_chunk_ids") or [],
            "title": cand["title"],
            "doi": cand["doi"],
            "url": cand["url"],
            "document": doc_text,
            "formatted_context": formatted_ctx,
            "distance": cand["distance"],
            "semantic_score": cand["semantic_score"],
            "keyword_score": cand["keyword_score"],
            "vector_rank": cand.get("vector_rank"),
            "bm25_rank": cand.get("bm25_rank"),
            "bm25_score": cand.get("bm25_score"),
            "rrf_score": cand.get("rrf_score"),
            "fused_rank": cand.get("fused_rank"),
            "cross_encoder_score": cand.get("cross_encoder_score"),
            "selection_reason": cand.get("selection_reason", "top_relevance"),
            "final_score": cand["final_score"],
        })

    return "ok", selected, ce_status, ""


def search_journal_detailed(
    query: str,
    n_results: Optional[int] = None,
    max_distance: Optional[float] = None,
    config: Optional[RetrievalConfig] = None,
    target_collection=None,
) -> Dict[str, Any]:
    """
    Melakukan pencarian literatur medis (vector, bm25, atau hybrid RRF + optional cross-encoder
    + optional coverage selection + optional multi-aspect query planning) dan mengembalikan
    struktur lengkap beserta trace skor.
    Aman terhadap query kosong, collection kosong, Top-K > jumlah chunk, distance invalid, dan error ChromaDB.
    """
    t0 = time.perf_counter()
    cfg = validate_retrieval_config(config) if config is not None else get_retrieval_config()
    eff_top_k = cfg.top_k if n_results is None else int(n_results)
    eff_max_dist = cfg.max_distance if max_distance is None else float(max_distance)
    if eff_top_k < 1:
        raise ValueError(f"n_results harus >= 1, diterima: {eff_top_k}")
    if not math.isfinite(eff_max_dist) or eff_max_dist <= 0:
        raise ValueError(f"max_distance harus > 0 dan finite, diterima: {eff_max_dist}")

    col = target_collection if target_collection is not None else collection
    metric = get_collection_distance_metric(col)
    tool_call_id = uuid.uuid4().hex[:12]

    def _record_and_return(
        status: str,
        formatted_text: str,
        chunks: List[Dict[str, Any]],
        error: str = "",
        ce_status: Optional[Dict[str, Any]] = None,
        subqueries: Optional[List[str]] = None,
        record_in_trace: bool = True,
    ) -> Dict[str, Any]:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        payload = {
            "tool_call_id": tool_call_id,
            "query": str(query or "").strip(),
            "retrieval_mode": cfg.retrieval_mode,
            "status": status,
            "error": error,
            "distance_metric": metric,
            "latency_ms": latency_ms,
            "formatted_text": formatted_text,
            "chunks": chunks,
            "cross_encoder": ce_status or {
                "enabled": bool(cfg.cross_encoder_enabled),
                "executed": False,
                "model": cfg.cross_encoder_model if cfg.cross_encoder_enabled else "",
                "latency_ms": 0.0,
                "error": "",
            },
            "planned_subqueries": subqueries or [],
            "config": {
                "top_k": eff_top_k,
                "max_distance": eff_max_dist,
                "semantic_weight": cfg.semantic_weight,
                "keyword_weight": cfg.keyword_weight,
                "prose_bonus": cfg.prose_bonus,
                "retrieval_mode": cfg.retrieval_mode,
                "vector_candidates": cfg.vector_candidates,
                "bm25_candidates": cfg.bm25_candidates,
                "rrf_k": cfg.rrf_k,
                "cross_encoder_enabled": cfg.cross_encoder_enabled,
                "coverage_selection": cfg.coverage_selection,
                "query_planning_enabled": cfg.query_planning_enabled,
                "neighbor_window": cfg.neighbor_window,
                "max_parent_chars": cfg.max_parent_chars,
                "max_doc_chars": cfg.max_doc_chars,
            },
        }
        trace_state = _RETRIEVAL_TRACE_CTX.get()
        if record_in_trace and trace_state is not None:
            entry = {
                "request_id": trace_state["request_id"],
                "agent_name": trace_state.get("agent_name", ""),
                **payload,
            }
            lock = trace_state.get("_lock")
            if lock is not None:
                with lock:
                    trace_state["entries"].append(entry)
            else:
                trace_state["entries"].append(entry)
        return payload

    if not query or not str(query).strip():
        return _record_and_return(
            "empty_query",
            "Tidak ditemukan referensi medis yang relevan di jurnal lokal.",
            [],
        )

    cleaned_query = str(query).strip()

    # Cegah pemanggilan query identik / hampir identik berulang kali dalam request yang sama
    if cfg.dedup_queries:
        trace_state = _RETRIEVAL_TRACE_CTX.get()
        if trace_state is not None:
            lock = trace_state.get("_lock")
            if lock is not None:
                with lock:
                    prev_entries = list(trace_state.get("entries") or [])
            else:
                prev_entries = list(trace_state.get("entries") or [])
            prev_queries = [str(e.get("query") or "") for e in prev_entries if e.get("status") == "ok"]
            is_dup, matched_prev = is_duplicate_query(cleaned_query, prev_queries)
            if is_dup:
                return _record_and_return(
                    "duplicate_query_skipped",
                    (
                        f"Query yang sangat mirip telah dicari sebelumnya dalam sesi ini ('{matched_prev}'). "
                        "Gunakan referensi yang sudah diperoleh atau rumuskan query untuk aspek klinis berbeda."
                    ),
                    [],
                    record_in_trace=False,
                )

    try:
        col_count = int(col.count())
    except Exception as exc:
        logger.error("[RAG] Gagal memeriksa ukuran ChromaDB collection: %s", exc)
        return _record_and_return(
            "error",
            "Terjadi gangguan teknis saat mengakses database literatur medis lokal.",
            [],
            error=str(exc),
        )

    if col_count <= 0:
        return _record_and_return(
            "empty_collection",
            "Tidak ditemukan referensi medis yang relevan di jurnal lokal.",
            [],
        )

    # Optional multi-aspect query planning untuk query yang memadatkan >= 2 aspek klinis
    if cfg.query_planning_enabled:
        planned = plan_aspect_subqueries(cleaned_query, max_subqueries=3)
        if len(planned) > 1:
            sub_qs = [sq for _, sq in planned]
            per_aspect_k = max(2, math.ceil(eff_top_k / len(planned)) + 1)

            def _run_sub(aspect_and_q: Tuple[str, str]):
                asp, sq = aspect_and_q
                st, chs, ce_st, err_m = _execute_single_retrieval(
                    col, sq, per_aspect_k, eff_max_dist, col_count, metric, cfg
                )
                return asp, sq, st, chs, ce_st, err_m

            # Jalankan sub-query independen secara paralel untuk menjaga latensi tetap rendah
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(planned))) as pool:
                sub_results = list(pool.map(_run_sub, planned))

            # Round-robin merge antar-aspek agar seluruh aspek pertanyaan terwakili di Top-K akhir
            merged: List[Dict[str, Any]] = []
            seen_cids = set()
            seen_docs: List[str] = []
            any_ce_executed = False
            ce_lat_sum = 0.0
            ce_errs: List[str] = []

            max_rounds = max((len(r[3]) for r in sub_results), default=0)
            for r_idx in range(max_rounds):
                for asp, sq, st, chs, ce_st, err_m in sub_results:
                    if ce_st.get("executed"):
                        any_ce_executed = True
                        ce_lat_sum += float(ce_st.get("latency_ms") or 0.0)
                    if ce_st.get("error"):
                        ce_errs.append(str(ce_st["error"]))
                    if r_idx >= len(chs):
                        continue
                    ch = dict(chs[r_idx])
                    cid = ch["chunk_id"]
                    if cid and cid in seen_cids:
                        continue
                    if any(jaccard_token_similarity(ch["document"], prev_d) >= cfg.near_dup_threshold for prev_d in seen_docs):
                        continue
                    if cid:
                        seen_cids.add(cid)
                    seen_docs.append(ch["document"])
                    ch["selection_reason"] = f"aspect_coverage:{asp}"
                    ch["rank"] = len(merged) + 1
                    merged.append(ch)
                    if len(merged) >= eff_top_k:
                        break
                if len(merged) >= eff_top_k:
                    break

            combined_ce = {
                "enabled": bool(cfg.cross_encoder_enabled),
                "executed": any_ce_executed,
                "model": cfg.cross_encoder_model if cfg.cross_encoder_enabled else "",
                "latency_ms": round(ce_lat_sum, 2),
                "error": "; ".join(sorted(set(ce_errs))),
            }
            if not merged:
                return _record_and_return(
                    "no_relevant_chunks",
                    "Tidak ditemukan referensi medis yang relevan di jurnal lokal.",
                    [],
                    ce_status=combined_ce,
                    subqueries=sub_qs,
                )
            context = "\n\n---\n\n".join(item["formatted_context"] for item in merged)
            return _record_and_return(
                "ok",
                f"REFERENSI JURNAL MEDIS:\n{context}",
                merged,
                ce_status=combined_ce,
                subqueries=sub_qs,
            )

    status, selected, ce_status, err_msg = _execute_single_retrieval(
        col, cleaned_query, eff_top_k, eff_max_dist, col_count, metric, cfg
    )
    if status == "error":
        return _record_and_return(
            "error",
            "Terjadi gangguan teknis saat mengakses database literatur medis lokal.",
            [],
            error=err_msg,
            ce_status=ce_status,
        )
    if not selected:
        return _record_and_return(
            status,
            "Tidak ditemukan referensi medis yang relevan di jurnal lokal.",
            [],
            ce_status=ce_status,
        )

    context = "\n\n---\n\n".join(item["formatted_context"] for item in selected)
    return _record_and_return("ok", f"REFERENSI JURNAL MEDIS:\n{context}", selected, ce_status=ce_status)


def search_journal_multi(
    queries: List[str],
    n_results_per_query: Optional[int] = None,
    config: Optional[RetrievalConfig] = None,
    target_collection=None,
) -> Dict[str, Any]:
    """
    Menjalankan beberapa query independen secara paralel (propagasi contextvars penuh)
    dengan deduplikasi query identik/hampir identik, lalu mengagregasi konteksnya.
    """
    unique_queries: List[str] = []
    skipped_duplicates: List[str] = []
    for raw_q in queries or []:
        q = str(raw_q or "").strip()
        if not q:
            continue
        is_dup, _ = is_duplicate_query(q, unique_queries)
        if is_dup:
            skipped_duplicates.append(q)
            continue
        unique_queries.append(q)

    if not unique_queries:
        return {"queries_executed": [], "skipped_duplicates": skipped_duplicates, "results": [], "aggregated": aggregate_retrieval_contexts([])}

    def _run_one(q_text: str) -> Dict[str, Any]:
        return search_journal_detailed(
            query=q_text,
            n_results=n_results_per_query,
            config=config,
            target_collection=target_collection,
        )

    if len(unique_queries) == 1:
        res_list = [_run_one(unique_queries[0])]
    else:
        # Propagasi contextvars ke setiap worker thread agar request-scoped trace tetap akurat
        res_list = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(unique_queries))) as pool:
            futs = [pool.submit(contextvars.copy_context().run, _run_one, q) for q in unique_queries]
            for f in futs:
                res_list.append(f.result())

    return {
        "queries_executed": unique_queries,
        "skipped_duplicates": skipped_duplicates,
        "results": res_list,
        "aggregated": aggregate_retrieval_contexts(res_list),
    }


def search_journal(
    query: str,
    n_results: Optional[int] = None,
    max_distance: Optional[float] = None,
) -> str:
    """
    Fungsi kompatibel yang dipanggil oleh AI Tool (`search_medical_journal`) untuk mencari
    referensi medis dari knowledge base lokal.
    """
    result = search_journal_detailed(query=query, n_results=n_results, max_distance=max_distance)
    return result["formatted_text"]
