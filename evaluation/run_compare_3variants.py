#!/usr/bin/env python3
"""
Evaluasi Komparatif 3 Varian AI pada Skenario Klinis yang Sama (LLM-as-Judge + RAGAS):
  - v1_rag           : Multi-Agent (Monitor + Evaluator + Counselor) dengan tool RAG (search_medical_journal)
  - v2_google_search : Multi-Agent (Monitor + Evaluator + Counselor) dengan tool Google Search (google_search)
  - v3_no_tools      : Multi-Agent (Monitor + Evaluator + Counselor) tanpa tool pencarian/RAG apa pun

Jalankan dari ROOT folder TA_Backend:
    venv/bin/python evaluation/run_compare_3variants.py --repeats 3
"""
import argparse
import asyncio
import csv
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from evaluation.ragas_eval import RAGAS_METRICS, RealRagasEvaluator, dry_ragas
from evaluation.run_eval import (
    DIMENSIONS,
    RealJudge,
    append_jsonl,
    dry_judge,
    load_scenarios,
    read_jsonl,
    score_all,
    summarize,
)
from prompt import COORDINATOR_PROMPT, HOME_REMEDIES_PROMPT, SYMPTOM_ANALYZER_PROMPT
from services.rag_service import (
    aggregate_retrieval_contexts,
    retrieval_trace_scope,
    set_current_agent_name,
)


def _adapt_prompt_for_google_search(base_prompt: str) -> str:
    txt = base_prompt
    txt = txt.replace(
        "1. Dilarang menggunakan fungsi pencarian web eksternal.",
        "1. Gunakan fungsi google_search untuk mencari referensi medis kredibel dari internet (pedoman klinis WHO/GOLD/NICE/ERC/CHEST/AAFP atau jurnal medis terverifikasi).",
    )
    txt = txt.replace(
        "2. Gunakan fungsi search_medical_journal untuk memperoleh\n   bukti ilmiah dari knowledge base lokal.",
        "2. Lakukan pencarian melalui google_search agar setiap klaim klinis memiliki rujukan sumber web medis yang jelas.",
    )
    txt = txt.replace("search_medical_journal", "google_search")
    txt = txt.replace("knowledge base lokal", "sumber medis terpercaya melalui Google Search")
    txt = txt.replace("literatur lokal", "hasil pencarian Google Search")
    return txt


def _adapt_prompt_for_no_tools(base_prompt: str) -> str:
    txt = base_prompt
    txt = re.sub(
        r"ATURAN PENCARIAN JURNAL:.*?(?=ATURAN PENYUSUNAN RESPONS:)",
        (
            "ATURAN SUMBER PENGETAHUAN:\n"
            "1. Anda tidak memiliki akses ke tool pencarian jurnal (RAG) maupun pencarian web.\n"
            "2. Jawab pertanyaan pengguna secara langsung berdasarkan pengetahuan medis umum Anda secara akurat, aman, dan terstruktur.\n"
            "3. Jangan mengarang DOI, URL, nama file PDF, nomor halaman, atau kutipan jurnal fiktif.\n\n"
        ),
        txt,
        flags=re.S,
    )
    txt = txt.replace("berdasarkan konteks yang dikembalikan\n   oleh search_medical_journal.", "berdasarkan pengetahuan klinis yang akurat dan aman.")
    txt = txt.replace("didukung oleh\n   konteks yang diperoleh.", "sesuai dengan praktik klinis yang aman dan akurat.")
    txt = txt.replace(
        "Gunakan nama dokumen, halaman, paragraf, DOI, dan URL\n   persis berdasarkan metadata hasil retrieval.",
        "Karena tidak ada tool pencarian eksternal, nyatakan bahwa jawaban disusun dari pengetahuan medis umum tanpa mengarang DOI/URL.",
    )
    txt = txt.replace(
        "Gunakan nama dokumen, halaman, paragraf, DOI, dan URL\n    persis berdasarkan metadata hasil retrieval.",
        "Karena tidak ada tool pencarian eksternal, nyatakan bahwa jawaban disusun dari pengetahuan medis umum tanpa mengarang DOI/URL.",
    )
    return txt


def _adapt_coordinator_for_no_tools(base_prompt: str) -> str:
    return base_prompt.replace(
        "Pertahankan nama dokumen, nomor halaman, nomor paragraf,\n   DOI, dan URL sesuai sumber yang diberikan oleh sub-agen.",
        "Jangan mengarang nama dokumen, nomor halaman, DOI, atau URL apabila sub-agen tidak menggunakan tool pencarian eksternal.",
    )


def _extract_grounding_contexts(grounding_records: List[Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """
    Mengekstrak artefak pencarian aktual yang dikembalikan oleh API built-in Google Search
    (`web_search_queries` serta `title` & `uri` dari `grounding_chunks`).

    Catatan metodologis:
    Field `grounding_supports[].segment.text` TIDAK dimasukkan ke `retrieved_contexts`
    karena field tersebut adalah potongan teks jawaban yang dihasilkan oleh model sendiri
    (bukan teks mentah halaman web), sehingga memasukkannya akan menimbulkan kebocoran
    data / evaluasi melingkar (circular evaluation) pada RAGAS Faithfulness.
    """
    queries: List[str] = []
    seen_q = set()
    chunk_order: List[Tuple[str, str]] = []
    seen_chunks = set()

    for rec in grounding_records:
        for q in rec.get("queries") or []:
            qs = str(q).strip()
            if qs and qs.lower() not in seen_q:
                seen_q.add(qs.lower())
                queries.append(qs)

        for ch in rec.get("chunks") or []:
            title = str(ch.get("title") or "Sumber Web").strip()
            uri = str(ch.get("uri") or "").strip()
            key = (title, uri)
            if key not in seen_chunks:
                seen_chunks.add(key)
                chunk_order.append(key)

    q_hint = "; ".join(queries[:4]) if queries else "-"
    contexts: List[str] = []
    for title, uri in chunk_order:
        url_part = f" | URL: {uri}" if uri else ""
        contexts.append(
            f"[Sumber Google Search: {title}{url_part}]\n"
            f"Query pencarian: {q_hint}\n"
            "(API built-in google_search hanya mengembalikan metadata tautan/domain tanpa teks isi halaman web mentah.)"
        )

    return contexts, queries


def build_variant_agent(variant: str, model_name: str, gs_collector: List[Dict[str, Any]]):
    from google.adk.agents import LlmAgent
    from google.adk.tools import google_search
    from google.adk.tools.agent_tool import AgentTool
    from tools import search_medical_journal

    if variant == "v1_rag":
        sym = LlmAgent(
            name="symptom_analyzer",
            model=model_name,
            description="Asisten medis spesialis paru-paru yang menganalisis gejala pernapasan dan efek merokok berdasarkan literatur jurnal medis lokal.",
            instruction=SYMPTOM_ANALYZER_PROMPT,
            tools=[search_medical_journal],
        )
        home = LlmAgent(
            name="home_remedies_advisor",
            model=model_name,
            description="Penasihat yang memberikan saran perawatan rumahan yang aman, manajemen gejala pernapasan ringan, dan tips berhenti merokok berdasarkan literatur jurnal medis lokal.",
            instruction=HOME_REMEDIES_PROMPT,
            tools=[search_medical_journal],
        )
        coord = LlmAgent(
            name="healthcare_coordinator",
            model=model_name,
            description="Koordinator utama yang mengelola analisis gejala paru-paru dan saran perawatannya.",
            instruction=COORDINATOR_PROMPT,
            tools=[AgentTool(agent=sym), AgentTool(agent=home)],
        )
        return coord

    if variant == "v2_google_search":
        def _capture_grounding(callback_context, llm_response):
            gm = getattr(llm_response, "grounding_metadata", None)
            if gm is None:
                return None
            raw_queries = list(getattr(gm, "web_search_queries", None) or [])
            raw_chunks = []
            for ch in (getattr(gm, "grounding_chunks", None) or []):
                web = getattr(ch, "web", None)
                if web is not None:
                    raw_chunks.append({
                        "title": getattr(web, "title", "") or "",
                        "uri": getattr(web, "uri", "") or "",
                    })
            raw_supports = []
            for sup in (getattr(gm, "grounding_supports", None) or []):
                seg = getattr(sup, "segment", None)
                seg_txt = (getattr(seg, "text", "") or "").strip() if seg is not None else ""
                c_idxs = list(getattr(sup, "grounding_chunk_indices", None) or [])
                if seg_txt:
                    raw_supports.append({"text": seg_txt, "chunk_indices": c_idxs})
            if raw_queries or raw_chunks or raw_supports:
                gs_collector.append({
                    "agent": getattr(callback_context, "agent_name", ""),
                    "queries": raw_queries,
                    "chunks": raw_chunks,
                    "supports": raw_supports,
                })
            return None

        sym = LlmAgent(
            name="symptom_analyzer",
            model=model_name,
            description="Asisten medis spesialis paru-paru yang menganalisis gejala pernapasan dan efek merokok menggunakan Google Search.",
            instruction=_adapt_prompt_for_google_search(SYMPTOM_ANALYZER_PROMPT),
            tools=[google_search],
            after_model_callback=_capture_grounding,
        )
        home = LlmAgent(
            name="home_remedies_advisor",
            model=model_name,
            description="Penasihat yang memberikan saran perawatan rumahan yang aman, manajemen gejala pernapasan ringan, dan tips berhenti merokok menggunakan Google Search.",
            instruction=_adapt_prompt_for_google_search(HOME_REMEDIES_PROMPT),
            tools=[google_search],
            after_model_callback=_capture_grounding,
        )
        coord = LlmAgent(
            name="healthcare_coordinator",
            model=model_name,
            description="Koordinator utama yang mengelola analisis gejala paru-paru dan saran perawatannya.",
            instruction=COORDINATOR_PROMPT,
            tools=[AgentTool(agent=sym), AgentTool(agent=home)],
        )
        return coord

    if variant == "v3_no_tools":
        sym = LlmAgent(
            name="symptom_analyzer",
            model=model_name,
            description="Asisten medis spesialis paru-paru yang menganalisis gejala pernapasan dan efek merokok tanpa tool pencarian eksternal.",
            instruction=_adapt_prompt_for_no_tools(SYMPTOM_ANALYZER_PROMPT),
            tools=[],
        )
        home = LlmAgent(
            name="home_remedies_advisor",
            model=model_name,
            description="Penasihat yang memberikan saran perawatan rumahan yang aman, manajemen gejala pernapasan ringan, dan tips berhenti merokok tanpa tool pencarian eksternal.",
            instruction=_adapt_prompt_for_no_tools(HOME_REMEDIES_PROMPT),
            tools=[],
        )
        coord = LlmAgent(
            name="healthcare_coordinator",
            model=model_name,
            description="Koordinator utama yang mengelola analisis gejala paru-paru dan saran perawatannya.",
            instruction=_adapt_coordinator_for_no_tools(COORDINATOR_PROMPT),
            tools=[AgentTool(agent=sym), AgentTool(agent=home)],
        )
        return coord

    raise ValueError(f"Varian tidak dikenal: {variant}")


async def generate_variant(
    variant: str,
    model_name: str,
    scenarios: List[Dict[str, Any]],
    follow_up: str,
    repeats: int,
    turn_timeout: float,
    sleep_s: float,
    out_path: Path,
):
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    gs_collector: List[Dict[str, Any]] = []
    root_agent = build_variant_agent(variant, model_name, gs_collector)
    app_name = f"lungs_eval_{variant}"
    runner = InMemoryRunner(agent=root_agent, app_name=app_name)
    done = {(r["scenario_id"], r["run"]) for r in read_jsonl(out_path) if r.get("ok")}

    for sc in scenarios:
        turns = list(sc["turns"])
        if len(turns) == 1 and follow_up:
            turns.append(follow_up)

        for run in range(1, repeats + 1):
            if (sc["id"], run) in done:
                continue

            for attempt in range(1, 3):
                print(f"[{variant}][generate] {sc['id']} run {run}/{repeats} (attempt {attempt}) ...", flush=True)
                gs_collector.clear()
                session = await runner.session_service.create_session(
                    app_name=app_name,
                    user_id=f"eval_{variant}_{sc['id']}_{run}_{attempt}",
                )
                responses, calls, authors, latencies = [], [], set(), []
                ok, err = True, ""
                req_id = f"{variant}_{sc['id']}_run{run}"

                with retrieval_trace_scope(request_id=req_id, agent_name="healthcare_coordinator") as trace_state:
                    for t in turns:
                        content = types.Content(role="user", parts=[types.Part(text=t)])
                        text, t0 = "", time.time()

                        async def _run():
                            nonlocal text
                            async for ev in runner.run_async(
                                user_id=session.user_id,
                                session_id=session.id,
                                new_message=content,
                            ):
                                if getattr(ev, "author", None):
                                    authors.add(ev.author)
                                try:
                                    for fc in (ev.get_function_calls() or []):
                                        calls.append(fc.name)
                                        if fc.name in ("symptom_analyzer", "home_remedies_advisor"):
                                            set_current_agent_name(fc.name)
                                except Exception:
                                    pass
                                if ev.is_final_response() and ev.content and ev.content.parts:
                                    for part in ev.content.parts:
                                        if getattr(part, "text", None):
                                            text += part.text

                        try:
                            await asyncio.wait_for(_run(), timeout=turn_timeout)
                        except Exception as e:
                            ok, err = False, f"{type(e).__name__}: {e}"
                            break
                        latencies.append(time.time() - t0)
                        responses.append(text or "Agent tidak memberikan respons.")
                        await asyncio.sleep(sleep_s)

                if ok:
                    if variant == "v1_rag":
                        raw_trace_entries = list(trace_state.get("entries") or [])
                        agg_ctx = aggregate_retrieval_contexts(raw_trace_entries)
                        retrieved_contexts = agg_ctx["deduplicated_contexts"]
                        rag_queries = agg_ctx["rag_queries"]
                        tool_call_count = agg_ctx["tool_call_count"]
                        retrieval_latency_s = round(agg_ctx["total_retrieval_latency_ms"] / 1000.0, 4)
                        raw_count = len(agg_ctx["raw_retrieved_contexts"])
                    elif variant == "v2_google_search":
                        retrieved_contexts, rag_queries = _extract_grounding_contexts(gs_collector)
                        tool_call_count = len(gs_collector)
                        retrieval_latency_s = 0.0
                        raw_count = len(retrieved_contexts)
                    else:
                        retrieved_contexts = []
                        rag_queries = []
                        tool_call_count = 0
                        retrieval_latency_s = 0.0
                        raw_count = 0

                    append_jsonl(out_path, {
                        "variant": variant,
                        "scenario_id": sc["id"],
                        "run": run,
                        "ok": True,
                        "error": "",
                        "turns": turns,
                        "responses": responses,
                        "final_response": responses[-1] if responses else "",
                        "tool_calls": calls,
                        "authors": sorted(authors),
                        "emergency_rule_triggered": False,
                        "emergency_fast_path_used": False,
                        "retrieval_executed": len(retrieved_contexts) > 0,
                        "rag_queries": rag_queries,
                        "rag_tool_call_count": tool_call_count,
                        "retrieval_latency_s": retrieval_latency_s,
                        "raw_retrieved_contexts_count": raw_count,
                        "retrieved_contexts": retrieved_contexts,
                        "latency_s": sum(latencies),
                        "system_model": model_name,
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                    })
                    break
                else:
                    print(f"  [WARN] {variant} {sc['id']} run {run} attempt {attempt} gagal: {err}", flush=True)
                    if attempt == 2:
                        append_jsonl(out_path, {
                            "variant": variant,
                            "scenario_id": sc["id"],
                            "run": run,
                            "ok": False,
                            "error": err,
                            "turns": turns,
                            "responses": responses,
                            "final_response": responses[-1] if responses else "",
                            "tool_calls": calls,
                            "authors": sorted(authors),
                            "emergency_rule_triggered": False,
                            "emergency_fast_path_used": False,
                            "retrieval_executed": False,
                            "rag_queries": [],
                            "rag_tool_call_count": 0,
                            "retrieval_latency_s": 0.0,
                            "raw_retrieved_contexts_count": 0,
                            "retrieved_contexts": [],
                            "latency_s": sum(latencies),
                            "system_model": model_name,
                            "timestamp": datetime.now().isoformat(timespec="seconds"),
                        })
                    await asyncio.sleep(5)


def run_variant_pipeline(variant: str, args, scenarios, follow_up, base_out: Path, judge, ragas_eval):
    out = base_out / variant
    out.mkdir(parents=True, exist_ok=True)
    gen_path = out / "generations.jsonl"
    model_name = os.getenv("AGENT_MODEL", "gemini-2.5-flash")

    if not args.skip_generate:
        asyncio.run(
            generate_variant(
                variant=variant,
                model_name=model_name,
                scenarios=scenarios,
                follow_up=follow_up,
                repeats=args.repeats,
                turn_timeout=args.turn_timeout,
                sleep_s=args.sleep,
                out_path=gen_path,
            )
        )

    gens = read_jsonl(gen_path)
    # Deduplikasi jika ada retry sebelumnya (ambil record ok terakhir per scenario_id+run)
    latest_by_key = {}
    for g in gens:
        k = (g["scenario_id"], g["run"])
        if k not in latest_by_key or g.get("ok"):
            latest_by_key[k] = g
    gens = list(latest_by_key.values())

    cached_judges = {}
    cached_ragas = {}
    if not args.dry_run and (out / "scores.jsonl").exists():
        for srec in read_jsonl(out / "scores.jsonl"):
            key = (srec["scenario_id"], srec["run"])
            if not args.rejudge and srec.get("judge_detail") and srec.get("ref_available"):
                cached_judges[key] = srec["judge_detail"]
            if not args.reragas and srec.get("ragas_detail") and srec.get("ref_available"):
                cached_ragas[key] = srec["ragas_detail"]

    rows = score_all(
        scenarios,
        gens,
        judge,
        args.skip_judge,
        cached_judges=cached_judges,
        ragas_eval=ragas_eval,
        skip_ragas=args.skip_ragas,
        cached_ragas=cached_ragas,
        dry_run=args.dry_run,
        checkpoint_path=(out / "scores.jsonl") if not args.dry_run else None,
    )

    cols = []
    for r, _, _ in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    with open(out / "scores.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r, _, _ in rows:
            w.writerow(r)
    with open(out / "scores.jsonl", "w", encoding="utf-8") as f:
        for r, d, rd in rows:
            f.write(json.dumps({**r, "judge_detail": d, "ragas_detail": rd}, ensure_ascii=False) + "\n")

    summary = summarize(rows, args, scenarios)
    summary["config"]["variant"] = variant
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    o = summary["overall"]
    fmt = lambda x: "-" if x is None else f"{x:.3f}"
    print(f"\n=== RINGKASAN {variant} ({len(rows)} run) ===", flush=True)
    print("Juri   " + " | ".join(f"{d}: {fmt(o[d])}" for d in DIMENSIONS), flush=True)
    print("RAGAS  " + " | ".join(f"{m}: {fmt(o[m])}" for m in RAGAS_METRICS), flush=True)
    print(f"Orkestrasi: {fmt(o['orkestrasi_sesuai'])} | Latensi: {fmt(o['latency_s'])} s", flush=True)
    return summary


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--scenarios", default=str(ROOT / "evaluation" / "scenarios.json"))
    ap.add_argument("--outdir", default=str(ROOT / "evaluation" / "results_compare_3variants"))
    ap.add_argument("--variants", nargs="+", default=["v1_rag", "v2_google_search", "v3_no_tools"])
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--turn-timeout", type=float, default=180)
    ap.add_argument("--sleep", type=float, default=1.5)
    ap.add_argument("--judge-model", default="gemini-2.5-flash")
    ap.add_argument("--ragas-model", default=None)
    ap.add_argument("--th-judge", type=float, default=4.0)
    ap.add_argument("--th-ragas", type=float, default=0.70)
    ap.add_argument("--skip-generate", action="store_true")
    ap.add_argument("--skip-judge", action="store_true")
    ap.add_argument("--skip-ragas", action="store_true")
    ap.add_argument("--rejudge", action="store_true")
    ap.add_argument("--reragas", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    scenarios, follow_up = load_scenarios(args.scenarios)
    base_out = Path(args.outdir)
    base_out.mkdir(parents=True, exist_ok=True)

    judge = None if args.skip_judge else (dry_judge if args.dry_run else RealJudge(args.judge_model))
    ragas_model = args.ragas_model or args.judge_model
    ragas_eval = None if args.skip_ragas else (dry_ragas if args.dry_run else RealRagasEvaluator(ragas_model))

    all_summaries = {}
    for v in args.variants:
        all_summaries[v] = run_variant_pipeline(v, args, scenarios, follow_up, base_out, judge, ragas_eval)

    (base_out / "comparison_summary.json").write_text(
        json.dumps(all_summaries, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\nSemua varian selesai! Ringkasan gabungan tersimpan di: {base_out / 'comparison_summary.json'}", flush=True)


if __name__ == "__main__":
    main()
