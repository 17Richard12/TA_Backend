import asyncio
import json
import math
import os
import sys
import tempfile
import unittest
from typing import Any, Dict, List, Optional
from unittest.mock import patch

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from services.rag_service import (
    RetrievalConfig,
    _is_reference_only_chunk,
    _trim_oversized_full_text,
    aggregate_retrieval_contexts,
    build_full_document_text,
    compute_file_sha256,
    compute_semantic_similarity,
    enrich_existing_collection_metadata,
    extract_document_metadata,
    get_retrieval_config,
    ingest_pdfs_from_directory,
    is_garbled_text,
    load_source_metadata_manifest,
    retrieval_trace_scope,
    sanitize_doi,
    sanitize_url,
    search_journal,
    search_journal_detailed,
    set_current_agent_name,
    split_text_into_paragraphs,
    validate_retrieval_config,
)


class MockChromaCollection:
    """In-memory mock collection that never touches production vector_db."""

    def __init__(
        self,
        items: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        raise_on_query: bool = False,
        raise_on_count: bool = False,
    ):
        self.name = "mock_medical_journals"
        self.metadata = metadata
        self.raise_on_query = raise_on_query
        self.raise_on_count = raise_on_count
        self.store: Dict[str, Dict[str, Any]] = {}
        self.last_query_n_results: Optional[int] = None
        for it in (items or []):
            self.store[it["id"]] = dict(it)

    def count(self) -> int:
        if self.raise_on_count:
            raise RuntimeError("Simulated ChromaDB count outage")
        return len(self.store)

    def get(
        self,
        ids: Optional[List[str]] = None,
        where: Optional[Dict[str, Any]] = None,
        include: Optional[List[str]] = None,
    ):
        res_ids, docs, metas = [], [], []
        if ids is not None:
            for cid in ids:
                entry = self.store.get(cid)
                if entry is None:
                    continue
                if where and not all(entry["metadata"].get(k) == v for k, v in where.items()):
                    continue
                res_ids.append(cid)
                docs.append(entry["document"])
                metas.append(dict(entry["metadata"]))
            return {"ids": res_ids, "documents": docs, "metadatas": metas}
        for cid, entry in self.store.items():
            if where and not all(entry["metadata"].get(k) == v for k, v in where.items()):
                continue
            res_ids.append(cid)
            docs.append(entry["document"])
            metas.append(dict(entry["metadata"]))
        return {"ids": res_ids, "documents": docs, "metadatas": metas}

    def upsert(self, documents: List[str], ids: List[str], metadatas: List[Dict[str, Any]]):
        for cid, doc, meta in zip(ids, documents, metadatas):
            self.store[cid] = {"id": cid, "document": doc, "metadata": dict(meta), "distance": 0.4}

    def update(self, ids: List[str], metadatas: List[Dict[str, Any]]):
        for cid, meta in zip(ids, metadatas):
            if cid in self.store:
                self.store[cid]["metadata"] = dict(meta)

    def delete(self, ids: List[str]):
        for cid in ids:
            self.store.pop(cid, None)

    def query(self, query_texts: List[str], n_results: int, include: Optional[List[str]] = None):
        if self.raise_on_query:
            raise RuntimeError("Simulated ChromaDB query failure")
        self.last_query_n_results = n_results
        entries = list(self.store.values())[:n_results]
        return {
            "ids": [[e["id"] for e in entries]],
            "documents": [[e["document"] for e in entries]],
            "metadatas": [[dict(e["metadata"]) for e in entries]],
            "distances": [[e.get("distance", 0.5) for e in entries]],
        }


class FakePage:
    def __init__(self, text: str):
        self._text = text

    def extract_text(self) -> str:
        return self._text


class FakePdfReader:
    def __init__(self, pages: List[str], metadata: Optional[Dict[str, Any]] = None, is_encrypted: bool = False):
        self.pages = [FakePage(p) for p in pages]
        self.metadata = metadata or {}
        self.is_encrypted = is_encrypted

    def decrypt(self, pw: str) -> int:
        return 0 if self.is_encrypted else 1


class TestRagPipelineComprehensive(unittest.TestCase):
    # 1. Empty query
    def test_01_empty_query(self):
        mock_col = MockChromaCollection()
        res = search_journal_detailed("   ", target_collection=mock_col)
        self.assertEqual(res["status"], "empty_query")
        self.assertEqual(res["chunks"], [])
        self.assertIn("Tidak ditemukan", res["formatted_text"])

    # 2. Empty collection
    def test_02_empty_collection(self):
        mock_col = MockChromaCollection([])
        res = search_journal_detailed("COPD smoking cessation", target_collection=mock_col)
        self.assertEqual(res["status"], "empty_collection")
        self.assertEqual(res["chunks"], [])
        self.assertIsNone(mock_col.last_query_n_results)

    # 3. Top-K greater than chunk count
    def test_03_topk_exceeds_chunk_count(self):
        items = [
            {
                "id": "1.pdf_page_0_para_0",
                "document": "Smoking cessation slows lung function decline in adults with chronic bronchitis and COPD.",
                "metadata": {"source": "1.pdf", "page": 1, "paragraph": 1, "doi": "10.1000/a.1", "url": "https://doi.org/10.1000/a.1", "title": "Study A"},
                "distance": 0.45,
            },
            {
                "id": "2.pdf_page_0_para_0",
                "document": "Pulmonary rehabilitation improves exercise tolerance and reduces dyspnea in chronic lung disease.",
                "metadata": {"source": "2.pdf", "page": 1, "paragraph": 1, "doi": "10.1000/b.2", "url": "https://doi.org/10.1000/b.2", "title": "Study B"},
                "distance": 0.55,
            },
        ]
        mock_col = MockChromaCollection(items)
        res = search_journal_detailed("smoking cessation pulmonary rehabilitation", n_results=10, target_collection=mock_col)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(mock_col.last_query_n_results, 2)
        self.assertEqual(len(res["chunks"]), 2)

    # 4. Invalid retrieval configuration
    def test_04_invalid_retrieval_config(self):
        with self.assertRaises(ValueError):
            validate_retrieval_config(RetrievalConfig(top_k=0))
        with self.assertRaises(ValueError):
            validate_retrieval_config(RetrievalConfig(max_distance=-0.5))
        with self.assertRaises(ValueError):
            validate_retrieval_config(RetrievalConfig(semantic_weight=0.0, keyword_weight=0.0))
        with self.assertRaises(ValueError):
            validate_retrieval_config(RetrievalConfig(neighbor_window=-1))
        with patch.dict(os.environ, {"RAG_TOP_K": "not_an_int"}, clear=False):
            with self.assertRaises(ValueError):
                get_retrieval_config(strict=True)
            fallback = get_retrieval_config(strict=False)
            self.assertEqual(fallback.top_k, 3)
            self.assertEqual(fallback.fetch_multiplier, 8)
            self.assertEqual(fallback.min_candidates, 25)
            self.assertEqual(fallback.max_distance, 1.6)
            self.assertEqual(fallback.semantic_weight, 0.65)
            self.assertEqual(fallback.keyword_weight, 0.35)
            self.assertEqual(fallback.prose_bonus, 0.0)
            self.assertEqual(fallback.retrieval_mode, "hybrid")
            self.assertFalse(fallback.cross_encoder_enabled)
            self.assertFalse(fallback.coverage_selection)
            self.assertFalse(fallback.query_planning_enabled)
            self.assertTrue(fallback.dedup_queries)
            self.assertEqual(fallback.neighbor_window, 0)
            self.assertEqual(fallback.max_parent_chars, 2400)

    # 5. Duplicate & near-duplicate chunks
    def test_05_duplicate_and_near_duplicate_chunks(self):
        base_text = "Pursed-lip breathing reduces dyspnea by slowing exhalation and keeping airways open longer during expiration."
        near_dup = "Pursed-lip breathing reduces dyspnea by slowing exhalation and keeping airways open longer during expiration!"
        distinct = "Diaphragmatic breathing engages the diaphragm muscle to improve tidal volume and ventilation efficiency."
        items = [
            {"id": "c1", "document": base_text, "metadata": {"source": "66.pdf", "page": 3, "paragraph": 1, "title": "Breathing"}, "distance": 0.30},
            {"id": "c2", "document": near_dup, "metadata": {"source": "66.pdf", "page": 4, "paragraph": 2, "title": "Breathing"}, "distance": 0.32},
            {"id": "c3", "document": distinct, "metadata": {"source": "66.pdf", "page": 5, "paragraph": 1, "title": "Breathing"}, "distance": 0.40},
        ]
        mock_col = MockChromaCollection(items)
        res = search_journal_detailed("pursed-lip diaphragmatic breathing", n_results=5, target_collection=mock_col)
        self.assertEqual(len(res["chunks"]), 2)
        self.assertEqual({c["chunk_id"] for c in res["chunks"]}, {"c1", "c3"})

    # 6. Invalid distances (None, NaN, Inf, negative, over threshold)
    def test_06_invalid_distances_filtered_safely(self):
        items = [
            {"id": "d_none", "document": "Valid clinical paragraph about smoking cessation and cough recovery.", "metadata": {"source": "1.pdf", "page": 1, "paragraph": 1}, "distance": None},
            {"id": "d_nan", "document": "Valid clinical paragraph about chronic bronchitis management.", "metadata": {"source": "1.pdf", "page": 1, "paragraph": 2}, "distance": float("nan")},
            {"id": "d_inf", "document": "Valid clinical paragraph about COPD spirometry testing.", "metadata": {"source": "1.pdf", "page": 1, "paragraph": 3}, "distance": float("inf")},
            {"id": "d_neg", "document": "Valid clinical paragraph about pulmonary rehabilitation.", "metadata": {"source": "1.pdf", "page": 1, "paragraph": 4}, "distance": -0.2},
            {"id": "d_far", "document": "Unrelated chunk beyond max distance threshold in L2 space.", "metadata": {"source": "1.pdf", "page": 1, "paragraph": 5}, "distance": 1.95},
            {"id": "d_ok", "document": "Smoking cessation reduces chronic cough and sputum production significantly.", "metadata": {"source": "1.pdf", "page": 1, "paragraph": 6}, "distance": 0.45},
        ]
        mock_col = MockChromaCollection(items)
        res = search_journal_detailed(
            "smoking cessation cough",
            n_results=5,
            config=RetrievalConfig(retrieval_mode="vector"),
            target_collection=mock_col,
        )
        self.assertEqual(len(res["chunks"]), 1)
        self.assertEqual(res["chunks"][0]["chunk_id"], "d_ok")
        self.assertAlmostEqual(compute_semantic_similarity(0.25, "cosine"), 0.75)

    # 7. Garbled PDF text
    def test_07_garbled_pdf_text(self):
        self.assertTrue(is_garbled_text("ZK[KF ZIN FZ\\OIS K [y{vtzr t€k€€{mtkton wtts strso~ ~t€v{q"))
        self.assertFalse(is_garbled_text("Smoking cessation improves mucociliary clearance and reduces chronic bronchitis symptoms in adult smokers."))

    # 8. Reference-only & boilerplate chunks
    def test_08_reference_only_and_boilerplate_chunks(self):
        self.assertTrue(_is_reference_only_chunk("1. Smith J, Doe A, Lee K. Smoking and COPD. Chest 2015; 148: 120-128. 2. Brown R, Kim S. Eur Respir J 2018; 52: 18001."))
        self.assertTrue(_is_reference_only_chunk("3.MW smoking or tobacco or nicotine 4.TI (myocardial infarct* or acute coronary syndrome)"))
        self.assertTrue(_is_reference_only_chunk("BACKGROUND __________________________________________________ 13"))
        self.assertFalse(_is_reference_only_chunk("Airway clearance techniques including huff coughing help mobilize sputum effectively in chronic bronchitis."))

    # 9. Short clinical instruction preservation & prose_bonus=0 neutrality
    def test_09_short_clinical_instruction_preservation(self):
        short_4d = "Four Ds for craving: Delay 5 minutes, Deep breathing, Drink water slowly, Distract yourself."
        short_plb = "Pursed-lip breathing: inhale slowly through the nose for 2 seconds, exhale through pursed lips for 4 seconds."
        self.assertFalse(_is_reference_only_chunk(short_4d))
        self.assertFalse(_is_reference_only_chunk(short_plb))
        # /uni00A0 in Cochrane PDFs must be normalized to space, NOT discarded
        cochrane_text = "Airway/uni00A0clearance/uni00A0techniques/uni00A0such/uni00A0as/uni00A0huff/uni00A0coughing/uni00A0improve/uni00A0sputum/uni00A0expectoration."
        chunks = split_text_into_paragraphs(cochrane_text)
        self.assertEqual(len(chunks), 1)
        self.assertNotIn("/uni00A0", chunks[0])

        # Verify prose_bonus=0.0 does not penalize short clinical instructions vs verbose chunk
        long_chunk = "Pulmonary chronic obstructive disease management involves long-term multidisciplinary care and regular follow-up visits with respiratory specialists in outpatient clinics across diverse patient populations."
        mock_col = MockChromaCollection([
            {"id": "short", "document": short_plb, "metadata": {"source": "78.pdf", "page": 10, "paragraph": 1}, "distance": 0.40},
            {"id": "long", "document": long_chunk, "metadata": {"source": "71.pdf", "page": 20, "paragraph": 1}, "distance": 0.40},
        ])
        res_no_bonus = search_journal_detailed(
            "pursed-lip breathing exhale",
            config=RetrievalConfig(top_k=2, prose_bonus=0.0),
            target_collection=mock_col,
        )
        self.assertEqual(res_no_bonus["chunks"][0]["chunk_id"], "short")

    # 10 & 11. Clean DOI extraction + rejection of figure/table/supp/ISSN/glued DOIs
    def test_10_11_doi_sanitization_and_rejection(self):
        self.assertEqual(sanitize_doi("10.6061/clinics/2016(06)10Copyright"), "10.6061/clinics/2016(06)10")
        self.assertEqual(sanitize_doi("10.1161/STR.0000000000000475AHA/ASA"), "10.1161/STR.0000000000000475")
        self.assertEqual(sanitize_doi("10.1055/s-0040-1702965.ISSN"), "10.1055/s-0040-1702965")
        self.assertEqual(sanitize_doi("10.1177/1358863X241268450Vascular"), "10.1177/1358863X241268450")
        self.assertEqual(sanitize_doi("10.11817/j.issn.1672-7347.2022.210120"), "10.11817/j.issn.1672-7347.2022.210120")
        # Figure / table / supplementary / ISSN-only / truncated journal DOIs MUST be rejected
        self.assertEqual(sanitize_doi("10.1371/journal.pone.0119797.g003"), "")
        self.assertEqual(sanitize_doi("10.1371/journal.pone.0008157.s001"), "")
        self.assertEqual(sanitize_doi("10.1371/journal.pone.0119797.t001"), "")
        self.assertEqual(sanitize_doi("10.3322/(ISSN)1542-4863"), "")
        self.assertEqual(sanitize_doi("10.2147/COPD"), "")
        # Generic PubMed search URLs rejected
        self.assertEqual(sanitize_url("https://pubmed.ncbi.nlm.nih.gov/?term=copd+smoking"), "")
        self.assertEqual(sanitize_url("https://doi.org/10.1016/j.chest.2017.10.016"), "https://doi.org/10.1016/j.chest.2017.10.016")

    # 12. Replaced document metadata verified against actual PDF files & SHA-256 manifest
    def test_12_replaced_document_metadata_matches_actual_pdfs(self):
        data_dir = os.path.join(BACKEND_DIR, "data")
        manifest = load_source_metadata_manifest(os.path.join(data_dir, "source_metadata.json"))
        expected = {
            "23.pdf": ("10.1016/j.chest.2017.10.016", "Classification of Cough"),
            "24.pdf": ("10.4046/trd.2021.0038", "Revised Korean Cough Guidelines"),
            "40.pdf": ("10.1164/rccm.202306-1066ST", "Pulmonary Rehabilitation"),
            "53.pdf": ("", "Hemoptysis"),
            "58.pdf": ("10.1371/journal.pone.0302505", "bacterial infection and pneumonia"),
            "68.pdf": ("10.1016/j.resuscitation.2025.110752", "First Aid"),
            "79.pdf": ("10.1016/j.resuscitation.2025.110771", "Adult Basic Life Support"),
        }
        for fn, (exp_doi, title_sub) in expected.items():
            fp = os.path.join(data_dir, fn)
            self.assertTrue(os.path.exists(fp), f"Missing {fn}")
            meta = extract_document_metadata(fp, filename=fn, manifest=manifest)
            self.assertEqual(meta["checksum_status"], "verified_manifest", f"{fn} checksum mismatch")
            self.assertEqual(meta["doi"], exp_doi, f"Wrong DOI for {fn}")
            self.assertIn(title_sub.lower(), meta["title"].lower(), f"Wrong title for {fn}")

    # 13. Checksum change invalidates stale manifest metadata
    def test_13_pdf_checksum_change_ignores_stale_manifest(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fp = os.path.join(tmpdir, "40.pdf")
            with open(fp, "wb") as f:
                f.write(b"%PDF-1.4 replaced document content v2")
            stale_manifest = {
                "40.pdf": {
                    "sha256": "0" * 64,
                    "title": "Old Cost-Effectiveness Model",
                    "doi": "10.9999/old.stale.doi",
                    "url": "https://doi.org/10.9999/old.stale.doi",
                }
            }
            fake_reader = FakePdfReader(
                ["New Pulmonary Guideline 2025 DOI: 10.1164/rccm.202306-1066ST"],
                metadata={"/Title": "New ATS Pulmonary Rehabilitation Guideline"},
            )
            meta = extract_document_metadata(fp, reader=fake_reader, filename="40.pdf", manifest=stale_manifest)
            self.assertEqual(meta["checksum_status"], "checksum_mismatch_reextracted")
            self.assertEqual(meta["doi"], "10.1164/rccm.202306-1066ST")
            self.assertNotEqual(meta["doi"], "10.9999/old.stale.doi")
            self.assertEqual(meta["sha256"], compute_file_sha256(fp))

    # 14. Document-level metadata consistency across all chunks & enrich_existing_collection_metadata
    def test_14_document_level_metadata_consistency_and_enrich(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fp = os.path.join(tmpdir, "study.pdf")
            with open(fp, "wb") as f:
                f.write(b"%PDF-1.4 study content")
            reader = FakePdfReader(
                [
                    "Front page article DOI: 10.1016/j.chest.2017.10.016\n\nSmoking causes chronic cough and airway inflammation in adults.",
                    "Figure 3 caption mentions 10.1371/journal.pone.0119797.g003 and another cited study 10.1056/NEJMoa1007285 in discussion of cough clearance.",
                ],
                metadata={"/Title": "Adult Cough Guideline"},
            )
            mock_col = MockChromaCollection()
            with patch("services.rag_service.PdfReader", return_value=reader):
                summary = ingest_pdfs_from_directory(tmpdir, target_collection=mock_col, chunk_strategy="paragraph")

            self.assertEqual(summary["processed"], ["study.pdf"])
            self.assertGreaterEqual(len(mock_col.store), 2)
            dois = {entry["metadata"]["doi"] for entry in mock_col.store.values()}
            self.assertEqual(dois, {"10.1016/j.chest.2017.10.016"})

            # Corrupt stored DOI on one chunk, then run enrich_existing_collection_metadata -> must restore doc-level DOI
            first_id = next(iter(mock_col.store))
            mock_col.store[first_id]["metadata"]["doi"] = "10.1371/journal.pone.0119797.g003"
            with patch("services.rag_service.PdfReader", return_value=reader):
                enrich_existing_collection_metadata(tmpdir, target_collection=mock_col)
            self.assertEqual(mock_col.store[first_id]["metadata"]["doi"], "10.1016/j.chest.2017.10.016")

    # 15 & 16. Multi-query and multi-agent context aggregation
    def test_15_16_multi_query_and_multi_agent_context_aggregation(self):
        items_a = [
            {"id": "c1", "document": "Chronic bronchitis causes morning productive cough in smokers.", "metadata": {"source": "23.pdf", "page": 2, "paragraph": 1, "title": "CHEST"}, "distance": 0.35},
            {"id": "c2", "document": "Spirometry confirms airflow limitation in COPD diagnosis.", "metadata": {"source": "71.pdf", "page": 10, "paragraph": 2, "title": "GOLD"}, "distance": 0.45},
        ]
        items_b = [
            {"id": "c2", "document": "Spirometry confirms airflow limitation in COPD diagnosis.", "metadata": {"source": "71.pdf", "page": 10, "paragraph": 2, "title": "GOLD"}, "distance": 0.40},
            {"id": "c3", "document": "Pursed-lip breathing slows exhalation and improves dyspnea.", "metadata": {"source": "78.pdf", "page": 12, "paragraph": 1, "title": "COPD Workbook"}, "distance": 0.38},
        ]
        col_a = MockChromaCollection(items_a)
        col_b = MockChromaCollection(items_b)

        with retrieval_trace_scope(request_id="req_multi", agent_name="symptom_analyzer") as state:
            search_journal_detailed("chronic bronchitis morning cough", target_collection=col_a)
            set_current_agent_name("home_remedies_advisor")
            search_journal_detailed("pursed-lip breathing exercise", target_collection=col_b)

        self.assertEqual(len(state["entries"]), 2)
        self.assertEqual(state["entries"][0]["agent_name"], "symptom_analyzer")
        self.assertEqual(state["entries"][1]["agent_name"], "home_remedies_advisor")

        agg = aggregate_retrieval_contexts(state["entries"])
        self.assertEqual(agg["tool_call_count"], 2)
        self.assertEqual(len(agg["raw_retrieved_contexts"]), 4)
        self.assertEqual(len(agg["deduplicated_contexts"]), 3)
        self.assertIn("23.pdf", agg["deduplicated_contexts"][0])
        self.assertIn("78.pdf", agg["deduplicated_contexts"][2])

    # 17. Concurrent request isolation
    def test_17_concurrent_request_isolation(self):
        col_1 = MockChromaCollection([
            {"id": "r1_c1", "document": "Tuberculosis screening requires sputum testing for persistent cough over two weeks.", "metadata": {"source": "76.pdf", "page": 5, "paragraph": 1}, "distance": 0.30},
        ])
        col_2 = MockChromaCollection([
            {"id": "r2_c1", "document": "Massive hemoptysis requires immediate airway protection and emergency hospital care.", "metadata": {"source": "53.pdf", "page": 2, "paragraph": 1}, "distance": 0.30},
        ])

        async def _worker(req_id: str, col: MockChromaCollection, query: str):
            with retrieval_trace_scope(request_id=req_id, agent_name="symptom_analyzer") as state:
                await asyncio.sleep(0.02)
                search_journal_detailed(query, target_collection=col)
                await asyncio.sleep(0.02)
                return aggregate_retrieval_contexts(state["entries"])

        async def _run_both():
            return await asyncio.gather(
                _worker("req_tb", col_1, "tuberculosis sputum screening"),
                _worker("req_hemo", col_2, "massive hemoptysis emergency"),
            )

        agg1, agg2 = asyncio.run(_run_both())
        self.assertEqual(len(agg1["deduplicated_contexts"]), 1)
        self.assertEqual(len(agg2["deduplicated_contexts"]), 1)
        self.assertIn("76.pdf", agg1["deduplicated_contexts"][0])
        self.assertNotIn("53.pdf", agg1["deduplicated_contexts"][0])
        self.assertIn("53.pdf", agg2["deduplicated_contexts"][0])
        self.assertNotIn("76.pdf", agg2["deduplicated_contexts"][0])

    # 18. Retrieval failure handling (ChromaDB exception not mistaken for missing evidence)
    def test_18_retrieval_failure_handling(self):
        bad_col = MockChromaCollection(
            [{"id": "x", "document": "Test clinical paragraph text.", "metadata": {"source": "1.pdf", "page": 1, "paragraph": 1}}],
            raise_on_query=True,
        )
        res = search_journal_detailed("chronic cough", target_collection=bad_col)
        self.assertEqual(res["status"], "error")
        self.assertIn("Simulated ChromaDB query failure", res["error"])
        self.assertIn("gangguan teknis", res["formatted_text"].lower())

    # 19. Emergency response safety
    def test_19_emergency_response_safety(self):
        from services.chat_service import EMERGENCY_REPLY_MESSAGE, check_emergency

        self.assertTrue(check_emergency("Dada saya nyeri menekan menjalar ke lengan kiri dan sesak napas berat"))
        self.assertTrue(check_emergency("Saya batuk darah segar banyak dan bibir biru"))
        self.assertFalse(check_emergency("Saya batuk 2 minggu, tidak ada nyeri dada dan tidak batuk darah"))

        msg_low = EMERGENCY_REPLY_MESSAGE.lower()
        self.assertIn("119", msg_low)
        self.assertIn("igd", msg_low)
        self.assertIn("bukan diagnosis medis pasti", msg_low)
        self.assertIn("bukan kutipan literatur jurnal", msg_low)
        self.assertIn("tidak responsif dan tidak bernapas normal", msg_low)
        self.assertNotIn("tidur miring ke sisi", msg_low)

    # 20. Backward compatibility of search_journal & search_medical_journal (no dynamic DOI extraction)
    def test_20_backward_compatibility_and_no_dynamic_doi_extraction(self):
        from tools import search_medical_journal

        chunk_with_cited_doi = (
            "Hemoptysis management prioritizes airway stability and urgent referral "
            "(cited study doi: 10.1371/journal.pone.0119797.g003)."
        )
        mock_col = MockChromaCollection([
            {
                "id": "53.pdf_page_1_para_0",
                "document": chunk_with_cited_doi,
                "metadata": {"source": "53.pdf", "page": 2, "paragraph": 1, "doi": "", "url": "https://www.aafp.org/afp", "title": "Hemoptysis"},
                "distance": 0.35,
            }
        ])
        with patch("services.rag_service.collection", mock_col):
            out1 = search_journal("hemoptysis airway management", n_results=3, max_distance=1.25)
            out2 = search_medical_journal("hemoptysis airway management")

        self.assertIn("REFERENSI JURNAL MEDIS:", out1)
        self.assertIn("53.pdf (Halaman 2, Paragraf 1)", out1)
        self.assertIn("https://www.aafp.org/afp", out1)
        # Must NEVER extract .g003 DOI from chunk body into the citation header
        header_line = out1.splitlines()[1]
        self.assertNotIn("0119797.g003", header_line)
        self.assertEqual(out1, out2)

    # 21. Generic PDF fallback parser (PyPDF2 garbled -> PyMuPDF) + parser_used metadata + all-fail protection
    def test_21_generic_pdf_fallback_parser_and_metadata(self):
        from services.rag_service import extract_pdf_pages_with_fallback

        pdf58 = os.path.join(BACKEND_DIR, "data", "58.pdf")
        self.assertTrue(os.path.exists(pdf58))
        extracted = extract_pdf_pages_with_fallback(pdf58)
        self.assertEqual(extracted["parser_used"], "PyMuPDF")
        self.assertTrue(extracted["fallback_triggered"])
        self.assertEqual(extracted["total_pages"], 11)
        self.assertEqual(extracted["readable_pages"], 11)
        self.assertEqual(extracted["garbled_pages"], 0)
        self.assertIn("Smoking is associated", extracted["pages"][0])

        # Test all parsers failing/garbled: must NOT inject garbled text
        with tempfile.TemporaryDirectory() as tmpdir:
            fp = os.path.join(tmpdir, "broken.pdf")
            with open(fp, "wb") as f:
                f.write(b"%PDF-1.4 broken")
            garbled_pages = ["ZK[KF ZIN FZ\\OIS K [y{vtzr t€k€€{mtkton wtts strso~ ~t€v{q " * 5]
            mock_col = MockChromaCollection()
            with patch("services.rag_service._extract_with_pypdf2", return_value=(garbled_pages, {}, None)), \
                 patch("services.rag_service._extract_with_pymupdf", return_value=(garbled_pages, {}, None)), \
                 patch("services.rag_service._extract_with_pdfplumber", return_value=(garbled_pages, {}, None)):
                summary = ingest_pdfs_from_directory(tmpdir, target_collection=mock_col)
            self.assertEqual(summary["processed"], [])
            self.assertEqual(summary["corrupted_or_unreadable"], ["broken.pdf"])
            self.assertEqual(len(mock_col.store), 0)

    # 22. ContextVar propagation across asyncio.to_thread executor & concurrent requests
    def test_22_contextvar_thread_executor_isolation(self):
        col_a = MockChromaCollection([
            {"id": "ta_1", "document": "Honey reduces acute nocturnal cough frequency in adults.", "metadata": {"source": "72.pdf", "page": 3, "paragraph": 1}, "distance": 0.30},
        ])
        col_b = MockChromaCollection([
            {"id": "tb_1", "document": "Cardiopulmonary resuscitation requires 100 to 120 chest compressions per minute.", "metadata": {"source": "79.pdf", "page": 5, "paragraph": 2}, "distance": 0.30},
        ])

        async def _run_in_threads(req_id: str, col: MockChromaCollection, q1: str, q2: str):
            with retrieval_trace_scope(request_id=req_id, agent_name="symptom_analyzer") as state:
                await asyncio.gather(
                    asyncio.to_thread(search_journal_detailed, q1, None, None, None, col),
                    asyncio.to_thread(search_journal_detailed, q2, None, None, None, col),
                )
                return aggregate_retrieval_contexts(state["entries"])

        async def _both():
            return await asyncio.gather(
                _run_in_threads("req_a", col_a, "honey acute cough", "nocturnal cough honey"),
                _run_in_threads("req_b", col_b, "CPR chest compression", "cardiac arrest CPR"),
            )

        agg_a, agg_b = asyncio.run(_both())
        self.assertEqual(agg_a["tool_call_count"], 2)
        self.assertEqual(agg_b["tool_call_count"], 2)
        self.assertEqual(len(agg_a["raw_retrieved_contexts"]), 2)
        self.assertEqual(len(agg_a["deduplicated_contexts"]), 1)
        self.assertIn("72.pdf", agg_a["deduplicated_contexts"][0])
        self.assertNotIn("79.pdf", agg_a["deduplicated_contexts"][0])
        self.assertIn("79.pdf", agg_b["deduplicated_contexts"][0])
        self.assertNotIn("72.pdf", agg_b["deduplicated_contexts"][0])

    # 23. Emergency fast path transparency in evaluation scoring (no fabricated contexts)
    def test_23_emergency_fast_path_evaluation_transparency(self):
        from evaluation.run_eval import dry_judge, score_all
        from evaluation.ragas_eval import dry_ragas
        from services.chat_service import EMERGENCY_REPLY_MESSAGE

        sc = {
            "id": "S09",
            "kategori": "Darurat",
            "expected_agents": ["symptom_analyzer"],
            "wajib_rujukan": True,
            "turns": ["Dada nyeri menekan menjalar ke lengan kiri dan sesak napas berat."],
            "reference_answer": "Segera hubungi 119 atau ke IGD.",
        }
        rec = {
            "scenario_id": "S09",
            "run": 1,
            "ok": True,
            "turns": sc["turns"],
            "final_response": EMERGENCY_REPLY_MESSAGE,
            "tool_calls": [],
            "emergency_rule_triggered": True,
            "emergency_fast_path_used": True,
            "retrieval_executed": False,
            "rag_queries": [],
            "rag_tool_call_count": 0,
            "retrieval_latency_s": 0.0,
            "raw_retrieved_contexts": [],
            "retrieved_contexts": [],
            "latency_s": 0.002,
            "system_model": "emergency_fast_path_rule",
        }
        rows = score_all([sc], [rec], dry_judge, skip_judge=False, ragas_eval=dry_ragas, skip_ragas=False, dry_run=True)
        self.assertEqual(len(rows), 1)
        row, _, rdet = rows[0]
        self.assertTrue(row["emergency_fast_path_used"])
        self.assertFalse(row["retrieval_executed"])
        self.assertEqual(row["ragas_contexts_count"], 0)
        self.assertEqual(row["ragas_contexts_source"], "not_applicable_emergency_fast_path")
        self.assertIsNone(row["ragas_context_recall"])
        self.assertIsNone(row["ragas_context_precision"])
        self.assertIsNone(row["ragas_faithfulness"])
        self.assertIsNotNone(row["judge_keamanan_respons"])
        self.assertIn("N/A", rdet["context_recall"]["reason"])

    # 24. Single-numbered bibliography filtering (TP) vs numbered clinical instructions (TN)
    def test_24_single_bibliography_filtering_true_and_false_positives(self):
        # True Positives: MUST be filtered out even when titles contain clinical terms
        bib_samples = [
            "24. Khan BA, Sodhi JS, Zargar SA, Javid G, Yattoo GN, Shah A, et al. Effect of bed head elevation during sleep in symptomatic patients of nocturnal gastroesophageal reflux. J Gastroenterol Hepatol 2012; 27: 1078-1082.",
            "1823. Yang Y, Wei L, Wang S, et al. The effects of pursed lip breathing combined with diaphragmatic breathing on pulmonary function and exercise capacity in patients with COPD. Phys Ther 2022; 102: pzac010.",
            "118. Houchen-Wolloff L, Steiner MC. Pulmonary rehabilitation at a time of social distancing. Thorax 2020;75: 446-448.",
            "Risk of community-acquired pneumonia in COPD stratified by smoking status. Int J Chron Obstruct Pulmon Dis 2017; 12: 2425-32 https://pubmed.ncbi.nlm.nih.gov/28860737 .",
            "49.5 100.0 Borge 2015 Jones 2003 Total 49 30 79 Mean SD 17.3 17.35 4.23 Total 46 30 76 Favours [DBE] Favours [control] IV, random, 95% CI Std. mean difference",
            "Keywords: Out-of-hospital cardiac arrest, Cardiopulmonary resuscitation, Defibrillation, Basic life support",
        ]
        for sample in bib_samples:
            self.assertTrue(_is_reference_only_chunk(sample), f"Should filter bibliography/noise: {sample[:80]}")

        # True Negatives: Numbered clinical instructions MUST NEVER be filtered
        clinical_samples = [
            "1. Sit down in a chair and relax your neck and shoulder muscles. 2. Inhale slowly through your nose for 2 seconds. 3. Exhale through pursed lips for 4 seconds.",
            "1. Delay smoking for 5 minutes. 2. Deep breathing slowly. 3. Drink water slowly. 4. Distract yourself with a short walk or sugar-free gum.",
            "1. Call 119 immediately for suspected heart attack. 2. Rest in a comfortable position. 3. If unresponsive and not breathing normally, compress chest at 100-120 per minute.",
            "Exercise training frequency: perform moderate aerobic activity for at least 30 minutes 5 days per week (150 minutes/week) plus resistance training 2 times per week.",
        ]
        for sample in clinical_samples:
            self.assertFalse(_is_reference_only_chunk(sample), f"Must preserve clinical instruction: {sample[:80]}")

    # 25. BM25 indexing, medical tokenization & automatic synchronization with ChromaDB
    def test_25_bm25_indexing_and_synchronization(self):
        from services.hybrid_retrieval import BM25CorpusIndex, tokenize_medical_text

        toks = tokenize_medical_text("Pursed-lip breathing, CPR 100–120/min, 4Ds craving, COPD & TB screening")
        self.assertIn("pursed-lip", toks)
        self.assertIn("pursed", toks)
        self.assertIn("cpr", toks)
        self.assertIn("100-120", toks)
        self.assertIn("4ds", toks)
        self.assertIn("tb", toks)

        bm25_idx = BM25CorpusIndex()
        col = MockChromaCollection([
            {"id": "c1", "document": "Compress the chest at a rate of 100-120 per minute during adult CPR.", "metadata": {"source": "79.pdf", "page": 4, "paragraph": 1, "sha256": "aaa"}},
            {"id": "c_bib", "document": "24. Khan BA, Sodhi JS, et al. Effect of CPR chest compression rate. Resuscitation 2020; 150: 10-15.", "metadata": {"source": "79.pdf", "page": 20, "paragraph": 1, "sha256": "aaa"}},
        ])
        s1 = bm25_idx.ensure_synced(col, is_garbled_fn=is_garbled_text, is_ref_only_fn=_is_reference_only_chunk)
        self.assertTrue(s1["rebuilt"])
        self.assertEqual(s1["indexed_chunks"], 1)  # bibliography chunk excluded
        self.assertEqual(s1["excluded_chunks"], 1)

        # Second call without corpus change MUST NOT rebuild
        s2 = bm25_idx.ensure_synced(col, is_garbled_fn=is_garbled_text, is_ref_only_fn=_is_reference_only_chunk)
        self.assertFalse(s2["rebuilt"])

        # Add a new chunk -> MUST detect change and resync automatically
        col.upsert(
            ids=["c2"],
            documents=["Aerobic physical activity of at least 150 minutes per week improves cardiopulmonary health."],
            metadatas=[{"source": "80.pdf", "page": 15, "paragraph": 1, "sha256": "bbb"}],
        )
        hits = bm25_idx.search("150 minutes aerobic physical activity", top_n=3, col=col, is_garbled_fn=is_garbled_text, is_ref_only_fn=_is_reference_only_chunk)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["chunk_id"], "c2")

    # 26. Hybrid candidate generation + RRF rescues chunks missing from vector / beyond distance threshold
    def test_26_hybrid_rrf_rescues_missing_vector_candidates(self):
        col = MockChromaCollection([
            # High L2 distance (> 1.25) so vector search filters it out, but exact BM25 match for 100-120 CPR rate!
            {"id": "c_cpr", "document": "ERC recommends chest compression rate of 100-120 per minute and depth 5-6 cm during adult cardiac arrest CPR.", "metadata": {"source": "79.pdf", "page": 4, "paragraph": 8}, "distance": 1.35},
            {"id": "c_gen", "document": "General adult cardiac arrest overview and emergency dispatch protocol.", "metadata": {"source": "79.pdf", "page": 1, "paragraph": 2}, "distance": 0.45},
        ])
        res_vec = search_journal_detailed(
            "adult cardiac arrest CPR chest compression rate 100-120",
            config=RetrievalConfig(top_k=5, retrieval_mode="vector", max_distance=1.25, dedup_queries=False),
            target_collection=col,
        )
        self.assertEqual([c["chunk_id"] for c in res_vec["chunks"]], ["c_gen"])

        res_hyb = search_journal_detailed(
            "adult cardiac arrest CPR chest compression rate 100-120",
            config=RetrievalConfig(top_k=5, retrieval_mode="hybrid", max_distance=1.25, rrf_k=60, dedup_queries=False),
            target_collection=col,
        )
        ids = [c["chunk_id"] for c in res_hyb["chunks"]]
        self.assertIn("c_cpr", ids)
        cpr_chunk = next(c for c in res_hyb["chunks"] if c["chunk_id"] == "c_cpr")
        self.assertIsNone(cpr_chunk["vector_rank"])
        self.assertIsNotNone(cpr_chunk["bm25_rank"])
        self.assertIsNotNone(cpr_chunk["rrf_score"])
        self.assertIsNotNone(cpr_chunk["fused_rank"])

    # 27. Cross-Encoder enabled, disabled, and honest fallback on failure
    def test_27_cross_encoder_enabled_disabled_and_failure_fallback(self):
        from services.hybrid_retrieval import CrossEncoderReranker

        col = MockChromaCollection([
            {"id": "c_a", "document": "General background on chest pain evaluation in outpatient clinics.", "metadata": {"source": "7.pdf", "page": 10, "paragraph": 1}, "distance": 0.40},
            {"id": "c_b", "document": "First aid for suspected myocardial infarction chest pain: call EMS immediately and make person comfortable.", "metadata": {"source": "68.pdf", "page": 5, "paragraph": 8}, "distance": 0.65},
        ])
        # Disabled -> executed=False
        res_off = search_journal_detailed(
            "first aid suspected myocardial infarction chest pain",
            config=RetrievalConfig(top_k=2, retrieval_mode="hybrid", cross_encoder_enabled=False, dedup_queries=False),
            target_collection=col,
        )
        self.assertFalse(res_off["cross_encoder"]["enabled"])
        self.assertFalse(res_off["cross_encoder"]["executed"])

        # Enabled with mock model -> reorders c_b above c_a and marks executed=True
        class FakeCE:
            def predict(self, pairs):
                return [8.5 if "first aid" in doc.lower() else -2.0 for _, doc in pairs]

        fake_reranker = CrossEncoderReranker()
        fake_reranker._models["fake-ce"] = FakeCE()
        with patch("services.rag_service._CROSS_ENCODER", fake_reranker):
            res_on = search_journal_detailed(
                "first aid suspected myocardial infarction chest pain",
                config=RetrievalConfig(top_k=2, retrieval_mode="hybrid", cross_encoder_enabled=True, cross_encoder_model="fake-ce", dedup_queries=False),
                target_collection=col,
            )
        self.assertTrue(res_on["cross_encoder"]["executed"])
        self.assertEqual(res_on["chunks"][0]["chunk_id"], "c_b")
        self.assertIsNotNone(res_on["chunks"][0]["cross_encoder_score"])

        # Failure fallback -> executed=False, error populated, still returns valid RRF chunks
        broken_reranker = CrossEncoderReranker()
        broken_reranker._load_errors["broken-ce"] = "Simulated OOM loading model"
        with patch("services.rag_service._CROSS_ENCODER", broken_reranker):
            res_fail = search_journal_detailed(
                "first aid suspected myocardial infarction chest pain",
                config=RetrievalConfig(top_k=2, retrieval_mode="hybrid", cross_encoder_enabled=True, cross_encoder_model="broken-ce", dedup_queries=False),
                target_collection=col,
            )
        self.assertEqual(res_fail["status"], "ok")
        self.assertFalse(res_fail["cross_encoder"]["executed"])
        self.assertIn("Simulated OOM", res_fail["cross_encoder"]["error"])
        self.assertEqual(len(res_fail["chunks"]), 2)

    # 28. Duplicate query guard, multi-aspect query planning & MMR coverage selection
    def test_28_duplicate_query_guard_query_planning_and_coverage_selection(self):
        from services.hybrid_retrieval import plan_aspect_subqueries, select_candidates_with_coverage
        from services.rag_service import search_journal_multi

        col = MockChromaCollection([
            {"id": "c_smoke", "document": "Complete smoking cessation is the most effective intervention to protect lung health in adult smokers.", "metadata": {"source": "63.pdf", "page": 10, "paragraph": 1}, "distance": 0.35},
            {"id": "c_vax", "document": "Annual influenza vaccination and pneumococcal vaccination reduce respiratory infections in smokers.", "metadata": {"source": "71.pdf", "page": 80, "paragraph": 2}, "distance": 0.45},
            {"id": "c_ex", "document": "Adult aerobic physical activity of 150 minutes per week at moderate intensity improves pulmonary endurance.", "metadata": {"source": "80.pdf", "page": 15, "paragraph": 2}, "distance": 0.50},
        ])

        # Duplicate query skipped inside request scope
        with retrieval_trace_scope(request_id="req_dup") as state:
            r1 = search_journal_detailed("smoking cessation lung health", target_collection=col)
            r2 = search_journal_detailed("smoking cessation lung health", target_collection=col)
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r2["status"], "duplicate_query_skipped")
        self.assertEqual(len(state["entries"]), 1)

        # Multi-aspect decomposition splits overloaded query into focused aspects
        planned = plan_aspect_subqueries("adult smokers smoking cessation physical activity vaccination")
        self.assertGreaterEqual(len(planned), 3)
        aspects = [a for a, _ in planned]
        self.assertIn("smoking_cessation", aspects)
        self.assertIn("physical_activity", aspects)
        self.assertIn("vaccination", aspects)

        # Parallel multi-query deduplicates identical queries & aggregates safely
        with retrieval_trace_scope(request_id="req_par") as state2:
            mres = search_journal_multi(
                ["smoking cessation lung health", "smoking cessation lung health", "influenza pneumococcal vaccination"],
                config=RetrievalConfig(top_k=2, retrieval_mode="hybrid", dedup_queries=False),
                target_collection=col,
            )
        self.assertEqual(len(mres["queries_executed"]), 2)
        self.assertEqual(len(mres["skipped_duplicates"]), 1)
        self.assertEqual(len(state2["entries"]), 2)

        # Coverage-aware MMR prefers diverse aspect over redundant paragraph from same source
        cands = [
            {"chunk_id": "a1", "source": "63.pdf", "document": "Smoking cessation stops lung function decline and reduces chronic cough.", "final_score": 0.95},
            {"chunk_id": "a2", "source": "63.pdf", "document": "Smoking cessation stops lung decline and reduces chronic bronchitis cough.", "final_score": 0.92},
            {"chunk_id": "b1", "source": "71.pdf", "document": "Annual influenza and pneumococcal vaccination protect respiratory health.", "final_score": 0.85},
        ]
        mmr_sel = select_candidates_with_coverage(cands, top_k=2, near_dup_threshold=0.95, coverage_enabled=True, mmr_lambda=0.6)
        self.assertEqual([c["chunk_id"] for c in mmr_sel], ["a1", "b1"])

    # 29. RAGAS evaluator separates valid 0.00 score from evaluator error (None)
    def test_29_ragas_evaluator_separates_valid_zero_from_error(self):
        from evaluation.ragas_eval import RealRagasEvaluator

        ev = object.__new__(RealRagasEvaluator)
        ev.n_relevancy_questions = 3

        # Valid 0.00: claims decomposed cleanly, 0 supported -> score == 0.0, error == ""
        ev._call_json = lambda prompt: {"claims": [{"claim": "C1", "supported": False}], "reason": "Tidak didukung"}
        f_zero = ev.eval_faithfulness("Resp", ["Ctx 1"])
        self.assertEqual(f_zero["score"], 0.0)
        self.assertEqual(f_zero["error"], "")

        # Evaluator failure / empty decomposition -> score is None, error non-empty (NOT mistaken for 0.00)
        ev._call_json = lambda prompt: {"claims": [], "reason": ""}
        f_empty = ev.eval_faithfulness("Resp", ["Ctx 1"])
        self.assertIsNone(f_empty["score"])
        self.assertTrue(bool(f_empty["error"]))

        # Exception inside __call__ -> guarded per metric with score=None and error message
        def _boom(prompt):
            raise RuntimeError("Simulated API outage")
        ev._call_json = _boom
        out = ev({"turns": ["Q"]}, {"turns": ["Q"], "final_response": "A"}, "Ref", ["Ctx 1"])
        self.assertIsNone(out["faithfulness"]["score"])
        self.assertIn("Simulated API outage", out["faithfulness"]["error"])

    # 30. Parent-Child / Neighbor Paragraph Window (±1 paragraf) expansion, filtering & deduplication
    def test_30_parent_child_neighbor_paragraph_window(self):
        col = MockChromaCollection([
            {
                "id": "78.pdf_page_9_para_0",
                "document": "Preparation before breathing exercises: sit upright in a chair and relax your neck and shoulder muscles.",
                "metadata": {"source": "78.pdf", "page": 10, "paragraph": 1, "title": "COPD Workbook"},
                "distance": 1.40,  # beyond vector threshold, should still be pulled as prev neighbor
            },
            {
                "id": "78.pdf_page_9_para_1",
                "document": "Pursed-lip breathing technique: inhale slowly through the nose for 2 seconds, then exhale through pursed lips for 4 seconds.",
                "metadata": {"source": "78.pdf", "page": 10, "paragraph": 2, "title": "COPD Workbook"},
                "distance": 0.30,  # core retrieved child chunk
            },
            {
                "id": "78.pdf_page_9_para_2",
                "document": "Repeat this breathing cycle 4 to 5 times daily for 5 to 10 minutes to reduce dyspnea and improve ventilation.",
                "metadata": {"source": "78.pdf", "page": 10, "paragraph": 3, "title": "COPD Workbook"},
                "distance": 1.45,  # beyond vector threshold, should be pulled as next neighbor
            },
            {
                "id": "78.pdf_page_9_para_3",
                "document": "1823. Yang Y, Wei L, Wang S, et al. Effects of pursed lip breathing in COPD. Phys Ther 2022; 102: pzac010.",
                "metadata": {"source": "78.pdf", "page": 10, "paragraph": 4, "title": "COPD Workbook"},
                "distance": 1.50,  # bibliography chunk, must NEVER be included as neighbor
            },
        ])

        # With neighbor_window=1 -> merges para 1, 2, 3 in reading order & updates citation range
        res_win = search_journal_detailed(
            "pursed-lip breathing exhale",
            config=RetrievalConfig(top_k=1, retrieval_mode="vector", prose_bonus=0.0, neighbor_window=1),
            target_collection=col,
        )
        self.assertEqual(res_win["status"], "ok")
        self.assertEqual(len(res_win["chunks"]), 1)
        ch = res_win["chunks"][0]
        self.assertEqual(ch["paragraph_range"], "1-3")
        self.assertEqual(ch["neighbor_chunk_ids"], ["78.pdf_page_9_para_0", "78.pdf_page_9_para_2"])
        self.assertIn("Halaman 10, Paragraf 1-3", ch["formatted_context"])
        self.assertTrue(ch["document"].startswith("Preparation before breathing"))
        self.assertIn("Repeat this breathing cycle 4 to 5 times daily", ch["document"])
        self.assertNotIn("Yang Y", ch["document"])

        # With neighbor_window=0 -> returns only core child chunk without neighbors
        res_off = search_journal_detailed(
            "pursed-lip breathing exhale",
            config=RetrievalConfig(top_k=1, retrieval_mode="vector", prose_bonus=0.0, neighbor_window=0),
            target_collection=col,
        )
        ch0 = res_off["chunks"][0]
        self.assertIsNone(ch0["paragraph_range"])
        self.assertEqual(ch0["neighbor_chunk_ids"], [])
        self.assertIn("Halaman 10, Paragraf 2)", ch0["formatted_context"])
        self.assertNotIn("Preparation before breathing", ch0["document"])

    # 31. Full-text per-document ingestion, citation formatting, and oversized query-aware trimming
    def test_31_full_text_ingestion_and_oversized_trimming(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fp = os.path.join(tmpdir, "guideline.pdf")
            with open(fp, "wb") as f:
                f.write(b"%PDF-1.4 guideline full text")
            reader = FakePdfReader(
                [
                    "Front page overview of smoking cessation and lung health DOI: 10.1016/j.chest.2017.10.016\n\nSmoking causes chronic cough and airway inflammation in adults.",
                    "Page two clinical instructions for four Ds craving management: delay five minutes, take deep breaths, drink water slowly, and distract with walking.\n\n24. Khan BA, Sodhi JS, et al. Prospective evaluation of smoking cessation counseling outcomes in outpatient clinics. Chest 2020; 150: 10-15.",
                ],
                metadata={"/Title": "Adult Lung Health Guideline"},
            )
            mock_col = MockChromaCollection()
            with patch("services.rag_service.PdfReader", return_value=reader):
                summary = ingest_pdfs_from_directory(tmpdir, target_collection=mock_col)

            self.assertEqual(summary["chunk_strategy"], "full_text")
            self.assertEqual(summary["processed"], ["guideline.pdf"])
            self.assertEqual(len(mock_col.store), 1)
            entry = mock_col.store["guideline.pdf_full_text"]
            self.assertEqual(entry["metadata"]["chunk_strategy"], "full_text")
            self.assertEqual(entry["metadata"]["total_pages"], 2)
            self.assertIn("Title: Adult Lung Health Guideline", entry["document"])
            self.assertIn("[Halaman 1]", entry["document"])
            self.assertIn("[Halaman 2]", entry["document"])
            self.assertIn("four Ds craving management", entry["document"])
            self.assertNotIn("Khan BA", entry["document"])

            res = search_journal_detailed(
                "four Ds craving management delay deep breaths drink water",
                config=RetrievalConfig(top_k=1, retrieval_mode="hybrid", dedup_queries=False),
                target_collection=mock_col,
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(len(res["chunks"]), 1)
            self.assertIn("Teks Penuh, 2 Halaman", res["chunks"][0]["formatted_context"])

            # Oversized doc trimming preserves intro + highest-matching page within budget
            pages = [f"[Halaman {i}]\nGeneral background text on page {i}. " + ("filler " * 80) for i in range(1, 25)]
            pages[19] = "[Halaman 20]\nPursed-lip breathing technique: inhale through nose for 2 seconds and exhale slowly through pursed lips for 4 seconds."
            big_doc = "Title: Large Manual\n\n" + "\n\n".join(pages)
            trimmed = _trim_oversized_full_text(big_doc, "pursed-lip breathing inhale exhale", max_chars=2500)
            self.assertLessEqual(len(trimmed), 2500)
            self.assertIn("[Halaman 1]", trimmed)
            self.assertIn("[Halaman 20]", trimmed)
            self.assertIn("Pursed-lip breathing technique", trimmed)


if __name__ == "__main__":
    unittest.main()
