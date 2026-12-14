#!/usr/bin/env python3
"""
Script Pengujian Diagnostik Retrieval Langsung (tanpa LLM/Agent, READ-ONLY).

Menguji `search_journal_detailed()` secara langsung pada 12 topik klinis di berbagai nilai Top-K
(default: 3, 5, 8, 10) serta menampilkan rank, source, page, paragraph, distance, semantic score,
keyword score, final score, dan waktu retrieval.

Contoh penggunaan (dari root TA_Backend):
    python scripts/diagnostic_retrieval.py
    python scripts/diagnostic_retrieval.py --top-k 3 5 8 10 --prose-bonus 0.0 --json-out evaluation/diagnostic_retrieval.json
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services.rag_service import RetrievalConfig, get_retrieval_config, search_journal_detailed

DIAGNOSTIC_QUERIES = [
    ("acute_cough_honey", "adult acute cough self-care honey hydration symptomatic relief"),
    ("nocturnal_cough_reflux", "nocturnal cough gastroesophageal reflux management head elevation"),
    ("smoking_mucociliary", "smoking cessation nasal mucociliary clearance cilia recovery"),
    ("airway_clearance_huff", "airway clearance techniques huff coughing sputum expectoration"),
    ("tb_screening_sputum", "tuberculosis screening persistent cough sputum examination chest x-ray"),
    ("craving_four_ds", "smoking cessation craving management four Ds delay deep breathing drink water"),
    ("pursed_lip_breathing", "pursed-lip breathing technique step by step instructions"),
    ("diaphragmatic_breathing", "diaphragmatic breathing exercise instructions abdominal breathing"),
    ("aerobic_exercise_talk_test", "adult aerobic exercise training talk test moderate intensity pulmonary"),
    ("mi_first_aid", "suspected myocardial infarction acute coronary syndrome chest pain first aid emergency"),
    ("cardiac_arrest_cpr", "adult cardiac arrest cardiopulmonary resuscitation CPR chest compressions basic life support"),
    ("hemoptysis_emergency", "life-threatening massive hemoptysis emergency management airway protection"),
]


def run_diagnostics(
    top_k_values: List[int],
    prose_bonus: float,
    max_distance: float,
    semantic_weight: float,
    keyword_weight: float,
) -> Dict[str, Any]:
    base_cfg = get_retrieval_config()
    results_by_k: Dict[str, Any] = {}

    for k in top_k_values:
        cfg = RetrievalConfig(
            top_k=k,
            fetch_multiplier=base_cfg.fetch_multiplier,
            min_candidates=base_cfg.min_candidates,
            max_distance=max_distance,
            semantic_weight=semantic_weight,
            keyword_weight=keyword_weight,
            prose_bonus=prose_bonus,
            near_dup_threshold=base_cfg.near_dup_threshold,
            debug=False,
        )
        topic_results = []
        latencies = []
        for topic_id, query in DIAGNOSTIC_QUERIES:
            res = search_journal_detailed(query=query, n_results=k, config=cfg)
            latencies.append(res["latency_ms"])
            topic_results.append({
                "topic_id": topic_id,
                "query": query,
                "status": res["status"],
                "distance_metric": res["distance_metric"],
                "latency_ms": res["latency_ms"],
                "returned_count": len(res["chunks"]),
                "chunks": [
                    {
                        "rank": ch["rank"],
                        "source": ch["source"],
                        "page": ch["page"],
                        "paragraph": ch["paragraph"],
                        "doi": ch["doi"],
                        "distance": ch["distance"],
                        "semantic_score": ch["semantic_score"],
                        "keyword_score": ch["keyword_score"],
                        "final_score": ch["final_score"],
                        "snippet": ch["document"][:220].replace("\n", " "),
                    }
                    for ch in res["chunks"]
                ],
            })
        results_by_k[str(k)] = {
            "top_k": k,
            "avg_latency_ms": round(sum(latencies) / max(len(latencies), 1), 2),
            "topics_with_hits": sum(1 for t in topic_results if t["returned_count"] > 0),
            "topics": topic_results,
        }

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "config": {
            "top_k_values": top_k_values,
            "prose_bonus": prose_bonus,
            "max_distance": max_distance,
            "semantic_weight": semantic_weight,
            "keyword_weight": keyword_weight,
        },
        "results_by_top_k": results_by_k,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--top-k", type=int, nargs="+", default=[3, 5, 8, 10])
    ap.add_argument("--prose-bonus", type=float, default=0.0)
    ap.add_argument("--max-distance", type=float, default=1.25)
    ap.add_argument("--semantic-weight", type=float, default=0.65)
    ap.add_argument("--keyword-weight", type=float, default=0.35)
    ap.add_argument("--show-top", type=int, default=3, help="Jumlah chunk teratas yang dicetak ke konsol per topik")
    ap.add_argument("--json-out", default=None)
    args = ap.parse_args()

    out = run_diagnostics(
        top_k_values=args.top_k,
        prose_bonus=args.prose_bonus,
        max_distance=args.max_distance,
        semantic_weight=args.semantic_weight,
        keyword_weight=args.keyword_weight,
    )

    for k_str, block in out["results_by_top_k"].items():
        print(f"\n==================== TOP-K = {k_str} (prose_bonus={args.prose_bonus}, avg={block['avg_latency_ms']} ms, hits={block['topics_with_hits']}/{len(DIAGNOSTIC_QUERIES)}) ====================")
        for t in block["topics"]:
            print(f"\n[{t['topic_id']}] ({t['returned_count']} chunks, {t['latency_ms']} ms) Q: {t['query']}")
            for ch in t["chunks"][: args.show_top]:
                print(
                    f"  #{ch['rank']} {ch['source']} p.{ch['page']}:para.{ch['paragraph']} | "
                    f"dist={ch['distance']:.3f} sem={ch['semantic_score']:.3f} kw={ch['keyword_score']:.3f} final={ch['final_score']:.3f} | "
                    f"{ch['snippet'][:120]}..."
                )

    if args.json_out:
        p = Path(args.json_out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nLaporan diagnostik JSON tersimpan di: {p}")


if __name__ == "__main__":
    main()
