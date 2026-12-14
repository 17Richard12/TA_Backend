import os
import json
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
import google.generativeai as genai
from google.cloud.firestore_v1.base_query import FieldFilter

from config.firebase import db
from config.security import assert_patient_access
from schemas.activity_schema import GenerateActivitySchema
from schemas.smoke_schema import normalize_smoke_date_str

DAILY_ACT_COL = "dailyActivities"
ACT_SUB_COL = "activities"

# Bank aktivitas terkurasi berbasis strategi 4D (Delay, Deep Breathing, Drink Water, Distract),
# substitusi oral/tangan, latihan pernapasan paru, gerak fisik ringan, dan manajemen pemicu.
CURATED_SMOKING_CESSATION_ACTIVITIES: List[str] = [
    "Lakukan latihan napas pursed-lip (tarik 2 detik, hembus 4 detik) selama 3 menit saat muncul craving",
    "Minum segelas air putih dingin secara perlahan setiap kali keinginan merokok datang",
    "Terapkan teknik Delay: tunda keinginan merokok selama 10 menit hingga dorongan mereda",
    "Kunyah permen karet bebas gula atau potongan buah segar sebagai pengganti sensasi rokok di mulut",
    "Jalan kaki santai selama 10 menit di area bebas asap untuk mengalihkan dorongan merokok",
    "Sikat gigi atau berkumur dengan obat kumur setelah makan untuk memutus pemicu merokok",
    "Lakukan peregangan leher, bahu, dan dada selama 5 menit agar tubuh lebih rileks",
    "Latihan pernapasan diafragma sebanyak 10 siklus untuk membantu melatih kapasitas paru",
    "Singkirkan asbak, korek api, dan sisa rokok dari meja kerja, saku, atau kamar",
    "Basuh wajah dengan air dingin lalu minum air hangat untuk menyegarkan pikiran saat stres",
    "Ganti kebiasaan merokok setelah kopi dengan minum teh hangat tanpa gula atau air lemon",
    "Remas stress ball atau lakukan peregangan jari selama 3 menit agar tangan tetap sibuk",
]

# Pola aktivitas sepele/gadget/tidak relevan yang TIDAK BOLEH muncul sebagai pengganti merokok
_BANNED_TRIVIAL_ACTIVITY_RE = re.compile(
    r"\b(?:"
    r"wallpaper|layar\s+kunci|lock\s*screen|tema\s+hp|nada\s+dering|ringtone|"
    r"ikon\s+(?:hp|aplikasi)|galeri\s+foto|hapus\s+foto|bersihkan\s+cache|"
    r"media\s+sosial|medsos|tiktok|instagram|facebook|twitter|scroll(?:ing)?|"
    r"main\s+game|bermain\s+game|game\s+hp|belanja\s+online|e-?commerce|"
    r"ganti\s+foto\s+profil|ubah\s+avatar|nonton\s+tv|menonton\s+film|"
    r"ubah\s+font|atur\s+notifikasi|chatting\s+acak"
    r")\b",
    re.IGNORECASE,
)

_LEADING_BULLET_RE = re.compile(r"^\s*(?:\d+[\.\)\-:]\s*|[-•*]\s*)")


def _compute_target_activity_count(smoke_count_yesterday: int) -> int:
    """
    Menentukan jumlah aktivitas harian yang realistis dan berdampak (3–7 aktivitas),
    menghindari daftar terlalu panjang (mis. 15 item) yang memicu filler tidak relevan.
    """
    count = max(0, int(smoke_count_yesterday or 0))
    if count == 0:
        return 3
    if count <= 4:
        return 4
    if count <= 9:
        return 5
    if count <= 15:
        return 6
    return 7


def _is_valid_cessation_activity(text: str) -> bool:
    cleaned = (text or "").strip()
    if len(cleaned) < 12 or len(cleaned) > 150:
        return False
    if _BANNED_TRIVIAL_ACTIVITY_RE.search(cleaned):
        return False
    return True


def _sanitize_and_validate_activities(raw_items: Any, target_count: int) -> List[str]:
    """
    Membersihkan output LLM, menolak aktivitas sepele/gadget/duplikat,
    dan melengkapi kekurangannya dari bank aktivitas berhenti merokok terkurasi.
    """
    valid: List[str] = []
    seen = set()

    if isinstance(raw_items, list):
        for item in raw_items:
            text = _LEADING_BULLET_RE.sub("", str(item or "").strip()).strip(" \"'")
            text = re.sub(r"\s+", " ", text)
            if not _is_valid_cessation_activity(text):
                continue
            norm = re.sub(r"\W+", " ", text.lower()).strip()
            if not norm or norm in seen:
                continue
            seen.add(norm)
            valid.append(text)
            if len(valid) >= target_count:
                break

    for fallback in CURATED_SMOKING_CESSATION_ACTIVITIES:
        if len(valid) >= target_count:
            break
        norm = re.sub(r"\W+", " ", fallback.lower()).strip()
        if norm not in seen:
            seen.add(norm)
            valid.append(fallback)

    return valid[:target_count]


def _new_id() -> str:
    return str(uuid.uuid4()).replace("-", "")[:20]


def _parse_any_date(date_str: str) -> datetime:
    cleaned = (date_str or "").strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    raise ValueError("Format tanggal tidak valid. Gunakan dd/mm/yyyy atau YYYY-MM-DD")


def _find_daily_activity_doc(user_uid: str, timestamp: str):
    """
    Mencari apakah record aktivitas untuk user pada tanggal ini sudah ada.
    Prioritas: deterministic ID `{user_uid}_{timestamp}` lalu fallback query legacy.
    """
    normalized_ts = normalize_smoke_date_str(timestamp)
    det_id = f"{user_uid}_{normalized_ts}"
    det_snap = db.collection(DAILY_ACT_COL).document(det_id).get()
    if det_snap.exists:
        return det_snap.id, det_snap.to_dict()

    docs = (
        db.collection(DAILY_ACT_COL)
        .where(filter=FieldFilter("userID", "==", user_uid))
        .where(filter=FieldFilter("timestamp", "==", normalized_ts))
        .limit(1)
        .stream()
    )
    for doc in docs:
        return doc.id, doc.to_dict()
    return None, None


def get_or_create_daily_activities(payload: GenerateActivitySchema) -> dict:
    user_uid = payload.user_uid
    timestamp = normalize_smoke_date_str(payload.timestamp)

    # 1. CEK DATA: Cari data berdasarkan userID dan timestamp hari ini
    doc_id, existing_data = _find_daily_activity_doc(user_uid, timestamp)

    if existing_data:
        sub_docs = (
            db.collection(DAILY_ACT_COL).document(doc_id)
            .collection(ACT_SUB_COL)
            .stream()
        )

        activities_list = []
        for doc in sub_docs:
            data = doc.to_dict() or {}
            activities_list.append({
                "id": doc.id,
                "activity": data.get("activity"),
                "done": bool(data.get("done", False)),
            })

        return {
            "id": doc_id,
            "user_uid": user_uid,
            "timestamp": timestamp,
            "action": "fetched_existing",
            "activities": activities_list,
        }

    # 2. JIKA BELUM ADA: Baru lakukan fetch ke AI dan Insert ke Firebase
    try:
        smoke_docs = (
            db.collection("smokeCount")
            .where(filter=FieldFilter("userID", "==", user_uid))
            .stream()
        )

        smoke_records = []
        for doc in smoke_docs:
            data = doc.to_dict() or {}
            doc_ts = data.get("timestamp", "")
            try:
                dt = _parse_any_date(doc_ts)
                smoke_records.append({"date": dt, "count": int(data.get("count", 0) or 0)})
            except ValueError:
                continue

        smoke_records.sort(key=lambda x: x["date"], reverse=True)
        today_dt = datetime.strptime(timestamp, "%Y-%m-%d")

        smoke_count_yesterday = 0
        for record in smoke_records:
            if record["date"] < today_dt:
                smoke_count_yesterday = max(0, record["count"])
                break

    except Exception as e:
        print(f"Error fetching smokeCount: {e}")
        smoke_count_yesterday = 0

    target_activities_count = _compute_target_activity_count(smoke_count_yesterday)

    # Ambil riwayat medis singkat pengguna (jika ada) untuk memastikan aktivitas aman & relevan
    medical_history = ""
    try:
        user_snap = db.collection("accounts").document(user_uid).get()
        if user_snap.exists:
            medical_history = str((user_snap.to_dict() or {}).get("history") or "").strip()
    except Exception:
        medical_history = ""

    history_note = (
        f"Riwayat kesehatan pengguna: {medical_history}. Pastikan seluruh aktivitas aman bagi kondisi ini."
        if medical_history
        else "Riwayat kesehatan khusus tidak tercatat."
    )

    genai.configure(api_key=os.getenv("GOOGLE_API_KEY"))
    model = genai.GenerativeModel("gemini-2.5-flash")

    prompt = f"""
    Anda adalah konselor klinis berhenti merokok dan kesehatan paru.
    Pengguna ini sedang dalam program berhenti merokok.
    Kemarin, pengguna mengonsumsi {smoke_count_yesterday} batang rokok.
    {history_note}

    Berikan TEPAT {target_activities_count} aktivitas harian dalam Bahasa Indonesia yang:
    1. EFEKTIF & BERDAMPAK LANGSUNG untuk menggantikan kebiasaan merokok, meredakan craving (keinginan merokok), atau membantu pemulihan fungsi paru.
    2. MUDAH DIKERJAKAN hari ini oleh siapa saja tanpa alat mahal, dengan durasi/target konkret (sekitar 2–15 menit).
    3. Beragam dan berbasis metode klinis berhenti merokok (kombinasikan kategori berikut):
       - Strategi 4D: Delay (menunda 5–10 menit), Deep Breathing (pernapasan pursed-lip / diafragma), Drink Water (minum air putih perlahan), Distract sehat.
       - Substitusi oral & tangan (mis. permen karet bebas gula, potongan buah, sikat gigi setelah makan, meremas stress ball).
       - Gerak fisik ringan & relaksasi (mis. jalan kaki santai 10 menit, peregangan dada/bahu 5 menit, membasuh wajah dengan air dingin).
       - Manajemen pemicu/lingkungan (mis. menyingkirkan asbak/korek, mengganti rutinitas kopi-rokok dengan teh hangat tanpa gula, menjauhi area berasap).
    4. LARANGAN KERAS: JANGAN PERNAH menyarankan aktivitas sepele, tidak relevan, atau berbasis layar/gadget seperti mengganti wallpaper HP, merapikan foto/ikon HP, bermain game HP, scrolling media sosial, belanja online, menonton TV/film acak, atau aktivitas pasif lain yang tidak membantu mengatasi kebiasaan merokok.
    5. Setiap item maksimal 16 kata, jelas, operasional, dan tanpa nomor urut di awal kalimat.

    Format output HARUS HANYA berupa array JSON valid berisi tepat {target_activities_count} string, tanpa markdown dan tanpa penjelasan tambahan.
    Contoh output valid untuk 3 aktivitas:
    ["Lakukan napas pursed-lip (tarik 2 detik, hembus 4 detik) selama 3 menit saat craving", "Minum segelas air putih dingin perlahan ketika dorongan merokok muncul", "Jalan kaki santai 10 menit di luar ruangan setelah makan"]
    """

    try:
        response = model.generate_content(
            prompt,
            generation_config={"temperature": 0.4},
        )
        raw_text = response.text.strip()
        raw_text = re.sub(r"^```(?:json)?|```$", "", raw_text, flags=re.M).strip()
        parsed = json.loads(raw_text)
        if not isinstance(parsed, list):
            raise ValueError("Invalid JSON list from Gemini")
        activities_list = _sanitize_and_validate_activities(parsed, target_activities_count)
    except Exception as e:
        print(f"Error calling Gemini or parsing JSON: {e}")
        activities_list = _sanitize_and_validate_activities([], target_activities_count)

    # Gunakan deterministic ID agar tidak terjadi duplikasi dokumen harian
    daily_activity_id = f"{user_uid}_{timestamp}"
    db.collection(DAILY_ACT_COL).document(daily_activity_id).set({
        "userID": user_uid,
        "timestamp": timestamp,
    })

    saved_activities = []
    for act in activities_list[:target_activities_count]:
        act_id = _new_id()
        act_data = {
            "activity": str(act),
            "done": False,
        }

        db.collection(DAILY_ACT_COL).document(daily_activity_id) \
          .collection(ACT_SUB_COL).document(act_id).set(act_data)

        saved_activities.append({
            "id": act_id,
            **act_data,
        })

    return {
        "id": daily_activity_id,
        "user_uid": user_uid,
        "timestamp": timestamp,
        "action": "generated_and_inserted",
        "activities": saved_activities,
    }


def update_activity_status(
    daily_activity_id: str,
    activity_id: str,
    is_done: bool,
    current_user: Optional[Dict[str, Any]] = None,
) -> dict:
    """Mengupdate status done pada sub-collection activities dengan verifikasi kepemilikan."""
    parent_ref = db.collection(DAILY_ACT_COL).document(daily_activity_id)
    parent_doc = parent_ref.get()
    if not parent_doc.exists:
        return None

    parent_data = parent_doc.to_dict() or {}
    owner_uid = parent_data.get("userID")
    if current_user is not None and owner_uid:
        assert_patient_access(current_user, owner_uid)

    activity_ref = parent_ref.collection(ACT_SUB_COL).document(activity_id)
    activity_doc = activity_ref.get()
    if not activity_doc.exists:
        return None

    activity_ref.update({
        "done": bool(is_done),
    })

    return {
        "daily_activity_id": daily_activity_id,
        "activity_id": activity_id,
        "done": bool(is_done),
    }


def get_weekly_activity_report(user_id: str, end_timestamp: str) -> list:
    """
    Mengambil data jumlah aktivitas yang selesai (done == True) selama 7 hari ke belakang.
    Format input end_timestamp: dd/mm/yyyy atau YYYY-MM-DD
    """
    end_date = _parse_any_date(end_timestamp)

    date_list_db = [(end_date - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]
    date_list_db.reverse()

    date_list_display = [(end_date - timedelta(days=i)).strftime("%d/%m/%Y") for i in range(7)]
    date_list_display.reverse()

    docs = (
        db.collection(DAILY_ACT_COL)
        .where(filter=FieldFilter("userID", "==", user_id))
        .where(filter=FieldFilter("timestamp", "in", date_list_db))
        .stream()
    )

    db_data = {}
    for doc in docs:
        data = doc.to_dict() or {}
        timestamp_db = data.get("timestamp")

        sub_docs = (
            doc.reference.collection(ACT_SUB_COL)
            .where(filter=FieldFilter("done", "==", True))
            .stream()
        )

        done_count = sum(1 for _ in sub_docs)
        db_data[timestamp_db] = max(db_data.get(timestamp_db, 0), done_count)

    report_data = []
    for i in range(7):
        db_format = date_list_db[i]
        display_format = date_list_display[i]

        report_data.append({
            "timestamp": display_format,
            "count": db_data.get(db_format, 0),
        })

    return report_data


def get_activity_streak(user_id: str, today_timestamp: str) -> int:
    """
    Menghitung jumlah hari berturut-turut user menyelesaikan minimal 1 aktivitas.
    Input today_timestamp: dd/mm/yyyy atau YYYY-MM-DD
    """
    today_date = _parse_any_date(today_timestamp)

    streak_count = 0
    current_date = today_date

    while True:
        date_str_db = current_date.strftime("%Y-%m-%d")

        doc_id, _ = _find_daily_activity_doc(user_id, date_str_db)
        if not doc_id:
            if current_date == today_date:
                current_date -= timedelta(days=1)
                continue
            else:
                break

        sub_docs = (
            db.collection(DAILY_ACT_COL)
            .document(doc_id)
            .collection(ACT_SUB_COL)
            .where(filter=FieldFilter("done", "==", True))
            .limit(1)
            .stream()
        )

        has_done = any(True for _ in sub_docs)

        if has_done:
            streak_count += 1
            current_date -= timedelta(days=1)
        else:
            if current_date == today_date:
                current_date -= timedelta(days=1)
            else:
                break

    return streak_count
