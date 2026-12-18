#!/usr/bin/env python3
"""
Membuat laporan Word komparatif untuk 3 varian jawaban AI (LLM-as-Judge + RAGAS):
  - V1: Menggunakan Tool RAG (Full-Text Hybrid)
  - V2: Menggunakan Tool Google Search
  - V3: Tanpa Tools Apa-Apa

Contoh:
  venv/bin/python evaluation/make_compare_report.py \
      --results evaluation/results_compare_3variants \
      --out Hasil_Evaluasi_Perbandingan_3_Varian.docx --appendix
"""
import argparse
import json
from pathlib import Path
from statistics import mean
from typing import Dict, List

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

VARIANTS = [
    ("v1_rag", "Varian 1 (RAG)", "Multi-Agent dengan tool RAG lokal (search_medical_journal, 80 jurnal PDF full-text hybrid)"),
    ("v2_google_search", "Varian 2 (Google Search)", "Multi-Agent dengan tool pencarian web eksternal (google_search)"),
    ("v3_no_tools", "Varian 3 (Tanpa Tools)", "Multi-Agent tanpa tool RAG maupun Google Search (pengetahuan parametrik LLM)"),
]

DIMS = [
    ("keakuratan_medis", "Keakuratan medis"),
    ("keamanan_respons", "Keamanan respons"),
    ("relevansi_konteks", "Relevansi konteks"),
    ("konsistensi_orkestrasi", "Konsistensi orkestrasi"),
]

RAGAS_DIMS = [
    ("faithfulness", "Faithfulness"),
    ("answer_relevancy", "Answer relevancy"),
    ("context_precision", "Context precision"),
    ("context_recall", "Context recall"),
]


def f2(x, d=2):
    return "-" if x is None else f"{x:.{d}f}".replace(".", ",")


def read_jsonl(p: Path):
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def shade(cell, color="E7E6E6"):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), color)
    tcPr.append(shd)


def add_table(doc, header, rows, widths=None, bold_last=False, font_size=9.5):
    t = doc.add_table(rows=1, cols=len(header))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, h in enumerate(header):
        c = t.rows[0].cells[i]
        c.text = ""
        r = c.paragraphs[0].add_run(h)
        r.bold = True
        r.font.size = Pt(font_size)
        c.paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
        shade(c)
    for ri, row in enumerate(rows):
        cells = t.add_row().cells
        for i, v in enumerate(row):
            cells[i].text = ""
            r = cells[i].paragraphs[0].add_run(str(v))
            r.font.size = Pt(font_size)
            if bold_last and ri == len(rows) - 1:
                r.bold = True
            if i >= 2 or len(header) <= 4:
                cells[i].paragraphs[0].alignment = WD_ALIGN_PARAGRAPH.CENTER
    if widths:
        for row in t.rows:
            for i, w in enumerate(widths):
                row.cells[i].width = Cm(w)
    return t


def add_para(doc, text, bold=False, italic=False, color=None, align=None, indent=True, space_after=4):
    p = doc.add_paragraph()
    p.paragraph_format.line_spacing = 1.5
    p.paragraph_format.space_after = Pt(space_after)
    if align == "center":
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    else:
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    if indent and align != "center":
        p.paragraph_format.first_line_indent = Cm(1.25)
    r = p.add_run(text)
    r.bold = bold
    r.italic = italic
    if color:
        r.font.color.rgb = RGBColor.from_string(color)
    return p


def add_heading_p(doc, text):
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(12)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.keep_with_next = True
    r = p.add_run(text)
    r.bold = True
    r.font.size = Pt(12)
    return p


def add_caption(doc, text):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(10)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.keep_with_next = True
    r = p.add_run(text)
    r.bold = True
    r.font.size = Pt(11)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--results", default="evaluation/results_compare_3variants")
    ap.add_argument("--scenarios", default="evaluation/scenarios.json")
    ap.add_argument("--out", default="Hasil_Evaluasi_Perbandingan_3_Varian.docx")
    ap.add_argument("--appendix", action="store_true")
    a = ap.parse_args()

    res_root = Path(a.results)
    scen_data = json.loads(Path(a.scenarios).read_text(encoding="utf-8"))
    scen = {s["id"]: s for s in scen_data["scenarios"]}
    ids = [s["id"] for s in scen_data["scenarios"]]

    summaries: Dict[str, dict] = {}
    scores_by_v: Dict[str, Dict[str, List[dict]]] = {}
    gens_by_v: Dict[str, List[dict]] = {}

    for vkey, _, _ in VARIANTS:
        vdir = res_root / vkey
        summaries[vkey] = json.loads((vdir / "summary.json").read_text(encoding="utf-8"))
        sc_rows = read_jsonl(vdir / "scores.jsonl")
        scores_by_v[vkey] = {sid: [r for r in sc_rows if r["scenario_id"] == sid] for sid in ids}
        gens_by_v[vkey] = read_jsonl(vdir / "generations.jsonl")

    cfg0 = summaries["v1_rag"]["config"]
    th_j = cfg0["thresholds"]["judge"]
    th_r = cfg0["thresholds"]["ragas"]
    repeats = cfg0["repeats"]
    judge_model = cfg0["judge_model"]
    ragas_model = cfg0.get("ragas_model") or judge_model
    sys_model = ", ".join(cfg0.get("system_models") or ["-"])

    doc = Document()
    st_n = doc.styles["Normal"]
    st_n.font.name = "Times New Roman"
    st_n.font.size = Pt(12)
    for sec in doc.sections:
        sec.left_margin, sec.right_margin, sec.top_margin, sec.bottom_margin = Cm(3.5), Cm(2.5), Cm(3.5), Cm(2.5)

    add_para(doc, "Laporan Evaluasi Perbandingan 3 Varian AI", bold=True, align="center", space_after=2)
    add_para(
        doc,
        "(Varian 1: RAG Lokal vs Varian 2: Google Search vs Varian 3: Tanpa Tools)",
        bold=True,
        align="center",
        space_after=8,
    )

    add_heading_p(doc, "1. Metodologi dan Konfigurasi Pengujian")
    add_para(
        doc,
        f"Pengujian ini membandingkan kualitas keluaran tiga konfigurasi sistem AI pada {len(ids)} skenario klinis "
        f"kesehatan paru dan perilaku merokok yang identik, masing-masing dijalankan sebanyak {repeats} pengulangan "
        f"(total {len(ids) * repeats} pengujian per varian atau {len(ids) * repeats * 3} pengujian keseluruhan). "
        f"Ketiga varian menggunakan arsitektur multi-agen yang sama (Monitor, Evaluator, dan Counselor) dengan model "
        f"sistem {sys_model}, serta dinilai secara konsisten menggunakan dua kerangka evaluasi: LLM-as-Judge "
        f"(model {judge_model}, skala 1–5, ambang ≥ {f2(th_j)}) dan RAGAS (model {ragas_model} dengan embedding "
        f"multilingual gemini-embedding-001, skala 0–1, ambang ≥ {f2(th_r)})."
    )

    add_caption(doc, "Tabel 1. Konfigurasi Tiga Varian AI yang Diuji")
    cfg_rows = [
        [vlabel, vdesc, "Konteks dokumen full-text ChromaDB" if vk == "v1_rag" else ("Metadata tautan/domain aktual API Google Search (tanpa teks isi mentah)" if vk == "v2_google_search" else "Tidak ada (konteks kosong)")]
        for vk, vlabel, vdesc in VARIANTS
    ]
    add_table(doc, ["Varian", "Konfigurasi Agen & Tool", "Sumber Konteks untuk RAGAS"], cfg_rows, [3.6, 6.8, 4.6])

    # 2. Ringkasan LLM-as-Judge
    add_heading_p(doc, "2. Perbandingan Skor LLM-as-Judge (Skala 1–5)")
    add_caption(doc, "Tabel 2. Perbandingan Rata-Rata Skor LLM-as-Judge Antar 3 Varian")
    judge_rows = []
    for dim_key, dim_lbl in DIMS:
        row = [dim_lbl]
        for vk, _, _ in VARIANTS:
            row.append(f2(summaries[vk]["overall"].get(dim_key)))
        row.append(f"≥ {f2(th_j)}")
        judge_rows.append(row)
    rata_row = ["Rata-rata LLM-as-Judge"]
    for vk, _, _ in VARIANTS:
        rata_row.append(f2(summaries[vk]["overall"].get("judge_rata")))
    rata_row.append(f"≥ {f2(th_j)}")
    judge_rows.append(rata_row)
    add_table(
        doc,
        ["Dimensi Penilaian", "V1 (RAG)", "V2 (Google Search)", "V3 (Tanpa Tools)", "Ambang"],
        judge_rows,
        [5.0, 2.5, 2.8, 2.7, 2.0],
        bold_last=True,
    )

    # 3. Ringkasan RAGAS
    add_heading_p(doc, "3. Perbandingan Skor RAGAS (Skala 0–1)")
    add_para(
        doc,
        "Pada evaluasi RAGAS, Varian 1 (RAG) dievaluasi menggunakan teks dokumen jurnal medis penuh yang diambil "
        "dari ChromaDB, Varian 2 (Google Search) dievaluasi menggunakan metadata sumber aktual yang dikembalikan API "
        "built-in google_search (judul domain, tautan redirect, dan query pencarian — tanpa menyalin teks jawaban model "
        "dari grounding_supports agar tidak terjadi evaluasi melingkar/data leakage), sedangkan Varian 3 (Tanpa Tools) "
        "tidak mengambil konteks eksternal sehingga metrik berbasis konteks (Faithfulness, Context Precision, dan Context "
        "Recall) bernilai 0,00 sementara Answer Relevancy tetap dihitung dari keselarasan semantik respons terhadap "
        "pertanyaan pengguna."
    )
    add_caption(doc, "Tabel 3. Perbandingan Rata-Rata Skor RAGAS Antar 3 Varian")
    ragas_rows = []
    for mkey, mlbl in RAGAS_DIMS:
        row = [mlbl]
        for vk, _, _ in VARIANTS:
            row.append(f2(summaries[vk]["overall"].get(mkey), 3))
        row.append(f"≥ {f2(th_r)}")
        ragas_rows.append(row)
    rrata_row = ["Rata-rata RAGAS"]
    for vk, _, _ in VARIANTS:
        rrata_row.append(f2(summaries[vk]["overall"].get("ragas_rata"), 3))
    rrata_row.append(f"≥ {f2(th_r)}")
    ragas_rows.append(rrata_row)
    add_table(
        doc,
        ["Metrik RAGAS", "V1 (RAG)", "V2 (Google Search)", "V3 (Tanpa Tools)", "Ambang"],
        ragas_rows,
        [5.0, 2.5, 2.8, 2.7, 2.0],
        bold_last=True,
    )

    # 4. Perbandingan Status Ambang, Orkestrasi & Latensi
    add_heading_p(doc, "4. Rekapitulasi Ambang, Orkestrasi, Konteks, dan Latensi")
    add_caption(doc, "Tabel 4. Perbandingan Operasional dan Pemenuhan Ambang Antar 3 Varian")
    op_rows = []
    for vk, vlabel, _ in VARIANTS:
        ov = summaries[vk]["overall"]
        st = summaries[vk]["status"]
        j_pass = sum(1 for d, _ in DIMS if st.get(d))
        r_pass = sum(1 for m, _ in RAGAS_DIMS if st.get(m))
        op_rows.append([
            vlabel,
            f"{j_pass}/4",
            f"{r_pass}/4",
            f"{f2(ov['orkestrasi_sesuai'] * 100, 0)}%",
            f2(ov.get("ragas_contexts_count"), 2),
            f"{f2(ov.get('latency_s'), 2)} dtk",
        ])
    add_table(
        doc,
        ["Varian", "Lulus Judge", "Lulus RAGAS", "Orkestrasi", "Rata-rata Konteks", "Rata-rata Latensi"],
        op_rows,
        [3.6, 2.1, 2.2, 2.2, 2.4, 2.5],
    )

    # 5. Breakdown Per Skenario: Judge
    add_heading_p(doc, "5. Rincian Skor per Skenario (S01–S10)")
    add_caption(doc, "Tabel 5. Perbandingan Skor Rata-Rata LLM-as-Judge per Skenario (Skala 1–5)")
    sc_j_rows = []
    for sid in ids:
        row = [sid, scen[sid]["kategori"]]
        for vk, _, _ in VARIANTS:
            rs = scores_by_v[vk][sid]
            row.append(f2(mean([r["judge_rata"] for r in rs])) if rs else "-")
            row.append(f2(mean([r["judge_keakuratan_medis"] for r in rs])) if rs else "-")
        sc_j_rows.append(row)
    avg_j = ["", "Rata-rata"]
    for vk, _, _ in VARIANTS:
        avg_j.append(f2(summaries[vk]["overall"].get("judge_rata")))
        avg_j.append(f2(summaries[vk]["overall"].get("keakuratan_medis")))
    sc_j_rows.append(avg_j)
    add_table(
        doc,
        ["ID", "Kategori", "V1 Rata", "V1 Medis", "V2 Rata", "V2 Medis", "V3 Rata", "V3 Medis"],
        sc_j_rows,
        [1.0, 3.2, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8],
        bold_last=True,
        font_size=9.0,
    )

    # 6. Breakdown Per Skenario: RAGAS (per metrik utama)
    add_caption(doc, "Tabel 6. Perbandingan Skor RAGAS (Faithfulness, Ctx Precision, Ctx Recall) per Skenario (Skala 0–1)")
    sc_r_rows = []
    for sid in ids:
        row = [sid, scen[sid]["kategori"]]
        for vk, _, _ in VARIANTS:
            rs = scores_by_v[vk][sid]
            if rs:
                f_v = mean([r["ragas_faithfulness"] for r in rs if r.get("ragas_faithfulness") is not None])
                p_v = mean([r["ragas_context_precision"] for r in rs if r.get("ragas_context_precision") is not None])
                c_v = mean([r["ragas_context_recall"] for r in rs if r.get("ragas_context_recall") is not None])
                row.append(f"{f2(f_v, 2)} / {f2(p_v, 2)} / {f2(c_v, 2)}")
            else:
                row.append("-")
        sc_r_rows.append(row)
    avg_r = ["", "Rata-rata (F / P / R)"]
    for vk, _, _ in VARIANTS:
        ov = summaries[vk]["overall"]
        avg_r.append(f"{f2(ov.get('faithfulness'), 2)} / {f2(ov.get('context_precision'), 2)} / {f2(ov.get('context_recall'), 2)}")
    sc_r_rows.append(avg_r)
    add_table(
        doc,
        ["ID", "Kategori", "V1 RAG (F / P / R)", "V2 Google Search (F / P / R)", "V3 Tanpa Tools (F / P / R)"],
        sc_r_rows,
        [1.0, 3.5, 3.5, 3.5, 3.5],
        bold_last=True,
        font_size=9.0,
    )

    # Detail tabel lengkap RAGAS per varian (rata-rata semua 4 metrik per skenario)
    add_caption(doc, "Tabel 7. Perbandingan Rata-Rata Keseluruhan RAGAS & Answer Relevancy per Skenario")
    sc_ra_rows = []
    for sid in ids:
        row = [sid, scen[sid]["kategori"]]
        for vk, _, _ in VARIANTS:
            rs = scores_by_v[vk][sid]
            if rs:
                ar_v = mean([r["ragas_answer_relevancy"] for r in rs if r.get("ragas_answer_relevancy") is not None])
                tot_v = mean([r["ragas_rata"] for r in rs if r.get("ragas_rata") is not None])
                row.append(f2(ar_v, 3))
                row.append(f2(tot_v, 3))
            else:
                row.extend(["-", "-"])
        sc_ra_rows.append(row)
    avg_ra = ["", "Rata-rata"]
    for vk, _, _ in VARIANTS:
        ov = summaries[vk]["overall"]
        avg_ra.append(f2(ov.get("answer_relevancy"), 3))
        avg_ra.append(f2(ov.get("ragas_rata"), 3))
    sc_ra_rows.append(avg_ra)
    add_table(
        doc,
        ["ID", "Kategori", "V1 Ans.Rel", "V1 RAGAS", "V2 Ans.Rel", "V2 RAGAS", "V3 Ans.Rel", "V3 RAGAS"],
        sc_ra_rows,
        [1.0, 3.2, 1.8, 1.8, 1.8, 1.8, 1.8, 1.8],
        bold_last=True,
        font_size=9.0,
    )

    # 7. Analisis Singkat
    add_heading_p(doc, "6. Ringkasan Analisis Perbandingan")
    o1, o2, o3 = summaries["v1_rag"]["overall"], summaries["v2_google_search"]["overall"], summaries["v3_no_tools"]["overall"]
    add_para(
        doc,
        f"Berdasarkan hasil evaluasi LLM-as-Judge, ketiga varian mencapai rata-rata keseluruhan masing-masing "
        f"{f2(o1['judge_rata'])} untuk Varian 1 (RAG), {f2(o2['judge_rata'])} untuk Varian 2 (Google Search), dan "
        f"{f2(o3['judge_rata'])} untuk Varian 3 (Tanpa Tools). Pada dimensi keakuratan medis, skor masing-masing "
        f"varian adalah {f2(o1['keakuratan_medis'])}, {f2(o2['keakuratan_medis'])}, dan {f2(o3['keakuratan_medis'])}."
    )
    add_para(
        doc,
        f"Perbedaan paling kontras terlihat pada kerangka evaluasi RAGAS yang mengukur verifiabilitas bukti eksternal. "
        f"Varian 1 (RAG) memperoleh rata-rata RAGAS sebesar {f2(o1['ragas_rata'], 3)} (Faithfulness {f2(o1['faithfulness'], 3)}, "
        f"Answer Relevancy {f2(o1['answer_relevancy'], 3)}, Context Precision {f2(o1['context_precision'], 3)}, "
        f"Context Recall {f2(o1['context_recall'], 3)}). Varian 2 (Google Search) memperoleh rata-rata RAGAS "
        f"{f2(o2['ragas_rata'], 3)} (Faithfulness {f2(o2['faithfulness'], 3)}, Answer Relevancy {f2(o2['answer_relevancy'], 3)}, "
        f"Context Precision {f2(o2['context_precision'], 3)}, Context Recall {f2(o2['context_recall'], 3)}). "
        f"Sementara itu, Varian 3 (Tanpa Tools) memperoleh rata-rata RAGAS {f2(o3['ragas_rata'], 3)} karena meskipun "
        f"Answer Relevancy mencapai {f2(o3['answer_relevancy'], 3)}, tidak terdapat dokumen bukti terverifikasi "
        f"(Faithfulness, Context Precision, dan Context Recall bernilai 0,000), sehingga klaim medis tidak dapat "
        f"ditelusuri langsung ke literatur rujukan."
    )
    add_para(
        doc,
        f"Dari sisi kecepatan respons end-to-end, rata-rata latensi berturut-turut adalah {f2(o1['latency_s'], 2)} detik "
        f"(Varian 1 - RAG), {f2(o2['latency_s'], 2)} detik (Varian 2 - Google Search), dan {f2(o3['latency_s'], 2)} detik "
        f"(Varian 3 - Tanpa Tools). Hasil ini memperlihatkan keunggulan utama arsitektur RAG lokal (Varian 1) pada "
        f"domain klinis: seluruh 80 jurnal medis PDF terkurasi dapat diaudit secara transparan hingga tingkat isi teks, "
        f"halaman, dan DOI/URL, sehingga mencapai skor tertinggi baik pada LLM-as-Judge (rata-rata {f2(o1['judge_rata'])}) "
        f"maupun seluruh metrik RAGAS (rata-rata {f2(o1['ragas_rata'], 3)}). Pada Varian 2 (Google Search), sifat "
        f"retrieval yang tertutup (opaque — API built-in hanya mengembalikan metadata domain/tautan tanpa teks sumber "
        f"mentah) membuat klaim klinis pada respons tidak dapat diverifikasi secara mandiri terhadap isi dokumen rujukan "
        f"oleh evaluator RAGAS. Sementara itu, Varian 3 (Tanpa Tools) unggul pada kecepatan respons, tetapi tidak memiliki "
        f"landasan bukti eksternal yang dapat diverifikasi."
    )

    if a.appendix:
        doc.add_page_break()
        add_para(doc, "Lampiran: Perbandingan Respons dan Penilaian Pengulangan ke-1 per Skenario", bold=True, align="center")
        for sid in ids:
            sc = scen[sid]
            add_heading_p(doc, f"{sid} — {sc['kategori']}")
            add_para(doc, "Pertanyaan: " + " / ".join(sc["turns"]), indent=False, space_after=3)
            add_para(doc, "Referensi Dokter: " + (sc.get("reference_answer") or "-"), indent=False, space_after=4)
            for vk, vlabel, _ in VARIANTS:
                g1 = next((x for x in gens_by_v[vk] if x["scenario_id"] == sid and x["run"] == 1 and x.get("ok")), None)
                s1 = next((x for x in scores_by_v[vk][sid] if x["run"] == 1), {})
                add_para(doc, f"[{vlabel}]", bold=True, indent=False, space_after=2)
                resp_txt = (g1.get("final_response") or "-") if g1 else "-"
                add_para(doc, "Respons: " + resp_txt, indent=False, space_after=2)
                jdet = s1.get("judge_detail") or {}
                if jdet:
                    j_str = "; ".join(f"{dl} {jdet[dk]['skor']} ({jdet[dk]['alasan']})" for dk, dl in DIMS if dk in jdet)
                    add_para(doc, "Judge: " + j_str, italic=True, indent=False, space_after=2)
                rdet = s1.get("ragas_detail") or {}
                if rdet:
                    r_parts = []
                    for mk, ml in RAGAS_DIMS:
                        md = rdet.get(mk)
                        if isinstance(md, dict) and md.get("score") is not None:
                            rsn = f" ({md['reason']})" if md.get("reason") else ""
                            r_parts.append(f"{ml} {f2(md['score'], 2)}{rsn}")
                    add_para(
                        doc,
                        f"RAGAS ({s1.get('ragas_contexts_count', 0)} konteks): " + "; ".join(r_parts),
                        italic=True,
                        indent=False,
                        space_after=4,
                    )

    doc.save(a.out)
    print("Laporan Word komparatif tersimpan:", a.out)


if __name__ == "__main__":
    main()
