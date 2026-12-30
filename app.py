import os
import re
import io
import json
import time
import hmac
import hashlib
import base64
import urllib.parse
import requests
from datetime import date
from functools import wraps
from PIL import Image
from flask import Flask, jsonify, redirect, render_template_string, request, session, url_for
from supabase import Client, create_client
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ.get("FLASK_SECRET_KEY", "clinicdesk_secure_random_secret_key")
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# ClinicDesk Supabase Credentials
SUPABASE_URL = "https://pfmldhpidblncypuagld.supabase.co"
SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InBmbWxkaHBpZGJsbmN5cHVhZ2xkIiwicm9sZSI6ImFub24iLCJpYXQiOjE3OTQ2NTM2MjEsImV4cCI6MjExMDIyOTYyMX0.SI7i2c5IeGwP3T3qi0GaCEPU-WUeRFP2T4oh0Ioun0c"
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

KEY_FILE = ".gemini_key.txt"
AYUPULSE_BASE_URL = "https://ayupulse-h34b.onrender.com"

# Fast local lookup dictionary for common Indian OPD brand -> active salt(s)
KNOWN_MEDICINE_SALTS = {
    "crocin": "Paracetamol",
    "dolo": "Paracetamol",
    "calpol": "Paracetamol",
    "pacimol": "Paracetamol",
    "paracetamol": "Paracetamol",
    "pan-d": "Pantoprazole + Domperidone",
    "pan d": "Pantoprazole + Domperidone",
    "pantop": "Pantoprazole",
    "augmentin": "Amoxicillin + Clavulanic Acid",
    "amoxyclav": "Amoxicillin + Clavulanic Acid",
    "azithral": "Azithromycin",
    "allegra": "Fexofenadine",
    "montair lc": "Montelukast + Levocetirizine",
    "montair": "Montelukast",
    "zerodol-sp": "Aceclofenac + Paracetamol + Serratiopeptidase",
    "zerodol sp": "Aceclofenac + Paracetamol + Serratiopeptidase",
    "combiflam": "Ibuprofen + Paracetamol",
    "telma": "Telmisartan",
    "glycomet-gp": "Glimepiride + Metformin",
    "glycomet gp": "Glimepiride + Metformin",
    "metformin": "Metformin",
    "becosules z": "Vitamin B-Complex + Zinc",
    "becosules": "Vitamin B-Complex",
    "grilinctus": "Dextromethorphan + Chlorpheniramine + Guaifenesin",
    "ondem": "Ondansetron",
    "cetirizine": "Cetirizine",
    "levodopa": "Levodopa (often with Carbidopa or Benserazide)",
    "levadopa": "Levodopa (often with Carbidopa or Benserazide)",
    "syndopa": "Levodopa + Carbidopa",
    "madopar": "Levodopa + Benserazide",
}

_SALT_CACHE = {}


def get_db():
    """Returns a Supabase client with the logged-in doctor's JWT when available."""
    token = session.get("access_token")
    if token:
        try:
            authed = create_client(SUPABASE_URL, SUPABASE_KEY)
            authed.postgrest.auth(token)
            return authed
        except Exception:
            try:
                supabase.postgrest.auth(token)
            except Exception:
                pass
    return supabase


def get_active_gemini_key():
    """Reads the Gemini API key from Render environment variables or local fallback."""
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    if os.path.exists(KEY_FILE):
        with open(KEY_FILE, "r") as f:
            saved_key = f.read().strip()
            if saved_key:
                return saved_key
    return ""


def make_clinic_slug(clinic_name, user_id):
    """Generates a deterministic, URL-safe clinic check-in slug."""
    base = re.sub(r'[^a-z0-9]+', '-', (clinic_name or 'clinic').lower()).strip('-') or 'clinic'
    suffix = hashlib.sha256(str(user_id).encode('utf-8')).hexdigest()[:6]
    return f"{base[:28]}-{suffix}"


def resolve_clinic_by_slug(clinic_slug):
    """Finds the clinic record matching a QR check-in slug."""
    slug_clean = (clinic_slug or '').strip().lower()
    if not slug_clean:
        return None
    try:
        res = supabase.table('clinics').select('*').execute()
        for row in (res.data or []):
            uid = str(row.get('user_id') or '')
            cname = row.get('clinic_name') or 'ClinicDesk'
            expected = make_clinic_slug(cname, uid)
            if slug_clean == expected or slug_clean == uid.lower():
                row['clinic_slug'] = expected
                return row
    except Exception:
        pass
    return None


def get_clinic_info(user_id):
    """Fetches clinic, doctor display details, slug, and 4-digit PIN for a given user_id."""
    default_slug = make_clinic_slug("ClinicDesk", user_id or "default")
    if not user_id:
        return {
            "clinic_name": "ClinicDesk",
            "doctor_name": "Doctor",
            "doctor_pin": "1234",
            "clinic_slug": default_slug,
        }
    try:
        db = get_db()
        res = db.table('clinics').select('*').eq('user_id', user_id).execute()
        if res.data:
            row = res.data[0]
            cname = row.get("clinic_name") or "ClinicDesk"
            return {
                "clinic_name": cname,
                "doctor_name": row.get("doctor_name") or "Doctor",
                "doctor_pin": str(row.get("doctor_pin") or "1234"),
                "clinic_slug": make_clinic_slug(cname, user_id),
            }
    except Exception:
        pass
    return {
        "clinic_name": "ClinicDesk",
        "doctor_name": "Doctor",
        "doctor_pin": "1234",
        "clinic_slug": default_slug,
    }


def normalize_med_key(med_label):
    """Normalizes medicine name for consistent repetition counting (e.g., 'Tab. Crocin 650mg' -> 'crocin 650mg')."""
    s = re.sub(r'\b(tab|cap|syp|inj|drop|drops|gel|cream|oint|ointment)\.?\s*', '', str(med_label or '').lower())
    s = re.sub(r'[^a-z0-9\s]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def resolve_medicine_salt(med_name):
    """Finds the generic salt composition of a medicine using local dict, Supabase cache, or Gemini AI."""
    norm = normalize_med_key(med_name)
    if not norm:
        return ""

    if norm in _SALT_CACHE:
        return _SALT_CACHE[norm]

    for key, salt in KNOWN_MEDICINE_SALTS.items():
        if key in norm or norm in key:
            _SALT_CACHE[norm] = salt
            return salt

    try:
        db = get_db()
        res = db.table('medicine_salts').select('salt_composition').eq('med_key', norm).limit(1).execute()
        if res.data and res.data[0].get('salt_composition'):
            salt_val = res.data[0]['salt_composition'].strip()
            _SALT_CACHE[norm] = salt_val
            return salt_val
    except Exception:
        pass

    api_key = get_active_gemini_key()
    if api_key:
        try:
            url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": api_key
            }
            payload = {
                "contents": [
                    {
                        "parts": [
                            {
                                "text": (
                                    f"What is the active generic salt / composition of the medicine '{med_name}'? "
                                    "Reply ONLY with the salt name(s) separated by ' + ' (for example: 'Paracetamol' or 'Pantoprazole + Domperidone'). "
                                    "Do not include sentences, brand explanations, or extra text."
                                )
                            }
                        ]
                    }
                ]
            }
            resp = requests.post(url, headers=headers, json=payload, timeout=20)
            data = resp.json()
            if "candidates" in data:
                raw_salt = data["candidates"][0]["content"]["parts"][0]["text"].strip()
                clean_salt = re.sub(r'^[\*\-\•\#\s]+', '', raw_salt).replace('**', '').splitlines()[0].strip()
                if clean_salt:
                    _SALT_CACHE[norm] = clean_salt
                    try:
                        db = get_db()
                        db.table('medicine_salts').upsert({
                            "med_key": norm,
                            "brand_sample": med_name.strip(),
                            "salt_composition": clean_salt
                        }).execute()
                    except Exception:
                        pass
                    return clean_salt
        except Exception:
            pass

    return ""


def extract_rx_entries_from_notes(notes_text):
    """Extracts prescribed medicine names, salts, doses, timings, and durations from a visit's notes block."""
    items = []
    for line in (notes_text or '').splitlines():
        m = re.match(r'^\d+\.\s*(.+?)\s+—\s+\[(.+?)\]\s+\((.+?)\)\s+for\s+(.+)$', line.strip())
        if m:
            raw_med_part = m.group(1).strip()
            salt_match = re.search(r'\s*\[Salt:\s*(.+?)\]\s*$', raw_med_part, re.IGNORECASE)
            if salt_match:
                med_only = raw_med_part[:salt_match.start()].strip()
                salt_val = salt_match.group(1).strip()
            else:
                med_only = raw_med_part
                salt_val = resolve_medicine_salt(med_only)

            items.append({
                "name": med_only,
                "salt": salt_val,
                "dose": m.group(2).strip(),
                "timing": m.group(3).strip(),
                "dur": m.group(4).strip()
            })
    return items


def build_medicine_repetition_stats(patient_visits, clinic_visits):
    """Computes per-patient and clinic-wide counts for prescribed medicines AND active salts."""
    patient_med_history = {}
    patient_salt_history = {}

    for v in (patient_visits or []):
        v_date = str(v.get('visit_date') or v.get('created_at') or '')[:10]
        seen_med_in_visit = set()
        seen_salt_in_visit = set()

        for item in extract_rx_entries_from_notes(v.get('notes') or ''):
            key = normalize_med_key(item["name"])
            if key:
                entry = patient_med_history.setdefault(key, {
                    "display": item["name"],
                    "salt": item.get("salt") or "",
                    "count": 0,
                    "dates": []
                })
                entry["count"] += 1
                if v_date and v_date not in seen_med_in_visit:
                    entry["dates"].append(v_date)
                    seen_med_in_visit.add(v_date)

            salt_str = (item.get("salt") or "").strip()
            if salt_str:
                s_key = salt_str.lower()
                s_entry = patient_salt_history.setdefault(s_key, {
                    "salt": salt_str,
                    "count": 0,
                    "brands": [],
                    "dates": []
                })
                s_entry["count"] += 1
                if item["name"] not in s_entry["brands"]:
                    s_entry["brands"].append(item["name"])
                if v_date and v_date not in seen_salt_in_visit:
                    s_entry["dates"].append(v_date)
                    seen_salt_in_visit.add(v_date)

    clinic_med_counts = {}
    clinic_salt_counts = {}

    for v in (clinic_visits or []):
        for item in extract_rx_entries_from_notes(v.get('notes') or ''):
            key = normalize_med_key(item["name"])
            if key:
                c_entry = clinic_med_counts.setdefault(key, {
                    "display": item["name"],
                    "count": 0
                })
                c_entry["count"] += 1

            salt_str = (item.get("salt") or "").strip()
            if salt_str:
                s_key = salt_str.lower()
                cs_entry = clinic_salt_counts.setdefault(s_key, {
                    "salt": salt_str,
                    "count": 0
                })
                cs_entry["count"] += 1

    crocin_patient = {"count": 0, "dates": [], "display": "Crocin"}
    for key, val in patient_med_history.items():
        if "crocin" in key:
            crocin_patient["count"] += val["count"]
            crocin_patient["dates"].extend(val["dates"])
            crocin_patient["display"] = val["display"]

    crocin_clinic_count = 0
    for key, val in clinic_med_counts.items():
        if "crocin" in key:
            crocin_clinic_count += val["count"]

    paracetamol_patient_count = 0
    paracetamol_patient_brands = []
    for s_key, s_val in patient_salt_history.items():
        if "paracetamol" in s_key:
            paracetamol_patient_count += s_val["count"]
            paracetamol_patient_brands.extend(s_val["brands"])

    paracetamol_clinic_count = 0
    for s_key, s_val in clinic_salt_counts.items():
        if "paracetamol" in s_key:
            paracetamol_clinic_count += s_val["count"]

    top_clinic_meds = sorted(
        clinic_med_counts.values(),
        key=lambda x: x["count"],
        reverse=True
    )[:6]

    return {
        "patient_med_history": patient_med_history,
        "patient_salt_history": patient_salt_history,
        "crocin_patient": crocin_patient,
        "crocin_clinic_count": crocin_clinic_count,
        "paracetamol_patient_count": paracetamol_patient_count,
        "paracetamol_patient_brands": sorted(set(paracetamol_patient_brands)),
        "paracetamol_clinic_count": paracetamol_clinic_count,
        "top_clinic_meds": top_clinic_meds
    }


def generate_share_token(patient_id, phone):
    """Generates a deterministic, unguessable read-only share token per patient."""
    raw = f"{patient_id}:{phone}".encode("utf-8")
    return hmac.new(app.secret_key.encode("utf-8"), raw, hashlib.sha256).hexdigest()[:16]


def format_whatsapp_phone(phone):
    """Formats Indian 10-digit numbers with 91 country code for wa.me links."""
    digits = "".join(filter(str.isdigit, str(phone or "")))
    if len(digits) == 10:
        return f"91{digits}"
    return digits


def compress_image_for_ocr(file_bytes, mime_type):
    """Resizes large phone photos to max 1600px JPEG to prevent Render OOM and speed up OCR."""
    if not mime_type or not mime_type.startswith("image/"):
        return file_bytes, mime_type
    try:
        img = Image.open(io.BytesIO(file_bytes))
        if img.mode in ("RGBA", "P"):
            img = img.convert("RGB")
        img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return file_bytes, mime_type


def clean_markdown_for_chart(text):
    """Strips raw ## and ** Markdown syntax into clean, readable clinical formatting."""
    if not text:
        return ""
    cleaned_lines = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("## "):
            title = re.sub(r'[#*]+', '', s).strip().upper()
            cleaned_lines.append(f"\n=== {title} ===")
        elif s.startswith("### "):
            subtitle = re.sub(r'[#*]+', '', s).strip()
            cleaned_lines.append(f"\n[{subtitle}]")
        else:
            line_clean = s.replace("**", "").replace("__", "")
            if line_clean.startswith("- "):
                line_clean = "• " + line_clean[2:]
            cleaned_lines.append(line_clean)
    return "\n".join(cleaned_lines).strip()


def has_true_abnormal_finding(text):
    """
    Returns True only if text actually indicates an abnormal finding,
    avoiding false positives on negated phrases like 'No acute osseous abnormality detected'.
    """
    if not text:
        return False
    s = str(text).strip()
    upper_s = s.upper()
    if "ABNORMAL" not in upper_s:
        return False

    # Strip leading 'ABNORMAL [...]:' or 'ABNORMAL:' wrapper if inspecting inner wording
    inner = re.sub(r'^(?:⚠️\s*)?ABNORMAL(?:\s*\[[^\]]+\])?\s*:\s*', '', s, flags=re.IGNORECASE).strip()
    # Remove common negated phrases that contain the word 'abnormal' / 'abnormality'
    negation_patterns = [
        r'\bno\s+(?:acute|obvious|significant|definite|focal|evident|osseous|visible|major)?\s*(?:[a-z]+\s+)?abnormal(?:ity|ities)?\b',
        r'\bwithout\s+(?:any\s+)?(?:acute|significant|obvious)?\s*(?:[a-z]+\s+)?abnormal(?:ity|ities)?\b',
        r'\bnil\s+abnormal(?:ity|ities)?\b',
        r'\bnegative\s+for\s+abnormal(?:ity|ities)?\b',
        r'\bfree\s+of\s+abnormal(?:ity|ities)?\b',
        r'\bno\s+abnormality\s+detected\b',
        r'\bunremarkable\b',
    ]
    cleaned_inner = inner
    for pat in negation_patterns:
        cleaned_inner = re.sub(pat, '', cleaned_inner, flags=re.IGNORECASE)

    # If the word 'abnormal' still remains after stripping negated phrases, it's a real flag
    return bool(re.search(r'\babnormal(?:ity|ities)?\b', cleaned_inner, flags=re.IGNORECASE))


def build_report_abnormal_tag(report_label, ai_diag):
    """Builds a distinct per-report abnormal or normal tag without false positives on negated wording."""
    clean_diag = (ai_diag or "Reviewed").strip()
    if has_true_abnormal_finding(clean_diag):
        detail = re.sub(r'^ABNORMAL\s*:\s*', '', clean_diag, flags=re.IGNORECASE).strip()
        return f"ABNORMAL [{report_label}]: {detail}"
    detail = re.sub(r'^ABNORMAL\s*:\s*', '', clean_diag, flags=re.IGNORECASE).strip()
    return f"NORMAL [{report_label}]: {detail}"


def render_diagnosis_badges(raw_diag):
    """Renders each report's ABNORMAL or NORMAL status as a distinct separate badge."""
    if not raw_diag:
        return ""
    badges = ""
    for part in str(raw_diag).split('|'):
        p_clean = part.strip()
        if not p_clean:
            continue
        upper_p = p_clean.upper()
        if upper_p.startswith('NORMAL ['):
            badges += f'<span class="badge bg-success-subtle text-success border border-success me-1 mb-1">✅ {p_clean}</span>'
        elif has_true_abnormal_finding(p_clean):
            badges += f'<span class="badge bg-danger text-white me-1 mb-1">⚠️ {p_clean}</span>'
        elif upper_p.startswith('ABNORMAL ['):
            fixed_label = re.sub(r'^ABNORMAL\s*\[', 'NORMAL [', p_clean, flags=re.IGNORECASE)
            badges += f'<span class="badge bg-success-subtle text-success border border-success me-1 mb-1">✅ {fixed_label}</span>'
        else:
            badges += f'<span class="badge bg-info text-dark me-1 mb-1">{p_clean}</span>'
    return badges


def render_visit_notes_with_report_alerts(notes_text):
    """
    Renders visit notes with per-report visual cards and separate abnormal/normal callouts
    for every submitted report/scan so multi-report abnormalities are never buried together.
    """
    if not notes_text:
        return '<p class="mt-2 mb-2 text-muted">No notes recorded.</p>'

    blocks = re.split(r'(?=^---\s+.+?\s+---$)', str(notes_text).strip(), flags=re.MULTILINE)
    html_parts = []

    for blk in blocks:
        blk_s = blk.strip()
        if not blk_s:
            continue

        header_match = re.match(r'^---\s+(.+?)\s+---\s*\n?(.*)$', blk_s, flags=re.DOTALL)
        if header_match:
            report_title = header_match.group(1).strip()
            report_body = header_match.group(2).strip()

            abnormal_lines = []
            formatted_lines = []
            for line in report_body.splitlines():
                line_s = line.strip()
                if has_true_abnormal_finding(line_s) and "AI Preliminary Image Observation" not in line_s:
                    clean_ab = re.sub(r'^[•\-\*\s]*(?:⚠️\s*)?ABNORMAL\s*:\s*', '', line_s, flags=re.IGNORECASE).strip()
                    if clean_ab:
                        abnormal_lines.append(clean_ab)
                    formatted_lines.append(f'<div class="text-danger fw-semibold">{line}</div>')
                elif "Verified by Radiologist" in line_s:
                    formatted_lines.append(f'<div class="text-success fw-bold mb-1">{line}</div>')
                else:
                    formatted_lines.append(f'<div>{line}</div>')

            if abnormal_lines:
                ab_summary = "; ".join(abnormal_lines[:4])
                status_banner = f"""
                <div class="alert alert-danger py-1 px-2 mb-2 small fw-semibold">
                    ⚠️ Abnormal Finding ({report_title}): {ab_summary}
                </div>
                """
                border_cls = "border-danger"
                header_cls = "bg-danger-subtle text-danger"
            else:
                status_banner = f"""
                <div class="alert alert-success py-1 px-2 mb-2 small fw-semibold">
                    ✅ No Abnormal Values Flagged ({report_title})
                </div>
                """
                border_cls = "border-success-subtle"
                header_cls = "bg-light text-dark"

            body_html = "".join(formatted_lines)
            html_parts.append(f"""
            <div class="card {border_cls} mb-2">
                <div class="card-header {header_cls} py-1 px-3 fw-bold small">
                    📄 {report_title}
                </div>
                <div class="card-body py-2 px-3 small">
                    {status_banner}
                    <div>{body_html}</div>
                </div>
            </div>
            """)
        else:
            html_parts.append(f'<p class="mt-2 mb-2" style="white-space: pre-line;">{blk_s}</p>')

    return "".join(html_parts)


def _call_gemini_multimodal(parts, timeout=90):
    """Calls Gemini with a list of text/inline_data parts across fallback models."""
    api_key = get_active_gemini_key()
    if not api_key:
        return None, "AI API Key not configured."

    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key
    }
    payload = {
        "contents": [
            {
                "parts": parts
            }
        ]
    }
    models_to_try = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    errors = []

    for model_name in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
            result = response.json()
            if "candidates" in result:
                text = result["candidates"][0]["content"]["parts"][0]["text"]
                return text, None
            err_msg = result.get("error", {}).get("message", str(result))
            errors.append(f"{model_name}: {err_msg}")
        except Exception as e:
            errors.append(f"{model_name}: {str(e)}")
            time.sleep(1)

    return None, " | ".join(errors)


def extract_medical_file_with_ai(file_bytes, mime_type, document_type="Prescription"):
    """Scan-aware medical OCR with radiology observation disclaimer and abnormal value alerts."""
    if not get_active_gemini_key():
        return "AI API Key not configured.", "OCR skipped. Please verify GEMINI_API_KEY in server environment."

    file_bytes, mime_type = compress_image_for_ocr(file_bytes, mime_type)

    imaging_types = {"X-Ray", "Ultrasound", "MRI"}
    is_imaging_scan = document_type in imaging_types

    if is_imaging_scan:
        prompt_text = (
            f"You are assisting a physician reviewing a {document_type} image or report. "
            "Extract visible anatomical observations, printed film labels, measurements, or report text strictly in two sections:\n"
            "DIAGNOSIS: [If abnormal findings exist, write 'ABNORMAL: <key finding> | <scan region/impression>', otherwise write '<scan region/impression>']\n"
            "NOTES: [Detailed visual observations, measurements (prefix abnormal findings with '⚠️ ABNORMAL:'), and printed text clearly]"
        )
    else:
        prompt_text = (
            f"Extract the medical details from this {document_type} strictly in two sections:\n"
            "DIAGNOSIS: [If any lab value or finding is out of reference range/abnormal, start with 'ABNORMAL: <abnormal items> | ' followed by conditions/tests separated by commas; otherwise list conditions/tests separated by commas]\n"
            "NOTES: [All medications (include generic salt in brackets if visible), dosages, lab values (prefix out-of-range values with '⚠️ ABNORMAL:'), and doctor instructions clearly]"
        )

    encoded_data = base64.b64encode(file_bytes).decode('utf-8')
    parts = [
        {"text": prompt_text},
        {
            "inline_data": {
                "mime_type": mime_type,
                "data": encoded_data
            }
        }
    ]

    text, err = _call_gemini_multimodal(parts, timeout=90)
    if text:
        diagnosis = "AI Extracted Report"
        notes = text

        if "DIAGNOSIS:" in text and "NOTES:" in text:
            seg = text.split("NOTES:", 1)
            diag_part = seg[0].replace("DIAGNOSIS:", "").strip()
            if diag_part:
                clean_items = [
                    re.sub(r'^[\*\-\•\#\s]+', '', line).replace('**', '').replace('*', '').strip()
                    for line in diag_part.splitlines()
                    if line.strip()
                ]
                clean_diag = ", ".join([item for item in clean_items if item])
                if clean_diag:
                    diagnosis = clean_diag[:97] + "..." if len(clean_diag) > 100 else clean_diag
            notes = seg[1].strip()

        notes = clean_markdown_for_chart(notes)

        if is_imaging_scan:
            notes = f"⚠️ [AI Preliminary Image Observation — Verify with Radiologist Report]\n{notes}"

        return diagnosis, notes

    return "General Consultation", f"Gemini API Error: {err}"


def analyze_xray_and_report_comparison(processed_files):
    """
    When both an X-Ray image and a Lab/Radiology Report (PDF/image) are uploaded together,
    independently inspects the X-Ray image first, extracts the lab/radiologist finding second,
    and produces a structured comparison for the consulting doctor.
    Returns (combined_diagnosis, comparison_notes) or (None, None) if not applicable.
    """
    xray_items = [item for item in processed_files if item[4] == "X-Ray"]
    report_items = [item for item in processed_files if item[4] != "X-Ray"]

    if not xray_items or not report_items:
        return None, None

    if not get_active_gemini_key():
        return None, None

    parts = []
    prompt_intro = (
        "You are assisting a consulting physician. The patient brought BOTH:\n"
        "1) One or more X-Ray image(s) (the black diagnostic radiograph)\n"
        "2) One or more Lab / Radiologist Report file(s) (such as a PDF or report sheet)\n\n"
        "IMPORTANT INSTRUCTIONS TO PREVENT BIAS:\n"
        "- Step 1: First inspect the X-Ray image(s) on their own (visible region, clarity/quality, notable visual features or areas to double-check).\n"
        "- Step 2: Extract the lab/radiologist doctor's written finding/impression from the report file(s).\n"
        "- Step 3: Compare the Lab Doctor's Finding against the AI Visual Observation—highlight where they align, note any additional visual point or discrepancy for the consulting doctor to verify, and include a clear clinical disclaimer that this is assistive support only.\n\n"
        "Respond strictly in this format:\n"
        "DIAGNOSIS: [If abnormal or mismatch exists, start with 'ABNORMAL: <key finding> | <region/comparison>', otherwise '<region> — Lab & AI Review']\n"
        "NOTES:\n"
        "1. LAB DOCTOR'S FINDING (FROM REPORT):\n...\n"
        "2. AI VISUAL OBSERVATION (FROM X-RAY IMAGE):\n...\n"
        "3. DOCTOR VS. AI COMPARISON & ALIGNMENT CHECK:\n...\n"
        "4. CLINICAL NOTE: Assistive screening summary for the consulting doctor; confirm with certified radiologist and clinical correlation."
    )
    parts.append({"text": prompt_intro})

    for idx, orig_name, f_bytes, f_mime, f_doc_type in xray_items:
        parts.append({"text": f"[Attached {f_doc_type} #{idx}: {orig_name}]"})
        parts.append({
            "inline_data": {
                "mime_type": f_mime,
                "data": base64.b64encode(f_bytes).decode("utf-8")
            }
        })

    for idx, orig_name, f_bytes, f_mime, f_doc_type in report_items:
        parts.append({"text": f"[Attached {f_doc_type} #{idx}: {orig_name}]"})
        parts.append({
            "inline_data": {
                "mime_type": f_mime,
                "data": base64.b64encode(f_bytes).decode("utf-8")
            }
        })

    text, err = _call_gemini_multimodal(parts, timeout=90)
    if not text:
        return None, None

    diagnosis = "X-Ray & Lab Report Comparison"
    notes = text
    if "DIAGNOSIS:" in text and "NOTES:" in text:
        seg = text.split("NOTES:", 1)
        diag_part = seg[0].replace("DIAGNOSIS:", "").strip()
        if diag_part:
            clean_items = [
                re.sub(r'^[\*\-\•\#\s]+', '', line).replace('**', '').replace('*', '').strip()
                for line in diag_part.splitlines()
                if line.strip()
            ]
            clean_diag = ", ".join([item for item in clean_items if item])
            if clean_diag:
                diagnosis = clean_diag[:97] + "..." if len(clean_diag) > 100 else clean_diag
        notes = seg[1].strip()

    notes = clean_markdown_for_chart(notes)
    return diagnosis, f"--- X-Ray + Report Side-by-Side AI Comparison ---\n{notes}"


def render_attachments_gallery(prescriptions_list, max_height="140px", show_large_link=False):
    """Renders all attached scans/reports for a single visit in a clean horizontal grid."""
    if not prescriptions_list:
        return ""
    cards = ""
    for idx, rx in enumerate(prescriptions_list, 1):
        rx_url = rx.get('prescription_url', '')
        doc_type = rx.get('document_type', 'Report')
        if rx_url.lower().endswith('.pdf'):
            preview = f'<a href="{rx_url}" target="_blank" class="btn btn-sm btn-outline-secondary d-block">📄 Open PDF #{idx}</a>'
        else:
            preview = f'''
            <a href="{rx_url}" target="_blank">
                <img src="{rx_url}" alt="{doc_type}" class="img-thumbnail" style="max-height: {max_height}; object-fit: contain;">
            </a>
            '''
        link_label = "🔍 Open High-Res" if show_large_link else "🔍 View Full"
        cards += f"""
        <div class="border rounded p-2 bg-light text-center" style="min-width: 150px;">
            <span class="badge bg-secondary mb-1 d-block">{doc_type} (#{idx})</span>
            <div>{preview}</div>
            <div class="mt-1">
                <a href="{rx_url}" target="_blank" class="text-decoration-none small">{link_label}</a>
            </div>
        </div>
        """
    return f'<div class="mt-3 d-flex flex-wrap gap-2">{cards}</div>'


def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user' not in session or 'user_id' not in session:
            return redirect(url_for('login', next=request.full_path))
        return f(*args, **kwargs)
    return decorated_function


def render_page(body_content, **kwargs):
    clinic_brand = session.get('clinic_name', 'ClinicDesk')
    role_mode = session.get('role_mode', 'doctor')
    nav_links = ""

    if 'user' in session and 'user_id' in session:
        revenue_nav = '<a href="/revenue" class="btn btn-outline-light btn-sm me-2">💰 Revenue Reports</a>' if role_mode == 'doctor' else ''
        account_nav = '<a href="/account" class="btn btn-outline-light btn-sm me-2">⚙️ Account</a>' if role_mode == 'doctor' else ''
        mode_badge = (
            '<span class="badge bg-warning text-dark me-2">🖥️ Reception Mode</span>'
            if role_mode == 'reception'
            else '<span class="badge bg-light text-primary me-2">🩺 Doctor Mode</span>'
        )
        nav_links = f"""
            {mode_badge}
            <a href="/" class="btn btn-outline-light btn-sm me-2">Dashboard</a>
            <a href="/appointments" class="btn btn-outline-light btn-sm me-2">📅 Queue</a>
            {revenue_nav}
            <a href="/search" class="btn btn-outline-light btn-sm me-2">Search Patients</a>
            <a href="/register" class="btn btn-outline-light btn-sm me-2">Register Patient</a>
            {account_nav}
            <a href="/logout" class="btn btn-danger btn-sm">Logout</a>
        """
    else:
        nav_links = """
            <a href="/login" class="btn btn-outline-light btn-sm me-2">Doctor Login</a>
            <a href="/signup" class="btn btn-light btn-sm text-primary fw-semibold">Register New Clinic</a>
        """

    html = f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>{clinic_brand} | ClinicDesk SaaS</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
        <script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
        <style>
            .standee-6x4 {{
                width: 6in;
                height: 4in;
                max-width: 100%;
                margin: 0 auto;
                box-sizing: border-box;
                background: #ffffff;
                border: 2px solid #0d6efd;
                border-radius: 12px;
                padding: 0.25in;
                display: flex;
                flex-direction: column;
                justify-content: space-between;
                align-items: center;
                text-align: center;
            }}
            @media print {{
                @page {{
                    size: 6in 4in;
                    margin: 0;
                }}
                body * {{
                    visibility: hidden;
                }}
                #standeePrintArea, #standeePrintArea * {{
                    visibility: visible;
                }}
                #standeePrintArea {{
                    position: fixed;
                    left: 0;
                    top: 0;
                    width: 6in;
                    height: 4in;
                    margin: 0;
                    padding: 0;
                }}
                .standee-6x4 {{
                    width: 6in !important;
                    height: 4in !important;
                    max-width: 6in !important;
                    border: 1px solid #0d6efd;
                    border-radius: 0;
                }}
                .no-print {{
                    display: none !important;
                }}
            }}
        </style>
    </head>
    <body class="bg-light">
        <nav class="navbar navbar-dark bg-primary shadow-sm mb-4 no-print">
            <div class="container">
                <a class="navbar-brand fw-bold" href="/">🏥 {clinic_brand}</a>
                <div class="d-flex align-items-center flex-wrap gap-1">
                    {nav_links}
                </div>
            </div>
        </nav>
        <div class="container mb-5">
            {body_content}
        </div>
    </body>
    </html>
    """
    return render_template_string(html, **kwargs)


@app.route('/api/checkin/status/<clinic_slug>/<int:appt_id>')
def api_checkin_status(clinic_slug, appt_id):
    """Returns exact live queue position for a specific checked-in token (counts ONLY patients ahead)."""
    clinic = resolve_clinic_by_slug(clinic_slug)
    if not clinic:
        return jsonify({"ok": False}), 404
    clinic_uid = str(clinic.get('user_id'))
    today_str = str(date.today())
    try:
        today_appts = (
            supabase.table('appointments')
            .select('id, status, created_at')
            .eq('user_id', clinic_uid)
            .eq('appointment_date', today_str)
            .order('created_at')
            .order('id')
            .execute()
        ).data or []

        my_idx = next((idx for idx, a in enumerate(today_appts) if a.get('id') == appt_id), None)
        if my_idx is None:
            return jsonify({"ok": False}), 404

        my_status = today_appts[my_idx].get('status', 'Waiting')
        waiting_ahead = sum(
            1 for idx, a in enumerate(today_appts)
            if idx < my_idx and a.get('status') in ('Waiting', 'In Consultation')
        )
        return jsonify({
            "ok": True,
            "token": my_idx + 1,
            "status": my_status,
            "waiting_ahead": waiting_ahead
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/checkin/<clinic_slug>', methods=['GET', 'POST'])
def public_qr_checkin(clinic_slug):
    """Patient-facing mobile self-check-in page opened by scanning the clinic's QR code."""
    clinic = resolve_clinic_by_slug(clinic_slug)
    if not clinic:
        return "Invalid or inactive clinic QR check-in link.", 404

    clinic_uid = str(clinic.get('user_id'))
    clinic_name = clinic.get('clinic_name') or 'ClinicDesk'
    doctor_name = clinic.get('doctor_name') or 'Doctor'
    today_str = str(date.today())

    error = None
    assigned_token = None
    assigned_appt_id = None
    waiting_ahead = 0
    patient_name = ""
    patient_phone = ""

    if request.method == 'POST':
        patient_name = (request.form.get('name') or '').strip()
        raw_phone = (request.form.get('phone') or '').strip()
        digits_phone = "".join(filter(str.isdigit, raw_phone))
        age_raw = (request.form.get('age') or '').strip()
        gender = (request.form.get('gender') or 'Other').strip()

        if not patient_name or len(digits_phone) < 10:
            error = "Please enter your full name and a valid 10-digit mobile number."
        else:
            clean_phone = digits_phone[-10:]
            try:
                existing_p = (
                    supabase.table('patients')
                    .select('*')
                    .eq('user_id', clinic_uid)
                    .eq('phone', clean_phone)
                    .limit(1)
                    .execute()
                )
                if existing_p.data:
                    patient_id = existing_p.data[0]['id']
                    patient_name = existing_p.data[0].get('name') or patient_name
                else:
                    ins_p = supabase.table('patients').insert({
                        "user_id": clinic_uid,
                        "name": patient_name,
                        "phone": clean_phone,
                        "age": int(age_raw) if age_raw.isdigit() else None,
                        "gender": gender if gender in ("Male", "Female", "Other") else "Other",
                    }).execute()
                    patient_id = ins_p.data[0]['id']

                today_appts = (
                    supabase.table('appointments')
                    .select('id, patient_id, status, created_at')
                    .eq('user_id', clinic_uid)
                    .eq('appointment_date', today_str)
                    .order('created_at')
                    .order('id')
                    .execute()
                ).data or []

                existing_idx = next(
                    (idx for idx, a in enumerate(today_appts)
                     if a.get('patient_id') == patient_id and a.get('status') in ('Waiting', 'In Consultation')),
                    None
                )

                if existing_idx is not None:
                    assigned_token = existing_idx + 1
                    assigned_appt_id = today_appts[existing_idx].get('id')
                    waiting_ahead = sum(
                        1 for idx, a in enumerate(today_appts)
                        if idx < existing_idx and a.get('status') in ('Waiting', 'In Consultation')
                    )
                else:
                    ins_appt = supabase.table('appointments').insert({
                        "user_id": clinic_uid,
                        "patient_id": patient_id,
                        "appointment_date": today_str,
                        "time_slot": "QR Check-In",
                        "status": "Waiting",
                    }).execute()
                    assigned_appt_id = ins_appt.data[0]['id'] if ins_appt.data else None
                    assigned_token = len(today_appts) + 1
                    waiting_ahead = sum(
                        1 for a in today_appts
                        if a.get('status') in ('Waiting', 'In Consultation')
                    )

                patient_phone = clean_phone
            except Exception as e:
                error = f"Could not complete check-in: {str(e)}"

    current_waiting_count = 0
    try:
        q_rows = (
            supabase.table('appointments')
            .select('id, status')
            .eq('user_id', clinic_uid)
            .eq('appointment_date', today_str)
            .execute()
        ).data or []
        current_waiting_count = sum(1 for r in q_rows if r.get('status') == 'Waiting')
    except Exception:
        current_waiting_count = 0

    if assigned_token is not None:
        ahead_badge_html = (
            '<span id="aheadBadge" class="badge bg-success fs-6">🎉 You are Next! (0 Patients Ahead)</span>'
            if waiting_ahead == 0
            else f'<span id="aheadBadge" class="badge bg-dark fs-6">Patients Waiting Ahead: {waiting_ahead}</span>'
        )
        live_poll_script = ""
        if assigned_appt_id:
            live_poll_script = f"""
            <script>
                setInterval(async () => {{
                    try {{
                        const r = await fetch('/api/checkin/status/{clinic_slug}/{assigned_appt_id}');
                        const d = await r.json();
                        if (!d.ok) return;
                        const badge = document.getElementById('aheadBadge');
                        if (!badge) return;
                        if (d.status === 'Completed') {{
                            badge.className = 'badge bg-secondary fs-6';
                            badge.textContent = '✅ Consultation Completed';
                        }} else if (d.status === 'In Consultation') {{
                            badge.className = 'badge bg-primary fs-6';
                            badge.textContent = '🩺 Doctor is Calling You Now!';
                        }} else if (d.waiting_ahead === 0) {{
                            badge.className = 'badge bg-success fs-6';
                            badge.textContent = '🎉 You are Next! (0 Patients Ahead)';
                        }} else {{
                            badge.className = 'badge bg-dark fs-6';
                            badge.textContent = 'Patients Waiting Ahead: ' + d.waiting_ahead;
                        }}
                    }} catch (e) {{}}
                }}, 10000);
            </script>
            """

        status_block = f"""
        <div class="alert alert-success text-center p-4 rounded-3">
            <div class="text-uppercase small fw-bold text-success mb-1">Check-In Confirmed</div>
            <h1 class="display-3 fw-bold text-success mb-2">Token #{assigned_token}</h1>
            <p class="mb-1"><strong>Patient:</strong> {patient_name} ({patient_phone})</p>
            <p class="mb-2"><strong>Clinic:</strong> {clinic_name} — {doctor_name}</p>
            {ahead_badge_html}
            <p class="small text-muted mt-3 mb-0">Please stay seated in the waiting area. Your details are already live on the reception & doctor screen.</p>
        </div>
        <a href="/checkin/{clinic_slug}" class="btn btn-outline-primary w-100 mt-2">Register Another Family Member</a>
        {live_poll_script}
        """
    else:
        status_block = f"""
        {f'<div class="alert alert-danger">{error}</div>' if error else ''}
        <form method="POST">
            <div class="mb-3">
                <label class="form-label fw-semibold">Patient Full Name *</label>
                <input type="text" name="name" value="{patient_name}" class="form-control form-control-lg" placeholder="e.g. Ananya Sharma" required>
            </div>
            <div class="mb-3">
                <label class="form-label fw-semibold">Mobile Number (10 Digits) *</label>
                <input type="tel" name="phone" value="{patient_phone}" class="form-control form-control-lg" placeholder="e.g. 9810012345" required>
            </div>
            <div class="row">
                <div class="col-6 mb-3">
                    <label class="form-label">Age</label>
                    <input type="number" name="age" class="form-control" placeholder="Years">
                </div>
                <div class="col-6 mb-3">
                    <label class="form-label">Gender</label>
                    <select name="gender" class="form-select">
                        <option value="Male">Male</option>
                        <option value="Female">Female</option>
                        <option value="Other">Other</option>
                    </select>
                </div>
            </div>
            <button type="submit" class="btn btn-primary btn-lg w-100 fw-semibold">🎫 Join Queue & Get Token</button>
        </form>
        """

    return f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Patient Self Check-In | {clinic_name}</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    </head>
    <body class="bg-light">
        <div class="container py-4" style="max-width: 480px;">
            <div class="card shadow-sm border-0 p-4 rounded-4">
                <div class="text-center mb-3">
                    <span class="badge bg-primary-subtle text-primary border border-primary-subtle mb-2">📱 Instant QR Check-In</span>
                    <h4 class="fw-bold text-primary mb-1">{clinic_name}</h4>
                    <div class="small text-muted">Dr. {doctor_name} • Currently Waiting: <strong>{current_waiting_count}</strong></div>
                </div>
                {status_block}
            </div>
        </div>
    </body>
    </html>
    """


@app.route('/api/queue/live')
@login_required
def api_queue_live():
    """Returns live waiting count and queue snapshot for the logged-in clinic."""
    db = get_db()
    uid = session['user_id']
    target_date = request.args.get('date', str(date.today()))
    try:
        rows = (
            db.table('appointments')
            .select('id, status, time_slot, patients(id, name, phone)')
            .eq('user_id', uid)
            .eq('appointment_date', target_date)
            .order('created_at')
            .execute()
        ).data or []
        waiting_count = sum(1 for r in rows if r.get('status') == 'Waiting')
        in_consult_count = sum(1 for r in rows if r.get('status') == 'In Consultation')
        completed_count = sum(1 for r in rows if r.get('status') == 'Completed')
        return jsonify({
            "ok": True,
            "date": target_date,
            "waiting_count": waiting_count,
            "in_consultation_count": in_consult_count,
            "completed_count": completed_count,
            "total_count": len(rows),
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/api/find-salt', methods=['POST'])
@login_required
def api_find_salt():
    data = request.get_json(silent=True) or {}
    med_name = (data.get('med_name') or '').strip()
    if not med_name:
        return jsonify({"ok": False, "salt": ""})
    salt = resolve_medicine_salt(med_name)
    return jsonify({"ok": bool(salt), "salt": salt})


@app.route('/switch-mode', methods=['POST'])
@login_required
def switch_mode():
    db = get_db()
    uid = session['user_id']
    target_mode = request.form.get('target_mode', 'reception')

    if target_mode == 'reception':
        session['role_mode'] = 'reception'
        return redirect(url_for('index'))

    if target_mode == 'doctor':
        entered_pin = (request.form.get('doctor_pin') or '').strip()
        info = get_clinic_info(uid)
        if entered_pin == info['doctor_pin']:
            session['role_mode'] = 'doctor'
            return redirect(url_for('index'))
        return redirect(url_for('index', pin_error='1'))

    if target_mode == 'update_pin':
        if session.get('role_mode', 'doctor') != 'doctor':
            return redirect(url_for('index', pin_error='1'))
        new_pin = (request.form.get('new_pin') or '').strip()
        if len(new_pin) == 4 and new_pin.isdigit():
            try:
                db.table('clinics').update({"doctor_pin": new_pin}).eq('user_id', uid).execute()
                return redirect(url_for('index', pin_saved='1'))
            except Exception:
                pass
        return redirect(url_for('index', pin_error='2'))

    return redirect(url_for('index'))


@app.route('/signup', methods=['GET', 'POST'])
def signup():
    error = None
    if request.method == 'POST':
        clinic_name = request.form.get('clinic_name', '').strip()
        doctor_name = request.form.get('doctor_name', '').strip()
        phone = request.form.get('phone', '').strip()
        doctor_pin = (request.form.get('doctor_pin') or '1234').strip()
        if not (len(doctor_pin) == 4 and doctor_pin.isdigit()):
            doctor_pin = '1234'
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')

        try:
            response = supabase.auth.sign_up({
                "email": email,
                "password": password
            })
            if response.user:
                user_id = str(response.user.id)
                if response.session:
                    session['access_token'] = response.session.access_token
                    session['refresh_token'] = response.session.refresh_token
                db = get_db()
                db.table('clinics').insert({
                    "user_id": user_id,
                    "clinic_name": clinic_name,
                    "doctor_name": doctor_name,
                    "phone": phone,
                    "doctor_pin": doctor_pin
                }).execute()

                if response.session:
                    session['user'] = email
                    session['user_id'] = user_id
                    session['clinic_name'] = clinic_name
                    session['doctor_name'] = doctor_name
                    session['role_mode'] = 'doctor'
                    return redirect(url_for('index'))
                else:
                    return redirect(url_for('login', registered='1'))
            else:
                error = "Unable to create account. Please check your details and try again."
        except Exception as e:
            error = f"Registration failed: {str(e)}"

    body = f"""
    <div class="row justify-content-center mt-4">
        <div class="col-md-6">
            <div class="card shadow-sm p-4">
                <h3 class="mb-2 text-primary text-center">🏥 Register New Clinic Account</h3>
                <p class="text-muted text-center small mb-4">Create an isolated workspace for your clinic's patients, appointments & AI scans.</p>
                {f'<div class="alert alert-danger">{error}</div>' if error else ''}
                <form method="POST">
                    <div class="mb-3">
                        <label class="form-label">Clinic / Hospital Name</label>
                        <input type="text" name="clinic_name" class="form-control" placeholder="e.g. Sharma Polyclinic & Diagnostics" required>
                    </div>
                    <div class="row">
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Doctor Full Name</label>
                            <input type="text" name="doctor_name" class="form-control" placeholder="e.g. Dr. R. K. Sharma" required>
                        </div>
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Clinic Phone Number</label>
                            <input type="text" name="phone" class="form-control" placeholder="e.g. 981020XXXX" required>
                        </div>
                    </div>
                    <div class="mb-3">
                        <label class="form-label">Login Email</label>
                        <input type="email" name="email" class="form-control" required>
                    </div>
                    <div class="row">
                        <div class="col-md-7 mb-3">
                            <label class="form-label">Create Password (Min 6 characters)</label>
                            <input type="password" name="password" class="form-control" minlength="6" required>
                        </div>
                        <div class="col-md-5 mb-3">
                            <label class="form-label">4-Digit Doctor PIN</label>
                            <input type="text" name="doctor_pin" class="form-control" maxlength="4" pattern="[0-9]{{4}}" value="1234" required>
                            <div class="form-text">Used to unlock Revenue from Reception Mode.</div>
                        </div>
                    </div>
                    <button type="submit" class="btn btn-primary w-100">Create Clinic Workspace</button>
                </form>
                <div class="text-center mt-3 small">
                    Already have a clinic account? <a href="/login">Login here</a>
                </div>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    registered = request.args.get('registered')
    reset = request.args.get('reset')
    next_url = request.args.get('next') or request.form.get('next') or ''
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')

        try:
            response = supabase.auth.sign_in_with_password({
                "email": email,
                "password": password
            })
            if response.user:
                user_id = str(response.user.id)
                if response.session:
                    session['access_token'] = response.session.access_token
                    session['refresh_token'] = response.session.refresh_token
                info = get_clinic_info(user_id)
                session['user'] = email
                session['user_id'] = user_id
                session['clinic_name'] = info['clinic_name']
                session['doctor_name'] = info['doctor_name']
                session['role_mode'] = 'doctor'
                if next_url and next_url.startswith('/'):
                    return redirect(next_url)
                return redirect(url_for('index'))
        except Exception:
            error = "Invalid email or password. Please verify your credentials."

    body = f"""
    <div class="row justify-content-center mt-5">
        <div class="col-md-5">
            <div class="card shadow-sm p-4">
                <h3 class="mb-3 text-primary text-center">🏥 ClinicDesk Login</h3>
                {'<div class="alert alert-success">Clinic account created! Please log in below.</div>' if registered else ''}
                {'<div class="alert alert-success">Password updated! Please log in with your new password.</div>' if reset else ''}
                {f'<div class="alert alert-danger">{error}</div>' if error else ''}
                <form method="POST">
                    <input type="hidden" name="next" value="{next_url}">
                    <div class="mb-3">
                        <label class="form-label">Doctor / Staff Email</label>
                        <input type="email" name="email" class="form-control" required>
                    </div>
                    <div class="mb-2">
                        <label class="form-label">Password</label>
                        <input type="password" name="password" class="form-control" required>
                    </div>
                    <div class="d-flex justify-content-end mb-3">
                        <a href="/forgot-password" class="small text-decoration-none">Forgot Password?</a>
                    </div>
                    <button type="submit" class="btn btn-primary w-100">Login to ClinicDesk</button>
                </form>
                <div class="text-center mt-3 small">
                    New clinic or doctor? <a href="/signup">Register a new clinic account</a>
                </div>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/logout')
def logout():
    session.clear()
    try:
        supabase.auth.sign_out()
    except Exception:
        pass
    return redirect(url_for('login'))


@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    error = None
    success = None
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip()
        try:
            reset_redirect = url_for('reset_password', _external=True)
            supabase.auth.reset_password_for_email(
                email,
                {"redirect_to": reset_redirect}
            )
            success = f"If an account exists for {email}, a password reset link has been sent. Please check your inbox and spam folder."
        except Exception as e:
            error = f"Unable to send reset link: {str(e)}"

    body = f"""
    <div class="row justify-content-center mt-5">
        <div class="col-md-5">
            <div class="card shadow-sm p-4">
                <h3 class="mb-2 text-primary text-center">🔑 Reset Doctor Password</h3>
                <p class="text-muted small text-center mb-3">Enter your registered clinic email to receive a password reset link.</p>
                {f'<div class="alert alert-success">{success}</div>' if success else ''}
                {f'<div class="alert alert-danger">{error}</div>' if error else ''}
                <form method="POST">
                    <div class="mb-3">
                        <label class="form-label">Registered Login Email</label>
                        <input type="email" name="email" class="form-control" required>
                    </div>
                    <button type="submit" class="btn btn-primary w-100">Send Password Reset Link</button>
                </form>
                <div class="text-center mt-3 small">
                    <a href="/login">← Back to Login</a>
                </div>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    error = None
    if request.method == 'POST':
        access_token = (request.form.get('access_token') or '').strip()
        refresh_token = (request.form.get('refresh_token') or '').strip()
        new_password = request.form.get('new_password') or ''

        if not access_token:
            error = "Invalid or expired recovery link. Please request a new password reset."
        elif len(new_password) < 6:
            error = "Password must be at least 6 characters long."
        else:
            try:
                supabase.auth.set_session(access_token, refresh_token)
                supabase.auth.update_user({"password": new_password})
                supabase.auth.sign_out()
                return redirect(url_for('login', reset='1'))
            except Exception as e:
                error = f"Could not update password: {str(e)}"

    body = f"""
    <div class="row justify-content-center mt-5">
        <div class="col-md-5">
            <div class="card shadow-sm p-4">
                <h3 class="mb-3 text-primary text-center">🔒 Set New Password</h3>
                {f'<div class="alert alert-danger">{error}</div>' if error else ''}
                <form method="POST">
                    <input type="hidden" name="access_token" id="access_token">
                    <input type="hidden" name="refresh_token" id="refresh_token">
                    <div class="mb-3">
                        <label class="form-label">New Password (Min 6 characters)</label>
                        <input type="password" name="new_password" class="form-control" minlength="6" required>
                    </div>
                    <button type="submit" class="btn btn-success w-100">Save New Password</button>
                </form>
            </div>
        </div>
    </div>
    <script>
        const hashParams = new URLSearchParams(window.location.hash.substring(1));
        if (hashParams.get('access_token')) {{
            document.getElementById('access_token').value = hashParams.get('access_token');
            document.getElementById('refresh_token').value = hashParams.get('refresh_token') || '';
        }}
    </script>
    """
    return render_page(body)


@app.route('/account', methods=['GET', 'POST'])
@login_required
def account_settings():
    if session.get('role_mode', 'doctor') != 'doctor':
        return redirect(url_for('index', pin_error='1'))

    db = get_db()
    uid = session['user_id']
    current_email = session.get('user', '')
    error = None
    success = None

    if request.method == 'POST':
        action = request.form.get('action')
        access_token = session.get('access_token', '')
        refresh_token = session.get('refresh_token', '')

        if action == 'update_email':
            new_email = (request.form.get('new_email') or '').strip()
            if not new_email or new_email == current_email:
                error = "Please enter a different valid email address."
            else:
                try:
                    supabase.auth.set_session(access_token, refresh_token)
                    supabase.auth.update_user({"email": new_email})
                    session['user'] = new_email
                    success = f"Confirmation sent to {new_email}. Please click the verification link in both your old and new inboxes to complete the email change."
                except Exception as e:
                    error = f"Email update failed: {str(e)}"

        elif action == 'update_password':
            new_password = request.form.get('new_password') or ''
            confirm_password = request.form.get('confirm_password') or ''
            if len(new_password) < 6:
                error = "New password must be at least 6 characters."
            elif new_password != confirm_password:
                error = "Passwords do not match."
            else:
                try:
                    supabase.auth.set_session(access_token, refresh_token)
                    supabase.auth.update_user({"password": new_password})
                    success = "Password updated successfully!"
                except Exception as e:
                    error = f"Password update failed: {str(e)}"

        elif action == 'update_profile':
            clinic_name = (request.form.get('clinic_name') or '').strip()
            doctor_name = (request.form.get('doctor_name') or '').strip()
            if clinic_name and doctor_name:
                try:
                    db.table('clinics').update({
                        "clinic_name": clinic_name,
                        "doctor_name": doctor_name
                    }).eq('user_id', uid).execute()
                    session['clinic_name'] = clinic_name
                    session['doctor_name'] = doctor_name
                    success = "Clinic and doctor details updated!"
                except Exception as e:
                    error = f"Profile update failed: {str(e)}"

    body = f"""
    <div class="row justify-content-center">
        <div class="col-md-7">
            <h3 class="mb-3 text-primary">⚙️ Clinic & Account Settings</h3>
            {f'<div class="alert alert-success">{success}</div>' if success else ''}
            {f'<div class="alert alert-danger">{error}</div>' if error else ''}

            <div class="card shadow-sm p-4 mb-4">
                <h5 class="text-primary mb-3">🏥 Clinic & Doctor Display Details</h5>
                <form method="POST">
                    <input type="hidden" name="action" value="update_profile">
                    <div class="row">
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Clinic Name</label>
                            <input type="text" name="clinic_name" value="{session.get('clinic_name', '')}" class="form-control" required>
                        </div>
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Doctor Name</label>
                            <input type="text" name="doctor_name" value="{session.get('doctor_name', '')}" class="form-control" required>
                        </div>
                    </div>
                    <button type="submit" class="btn btn-primary btn-sm">Save Clinic Details</button>
                </form>
            </div>

            <div class="card shadow-sm p-4 mb-4">
                <h5 class="text-primary mb-3">📧 Change Login Email</h5>
                <p class="small text-muted">Current Login Email: <strong>{session.get('user', '')}</strong></p>
                <form method="POST">
                    <input type="hidden" name="action" value="update_email">
                    <div class="mb-3">
                        <label class="form-label">New Email Address</label>
                        <input type="email" name="new_email" class="form-control" placeholder="doctor@newemail.com" required>
                    </div>
                    <button type="submit" class="btn btn-outline-primary btn-sm">Update Login Email</button>
                </form>
            </div>

            <div class="card shadow-sm p-4">
                <h5 class="text-primary mb-3">🔒 Change Password</h5>
                <form method="POST">
                    <input type="hidden" name="action" value="update_password">
                    <div class="row">
                        <div class="col-md-6 mb-3">
                            <label class="form-label">New Password (Min 6 chars)</label>
                            <input type="password" name="new_password" class="form-control" minlength="6" required>
                        </div>
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Confirm New Password</label>
                            <input type="password" name="confirm_password" class="form-control" minlength="6" required>
                        </div>
                    </div>
                    <button type="submit" class="btn btn-outline-primary btn-sm">Change Password</button>
                </form>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/queue/quick-add/<int:patient_id>', methods=['POST'])
@login_required
def quick_add_to_queue(patient_id):
    """Adds an existing patient to today's walk-in queue in 1 click without duplicate entries."""
    db = get_db()
    uid = session['user_id']
    today_str = str(date.today())
    try:
        existing = (
            db.table('appointments')
            .select('id')
            .eq('user_id', uid)
            .eq('patient_id', patient_id)
            .eq('appointment_date', today_str)
            .in_('status', ['Waiting', 'In Consultation'])
            .execute()
        )
        if not existing.data:
            db.table('appointments').insert({
                "user_id": uid,
                "patient_id": patient_id,
                "appointment_date": today_str,
                "time_slot": "Walk-In",
                "status": "Waiting"
            }).execute()
        return redirect(url_for('index', queued='1'))
    except Exception:
        return redirect(url_for('index'))


def render_landing_page():
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ClinicDesk | Modern Clinic &amp; Patient Operations</title>
  <style>
    :root {
      --bg: #f6f9fc;
      --surface: #ffffff;
      --ink: #0f172a;
      --muted: #475569;
      --primary: #0d6efd;
      --primary-dark: #0b5ed7;
      --border: #e2e8f0;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: "Segoe UI", Arial, sans-serif;
      background: var(--bg);
      color: var(--ink);
      line-height: 1.5;
    }
    .container { max-width: 1080px; margin: 0 auto; padding: 0 24px; }
    header {
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      position: sticky;
      top: 0;
    }
    .nav {
      display: flex;
      justify-content: space-between;
      align-items: center;
      height: 68px;
      gap: 16px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 700;
      font-size: 20px;
      color: var(--ink);
      text-decoration: none;
    }
    .brand-badge {
      width: 34px;
      height: 34px;
      border-radius: 9px;
      background: var(--primary);
      color: #fff;
      display: grid;
      place-items: center;
      font-size: 18px;
    }
    .nav-actions { display: flex; gap: 10px; align-items: center; }
    .btn {
      display: inline-block;
      padding: 10px 18px;
      border-radius: 8px;
      text-decoration: none;
      font-weight: 600;
      font-size: 14px;
    }
    .btn-ghost { color: var(--ink); border: 1px solid var(--border); background: #fff; }
    .btn-primary { background: var(--primary); color: #fff; }
    .btn-primary:hover { background: var(--primary-dark); }
    .hero {
      padding: 64px 0 48px;
      display: grid;
      grid-template-columns: 1.25fr 0.9fr;
      gap: 36px;
      align-items: center;
    }
    .pill {
      display: inline-block;
      background: #e7f1ff;
      color: var(--primary-dark);
      font-weight: 600;
      font-size: 12px;
      padding: 6px 12px;
      border-radius: 999px;
      margin-bottom: 14px;
    }
    h1 { font-size: 42px; line-height: 1.15; margin: 0 0 14px; letter-spacing: -0.02em; }
    .lead { font-size: 18px; color: var(--muted); margin: 0 0 24px; }
    .hero-actions { display: flex; gap: 12px; flex-wrap: wrap; }
    .preview-card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px;
      box-shadow: 0 14px 34px rgba(15, 23, 42, 0.06);
    }
    .preview-row {
      display: flex;
      justify-content: space-between;
      padding: 12px 0;
      border-bottom: 1px solid #f1f5f9;
      font-size: 14px;
    }
    .preview-row:last-child { border-bottom: none; }
    .tag {
      background: #dcfce7;
      color: #166534;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
    }
    .features {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 18px;
      padding: 16px 0 64px;
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 22px;
    }
    .card h3 { margin: 0 0 8px; font-size: 17px; }
    .card p { margin: 0; color: var(--muted); font-size: 14px; }
    footer {
      border-top: 1px solid var(--border);
      background: var(--surface);
      padding: 22px 0;
      color: var(--muted);
      font-size: 13px;
    }
    .footer-inner { display: flex; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
    @media (max-width: 820px) {
      .hero { grid-template-columns: 1fr; padding-top: 40px; }
      .features { grid-template-columns: 1fr; }
      h1 { font-size: 32px; }
    }
  </style>
</head>
<body>
  <header>
    <div class="container nav">
      <a class="brand" href="/">
        <span class="brand-badge">+</span>
        <span>ClinicDesk</span>
      </a>
      <div class="nav-actions">
        <a class="btn btn-ghost" href="/login">Doctor Login</a>
        <a class="btn btn-primary" href="/register">Register New Clinic</a>
      </div>
    </div>
  </header>

  <main class="container">
    <section class="hero">
      <div>
        <span class="pill">Clinic Front-Office &amp; EMR Platform</span>
        <h1>Run appointments, visits, and records without desk chaos.</h1>
        <p class="lead">
          ClinicDesk keeps walk-in queues, doctor consultations, prescriptions, and report reviews
          organized in one fast workspace.
        </p>
        <div class="hero-actions">
          <a class="btn btn-primary" href="/login">Login to ClinicDesk</a>
          <a class="btn btn-ghost" href="#features">Explore Features</a>
        </div>
      </div>

      <div class="preview-card" aria-label="Sample clinic queue">
        <div style="font-weight:700;margin-bottom:8px;">Today's Front Desk</div>
        <div class="preview-row"><span>09:30 &middot; Aarav Mehta</span><span class="tag">In Consult</span></div>
        <div class="preview-row"><span>09:45 &middot; Sunita Verma</span><span class="tag">Waiting</span></div>
        <div class="preview-row"><span>10:00 &middot; Lab Report Review</span><span class="tag">Ready</span></div>
      </div>
    </section>

    <section id="features" class="features">
      <div class="card">
        <h3>Queue &amp; Scheduling</h3>
        <p>Track walk-ins, scheduled slots, and doctor handoffs without paper registers.</p>
      </div>
      <div class="card">
        <h3>Visits &amp; Diagnostics</h3>
        <p>Keep consultation notes, prescriptions, and X-ray or lab comparisons together.</p>
      </div>
      <div class="card">
        <h3>Role-Based Access</h3>
        <p>Separate doctor, front-desk, and clinic registration flows behind session auth.</p>
      </div>
    </section>
  </main>

  <footer>
    <div class="container footer-inner">
      <span>&copy; ClinicDesk &middot; support@hostlydesk.com &middot; +91 9810202447</span>
      <span>
        <a href="/login" style="color:inherit;text-decoration:none;margin-right:14px;">Login</a>
        <a href="/register" style="color:inherit;text-decoration:none;">Register</a>
      </span>
    </div>
  </footer>
</body>
</html>"""


@app.route('/')
def index():
    if 'user' not in session or 'user_id' not in session:
        return render_landing_page()
    
    db = get_db()
    uid = session['user_id']
    clinic_info = get_clinic_info(uid)
    clinic_name = clinic_info['clinic_name']
    doctor_name = clinic_info['doctor_name']
    clinic_slug = clinic_info['clinic_slug']
    session['clinic_name'] = clinic_name
    session['doctor_name'] = doctor_name

    role_mode = session.get('role_mode', 'doctor')
    pin_error = request.args.get('pin_error')
    pin_saved = request.args.get('pin_saved')
    queued_ok = request.args.get('queued')

    qr_checkin_url = url_for('public_qr_checkin', clinic_slug=clinic_slug, _external=True)

    try:
        p_res = db.table('patients').select('id', count='exact').eq('user_id', uid).execute()
        total_patients = p_res.count if p_res.count is not None else len(p_res.data)
    except Exception:
        total_patients = 0

    try:
        v_res = db.table('visits').select('id, consultation_fee, payment_status').eq('user_id', uid).execute()
        visits_data = v_res.data if v_res.data else []
        total_visits = len(visits_data)
        total_revenue = sum([float(v.get('consultation_fee') or 0) for v in visits_data if v.get('payment_status') == 'Paid'])
    except Exception:
        total_visits = 0
        total_revenue = 0

    today_str = str(date.today())
    try:
        a_res = (
            db.table('appointments')
            .select('id, status, patient_id, created_at, patients(id, name, phone)')
            .eq('user_id', uid)
            .eq('appointment_date', today_str)
            .order('created_at')
            .order('id')
            .execute()
        )
        today_rows = a_res.data if a_res.data else []
        today_appts = len(today_rows)
        waiting_now = sum(1 for r in today_rows if r.get('status') == 'Waiting')
    except Exception:
        today_rows = []
        today_appts = 0
        waiting_now = 0

    recent_patients = []
    seen_pids = set()
    for row in today_rows:
        if row.get('status') in ('Waiting', 'In Consultation'):
            p_info = row.get('patients') or {}
            pid = p_info.get('id') or row.get('patient_id')
            if pid and pid not in seen_pids and p_info.get('name'):
                seen_pids.add(pid)
                recent_patients.append({
                    'id': pid,
                    'name': p_info.get('name'),
                    'phone': p_info.get('phone') or ''
                })
        if len(recent_patients) >= 5:
            break

    incoming_handoffs = []
    try:
        h_res = (
            db.table('ayupulse_handoffs')
            .select('id, payload, created_at')
            .eq('clinic_uid', uid)
            .order('created_at', desc=True)
            .limit(50)
            .execute()
        )
        incoming_handoffs = h_res.data if h_res.data else []
    except Exception:
        incoming_handoffs = []

    incoming_inbox_card = ""
    if incoming_handoffs:
        inbox_rows = ""
        for item in incoming_handoffs:
            p_data = item.get('payload') or {}
            pt_name = p_data.get('name', 'Patient')
            pt_phone = p_data.get('phone', 'N/A')
            pt_age = p_data.get('age', '')
            pt_gender = p_data.get('gender', '')
            submitted_time = str(item.get('created_at', ''))[:16].replace('T', ' ')
            inbox_rows += f"""
            <tr>
                <td class="fw-bold">{pt_name}</td>
                <td>{pt_phone}</td>
                <td>{pt_age} / {pt_gender}</td>
                <td class="small text-muted">{submitted_time}</td>
                <td class="text-end">
                    <a href="/ayupulse-import?handoff_id={item['id']}" class="btn btn-sm btn-success fw-semibold">✅ Review & Add to Chart</a>
                    <form method="POST" action="/ayupulse-dismiss" class="d-inline ms-1">
                        <input type="hidden" name="handoff_id" value="{item['id']}">
                        <button type="submit" class="btn btn-sm btn-outline-secondary" title="Dismiss">✕</button>
                    </form>
                </td>
            </tr>
            """
        incoming_inbox_card = f"""
        <div class="card shadow-sm border-success mb-4 no-print">
            <div class="card-header bg-success text-white py-2 d-flex justify-content-between align-items-center">
                <h6 class="mb-0 fw-bold">📥 Incoming AyuPulse Pre-Visit Reports ({len(incoming_handoffs)} Ready)</h6>
                <span class="badge bg-light text-success">Submitted by Patients (No Login Needed)</span>
            </div>
            <div class="card-body p-0">
                <div class="table-responsive">
                    <table class="table table-hover mb-0 align-middle">
                        <thead class="table-light">
                            <tr>
                                <th>Patient Name</th>
                                <th>Phone</th>
                                <th>Age / Gender</th>
                                <th>Received</th>
                                <th class="text-end">Action</th>
                            </tr>
                        </thead>
                        <tbody>
                            {inbox_rows}
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
        """

    ayupulse_triage_link = (
        f"{AYUPULSE_BASE_URL}/?clinic={urllib.parse.quote(clinic_name)}"
        f"&clinic_uid={urllib.parse.quote(uid)}"
    )
    wa_triage_msg = (
        f"Hello! Before your upcoming visit to *{clinic_name}*, please complete your 1-minute "
        f"AyuPulse Pre-Visit Health & Lab Check here so Dr. {doctor_name} has your summary ready:\n"
        f"{ayupulse_triage_link}"
    )
    wa_triage_share = f"https://wa.me/?text={urllib.parse.quote(wa_triage_msg)}"

    recent_rows = ""
    if recent_patients:
        for p in recent_patients:
            recent_rows += f"""
            <tr>
                <td>{p['name']}</td>
                <td>{p['phone']}</td>
                <td class="text-end">
                    <a href="/visit/new/{p['id']}" class="btn btn-sm btn-success me-1">🩺 Consult</a>
                    <a href="/patient/{p['id']}" class="btn btn-sm btn-outline-primary">Profile</a>
                </td>
            </tr>
            """
    else:
        recent_rows = '<tr><td colspan="3" class="text-center text-muted py-3">All patients seen! No pending patients in today\'s list.</td></tr>'

    if role_mode == 'doctor':
        mode_switcher_card = """
        <div class="card shadow-sm border-primary mb-4 no-print">
            <div class="card-body py-3 d-flex justify-content-between align-items-center flex-wrap gap-3">
                <div>
                    <span class="badge bg-primary me-2">🩺 Solo Clinic / Doctor Mode Active</span>
                    <span class="text-muted small">Full access enabled (including Revenue Reports & PIN settings). Handing the screen to front-desk staff?</span>
                </div>
                <div class="d-flex align-items-center gap-2 flex-wrap">
                    <form method="POST" action="/switch-mode" class="d-flex align-items-center gap-1">
                        <input type="hidden" name="target_mode" value="update_pin">
                        <input type="text" name="new_pin" maxlength="4" pattern="[0-9]{4}" class="form-control form-control-sm" style="width: 95px;" placeholder="New PIN">
                        <button type="submit" class="btn btn-sm btn-outline-secondary">Set PIN</button>
                    </form>
                    <form method="POST" action="/switch-mode" class="m-0">
                        <input type="hidden" name="target_mode" value="reception">
                        <button type="submit" class="btn btn-sm btn-warning fw-semibold">🖥️ Switch to Reception Mode</button>
                    </form>
                </div>
            </div>
        </div>
        """
        revenue_stat_card = f"""
        <div class="col-md-3">
            <div class="card shadow-sm border-0 bg-dark text-white p-3">
                <div class="card-body">
                    <h6 class="text-uppercase fw-semibold mb-2">Collected Revenue</h6>
                    <h2 class="display-5 fw-bold mb-0">₹{total_revenue:,.0f}</h2>
                </div>
            </div>
        </div>
        """
        revenue_quick_btn = '<a href="/revenue" class="btn btn-outline-dark">💰 View Financial Reports</a>'
        qr_standee_section = ""
        qr_script = ""
    else:
        mode_switcher_card = """
        <div class="card shadow-sm border-warning bg-warning-subtle mb-4 no-print">
            <div class="card-body py-3 d-flex justify-content-between align-items-center flex-wrap gap-3">
                <div>
                    <span class="badge bg-warning text-dark me-2">🖥️ Reception / Front-Desk Mode Active</span>
                    <span class="text-dark small">Queue, Patient Registration & AI Scan Uploads are active. Financial totals are hidden.</span>
                </div>
                <form method="POST" action="/switch-mode" class="d-flex align-items-center gap-2 m-0">
                    <input type="hidden" name="target_mode" value="doctor">
                    <input type="password" name="doctor_pin" maxlength="4" class="form-control form-control-sm" style="width: 120px;" placeholder="Doctor PIN" required>
                    <button type="submit" class="btn btn-sm btn-primary fw-semibold">🔓 Unlock Doctor Mode</button>
                </form>
            </div>
        </div>
        """
        revenue_stat_card = """
        <div class="col-md-3">
            <div class="card shadow-sm border-0 bg-secondary text-white p-3">
                <div class="card-body">
                    <h6 class="text-uppercase fw-semibold mb-2">Revenue Ledger</h6>
                    <h2 class="display-5 fw-bold mb-0">🔒 Hidden</h2>
                </div>
            </div>
        </div>
        """
        revenue_quick_btn = ""
        qr_standee_section = f"""
        <div class="col-md-4">
            <div class="card shadow-sm border-primary-subtle p-4 h-100 text-center no-print">
                <h5 class="text-primary mb-1">📱 Clinic Self Check-In QR</h5>
                <p class="small text-muted mb-2">Standee Size: <strong>6" × 4" Inches</strong>. Patients scan to join queue.</p>
                <div id="clinicQrBox" class="d-flex justify-content-center my-2"></div>
                <div class="small text-muted text-break mb-3">{qr_checkin_url}</div>
                <div class="d-grid gap-2">
                    <a href="/checkin/{clinic_slug}" target="_blank" class="btn btn-sm btn-primary">🔗 Open Patient Check-In Page</a>
                    <button type="button" onclick="window.print()" class="btn btn-sm btn-outline-secondary">🖨️ Print 6"×4" Standee</button>
                </div>
            </div>
        </div>
        <div id="standeePrintArea" class="col-12 mt-4">
            <div class="standee-6x4 shadow-sm">
                <div>
                    <div class="fw-bold text-primary" style="font-size: 1.05rem;">🏥 {clinic_name}</div>
                    <div class="small text-muted">Dr. {doctor_name} • Scan for Instant Token</div>
                </div>
                <div id="standeeQrBox" class="d-flex justify-content-center my-1"></div>
                <div>
                    <div class="small fw-semibold text-dark">Scan QR to Enter Name & Mobile</div>
                    <div class="text-muted" style="font-size: 0.72rem;">6" × 4" Inches Standee • {qr_checkin_url}</div>
                </div>
            </div>
        </div>
        """
        qr_script = f"""
        new QRCode(document.getElementById("clinicQrBox"), {{
            text: "{qr_checkin_url}",
            width: 130,
            height: 130
        }});
        new QRCode(document.getElementById("standeeQrBox"), {{
            text: "{qr_checkin_url}",
            width: 115,
            height: 115
        }});
        """

    alert_banner = ""
    if pin_error == '1':
        alert_banner = '<div class="alert alert-danger py-2 no-print">❌ Incorrect Doctor PIN. Default PIN is <strong>1234</strong> unless changed by the doctor.</div>'
    elif pin_error == '2':
        alert_banner = '<div class="alert alert-danger py-2 no-print">❌ Please enter a valid 4-digit numeric PIN.</div>'
    elif pin_saved == '1':
        alert_banner = '<div class="alert alert-success py-2 no-print">✅ Doctor PIN updated successfully!</div>'
    elif queued_ok == '1':
        alert_banner = '<div class="alert alert-success py-2 no-print">✅ Patient added to Today\'s Waiting Queue!</div>'

    body = f"""
    <div class="row mb-3 no-print">
        <div class="col-md-12">
            <h2 class="fw-bold text-primary">🏥 {clinic_name} — Workspace Dashboard</h2>
            <p class="text-muted mb-2">Welcome back, <strong>{doctor_name}</strong>! Live operational overview for today ({today_str}) • Currently Waiting: <strong>{waiting_now}</strong>.</p>
            {alert_banner}
        </div>
    </div>

    {incoming_inbox_card}
    {mode_switcher_card}

    <div class="row g-4 mb-4 no-print">
        <div class="col-md-3">
            <div class="card shadow-sm border-0 bg-primary text-white p-3">
                <div class="card-body">
                    <h6 class="text-uppercase fw-semibold mb-2">Total Patients</h6>
                    <h2 class="display-5 fw-bold mb-0">{total_patients}</h2>
                </div>
            </div>
        </div>
        <div class="col-md-3">
            <div class="card shadow-sm border-0 bg-success text-white p-3">
                <div class="card-body">
                    <h6 class="text-uppercase fw-semibold mb-2">Waiting Now</h6>
                    <h2 class="display-5 fw-bold mb-0">{waiting_now}</h2>
                    <small class="opacity-75">Total today: {today_appts}</small>
                </div>
            </div>
        </div>
        <div class="col-md-3">
            <div class="card shadow-sm border-0 bg-info text-white p-3">
                <div class="card-body">
                    <h6 class="text-uppercase fw-semibold mb-2">Consultations</h6>
                    <h2 class="display-5 fw-bold mb-0">{total_visits}</h2>
                </div>
            </div>
        </div>
        {revenue_stat_card}
    </div>

    <div class="row g-4 mb-4">
        <div class="col-md-4 no-print">
            <div class="card shadow-sm p-4 h-100">
                <h5 class="text-primary mb-3">⚡ Quick Actions</h5>
                <div class="d-grid gap-2">
                    <a href="/appointments" class="btn btn-outline-primary">📅 View Today's Queue ({waiting_now} Waiting)</a>
                    {revenue_quick_btn}
                    <a href="/register" class="btn btn-primary">➕ Register New Patient</a>
                </div>
                <hr class="my-3">
                <h6 class="text-success fw-bold mb-1">❤️ AyuPulse Pre-Visit Triage</h6>
                <p class="small text-muted mb-2">Send this link to incoming patients—their report arrives in your Inbox above without needing any login.</p>
                <div class="d-grid gap-2">
                    <a href="{wa_triage_share}" target="_blank" class="btn btn-sm btn-success">📲 Send Pre-Visit Link on WhatsApp</a>
                    <button type="button" onclick="copyTriageLink()" class="btn btn-sm btn-outline-success">🔗 Copy AyuPulse Intake Link</button>
                </div>
                <div id="triageCopyMsg" class="text-success small mt-2 fw-semibold text-center" style="display:none;">✅ Pre-visit triage link copied!</div>
            </div>
        </div>

        {qr_standee_section}

        <div class="col-md-4 no-print">
            <div class="card shadow-sm h-100">
                <div class="card-header bg-white py-3 d-flex justify-content-between align-items-center">
                    <h5 class="mb-0 text-primary">Today's Pending Patients</h5>
                    <span class="badge bg-primary-subtle text-primary">{len(recent_patients)}</span>
                </div>
                <div class="card-body p-0">
                    <table class="table table-hover mb-0 align-middle">
                        <thead class="table-light">
                            <tr>
                                <th>Name</th>
                                <th>Phone</th>
                                <th class="text-end">Action</th>
                            </tr>
                        </thead>
                        <tbody>
                            {recent_rows}
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
    </div>
    <script>
        {qr_script}
        function copyTriageLink() {{
            navigator.clipboard.writeText("{ayupulse_triage_link}");
            document.getElementById("triageCopyMsg").style.display = "block";
            setTimeout(() => {{ document.getElementById("triageCopyMsg").style.display = "none"; }}, 3000);
        }}
    </script>
    """
    return render_page(body)


@app.route('/ayupulse-dismiss', methods=['POST'])
@login_required
def ayupulse_dismiss():
    """Dismisses an incoming AyuPulse handoff from the clinic inbox."""
    db = get_db()
    uid = session['user_id']
    handoff_id = (request.form.get('handoff_id') or '').strip()
    if handoff_id:
        try:
            db.table('ayupulse_handoffs').delete().eq('id', handoff_id).eq('clinic_uid', uid).execute()
        except Exception:
            pass
    return redirect(url_for('index'))


@app.route('/ayupulse-import', methods=['GET', 'POST'])
@login_required
def ayupulse_import():
    """Receives full pre-visit triage payload from AyuPulse via handoff_id (or POST/GET) and imports into ClinicDesk."""
    db = get_db()
    uid = session['user_id']

    def decode_field(val, is_b64):
        if not val:
            return ""
        if is_b64:
            try:
                return base64.b64decode(val.encode("utf-8")).decode("utf-8").strip()
            except Exception:
                return val.strip()
        return val.strip()

    if request.method == 'POST' and request.form.get('handoff_stage') != 'preview':
        name = (request.form.get('name') or 'AyuPulse Visitor').strip()
        raw_phone = (request.form.get('phone') or '').strip()
        digits_phone = "".join(filter(str.isdigit, raw_phone))
        phone = digits_phone[-10:] if len(digits_phone) >= 10 else raw_phone
        age = request.form.get('age', '').strip()
        gender = request.form.get('gender', 'Other').strip()
        diagnosis = (request.form.get('diagnosis') or 'AyuPulse Pre-Visit Triage').strip()
        triage_notes = clean_markdown_for_chart((request.form.get('triage_notes') or '').strip())
        add_to_queue = request.form.get('add_to_queue') == '1'
        handoff_id = (request.form.get('handoff_id') or '').strip()

        try:
            patient_id = None
            if phone:
                existing = (
                    db.table('patients')
                    .select('id, phone')
                    .eq('user_id', uid)
                    .ilike('phone', f'%{phone}')
                    .limit(1)
                    .execute()
                )
                if existing.data:
                    patient_id = existing.data[0]['id']

            if not patient_id:
                p_ins = db.table('patients').insert({
                    "user_id": uid,
                    "name": name,
                    "phone": phone or f"AP-{int(time.time())}",
                    "age": int(age) if age.isdigit() else None,
                    "gender": gender if gender in ("Male", "Female", "Other") else "Other"
                }).execute()
                patient_id = p_ins.data[0]['id']

            db.table('visits').insert({
                "user_id": uid,
                "patient_id": patient_id,
                "diagnosis_tags": diagnosis[:100],
                "notes": f"--- Imported from AyuPulse Pre-Visit Triage ---\n{triage_notes}",
                "consultation_fee": 0,
                "payment_status": "Pending"
            }).execute()

            if add_to_queue:
                existing_q = (
                    db.table('appointments')
                    .select('id')
                    .eq('user_id', uid)
                    .eq('patient_id', patient_id)
                    .eq('appointment_date', str(date.today()))
                    .in_('status', ['Waiting', 'In Consultation'])
                    .execute()
                )
                if not existing_q.data:
                    db.table('appointments').insert({
                        "user_id": uid,
                        "patient_id": patient_id,
                        "appointment_date": str(date.today()),
                        "time_slot": "AyuPulse Triage",
                        "status": "Waiting"
                    }).execute()

            if handoff_id:
                try:
                    db.table('ayupulse_handoffs').delete().eq('id', handoff_id).eq('clinic_uid', uid).execute()
                except Exception:
                    pass

            return redirect(url_for('patient_profile', patient_id=patient_id))
        except Exception as e:
            err_text = str(e)
            if "42501" in err_text or "row-level security" in err_text.lower():
                err_text += " — Please log out of ClinicDesk and log back in once to refresh your session token."
            return f"<div class='container mt-4'><div class='alert alert-danger'>Import error: {err_text}</div><a href='/'>Back to Dashboard</a></div>", 500

    handoff_id = (request.args.get('handoff_id') or request.form.get('handoff_id') or '').strip()
    data_src = {}
    if handoff_id:
        try:
            h_res = db.table('ayupulse_handoffs').select('payload').eq('id', handoff_id).limit(1).execute()
            if h_res.data and isinstance(h_res.data[0].get('payload'), dict):
                data_src = h_res.data[0]['payload']
        except Exception:
            pass

    src = request.form if request.method == 'POST' else request.args
    is_b64 = src.get('b64_payload') == '1'

    p_name = (data_src.get('name') or decode_field(src.get('name', ''), is_b64)).strip()
    p_phone = (data_src.get('phone') or decode_field(src.get('phone', ''), is_b64)).strip()
    p_age = str(data_src.get('age') or decode_field(src.get('age', ''), is_b64)).strip()
    p_gender = (data_src.get('gender') or decode_field(src.get('gender', 'Male'), is_b64)).strip() or 'Male'
    p_metrics = (data_src.get('metrics') or decode_field(src.get('metrics', ''), is_b64)).strip()
    p_summary = (data_src.get('summary') or decode_field(src.get('summary', ''), is_b64)).strip()

    combined_notes = ""
    if p_metrics and p_metrics not in p_summary:
        combined_notes += f"Body Metrics: {p_metrics}\n\n"
    if p_summary:
        combined_notes += p_summary

    cleaned_preview_notes = clean_markdown_for_chart(combined_notes)

    body = f"""
    <div class="row justify-content-center">
        <div class="col-md-8">
            <div class="card shadow-sm border-success p-4">
                <div class="d-flex align-items-center justify-content-between mb-3">
                    <h3 class="text-success mb-0">❤️ Import Complete AyuPulse Report</h3>
                    <span class="badge bg-success-subtle text-success border border-success">Full 6-Section Sync</span>
                </div>
                <p class="text-muted small">Review the patient's complete pre-visit wellness & lab summary below, confirm their mobile number, and save directly into their chart.</p>
                <form method="POST" action="/ayupulse-import">
                    <input type="hidden" name="handoff_stage" value="save">
                    <input type="hidden" name="handoff_id" value="{handoff_id}">
                    <div class="row">
                        <div class="col-md-6 mb-3">
                            <label class="form-label fw-semibold">Patient Full Name</label>
                            <input type="text" name="name" value="{p_name}" class="form-control" required>
                        </div>
                        <div class="col-md-6 mb-3">
                            <label class="form-label fw-semibold">Mobile Number (Matches Existing Patient)</label>
                            <input type="text" name="phone" value="{p_phone}" class="form-control" placeholder="e.g. 981020XXXX" required>
                        </div>
                    </div>
                    <div class="row">
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Age</label>
                            <input type="number" name="age" value="{p_age}" class="form-control">
                        </div>
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Gender</label>
                            <select name="gender" class="form-select">
                                <option value="Male" {'selected' if p_gender == 'Male' else ''}>Male</option>
                                <option value="Female" {'selected' if p_gender == 'Female' else ''}>Female</option>
                                <option value="Other" {'selected' if p_gender not in ('Male', 'Female') else ''}>Other</option>
                            </select>
                        </div>
                    </div>
                    <div class="mb-3">
                        <label class="form-label">Triage Tag / Chief Concern</label>
                        <input type="text" name="diagnosis" value="AyuPulse Pre-Visit Triage" class="form-control">
                    </div>
                    <div class="mb-3">
                        <label class="form-label fw-semibold">Complete AyuPulse Metrics & AI Summary (All 6 Sections)</label>
                        <textarea name="triage_notes" class="form-control" rows="14">{cleaned_preview_notes}</textarea>
                    </div>
                    <div class="form-check mb-3">
                        <input class="form-check-input" type="checkbox" name="add_to_queue" id="add_to_queue" value="1" checked>
                        <label class="form-check-label fw-semibold" for="add_to_queue">
                            📅 Also add patient to Today's Waiting Queue
                        </label>
                    </div>
                    <div class="d-flex gap-2">
                        <a href="/" class="btn btn-outline-secondary w-50">Cancel</a>
                        <button type="submit" class="btn btn-success w-50 fw-semibold">✅ Save Full Report & Open Chart</button>
                    </div>
                </form>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/revenue')
@login_required
def revenue_reports():
    if session.get('role_mode', 'doctor') != 'doctor':
        return redirect(url_for('index', pin_error='1'))

    db = get_db()
    uid = session['user_id']
    try:
        res = db.table('visits').select('*, patients(id, name, phone)').eq('user_id', uid).order('created_at', desc=True).execute()
        visits = res.data if res.data else []
    except Exception:
        visits = []

    total_collected = sum([float(v.get('consultation_fee') or 0) for v in visits if v.get('payment_status') == 'Paid'])
    total_pending = sum([float(v.get('consultation_fee') or 0) for v in visits if v.get('payment_status') == 'Pending'])
    total_billed = total_collected + total_pending

    rows = ""
    if visits:
        for idx, v in enumerate(visits, 1):
            p_info = v.get('patients') or {}
            p_name = p_info.get('name', 'Unknown')
            p_phone = p_info.get('phone', 'N/A')
            p_id = p_info.get('id', '#')
            visit_date = v.get('visit_date', v.get('created_at', ''))[:10]
            fee = float(v.get('consultation_fee') or 0)
            status = v.get('payment_status', 'Paid')
            badge_class = "bg-success" if status == "Paid" else "bg-warning text-dark"

            rows += f"""
            <tr>
                <td class="fw-bold">#{idx}</td>
                <td>{visit_date}</td>
                <td><a href="/patient/{p_id}" class="text-decoration-none fw-bold">{p_name}</a> ({p_phone})</td>
                <td>{v.get('diagnosis_tags', 'General Consultation')}</td>
                <td class="fw-bold">₹{fee:,.0f}</td>
                <td><span class="badge {badge_class}">{status}</span></td>
            </tr>
            """
    else:
        rows = '<tr><td colspan="6" class="text-center py-4 text-muted">No financial transaction records found.</td></tr>'

    body = f"""
    <div class="row mb-4">
        <div class="col-md-8">
            <h2 class="fw-bold text-primary">💰 Financial Revenue & Billing Report</h2>
            <p class="text-muted">Detailed ledger of all consultation fees, payments collected, and pending dues.</p>
        </div>
        <div class="col-md-4 text-end">
            <button onclick="window.print()" class="btn btn-outline-primary">🖨️ Print / Save Report PDF</button>
        </div>
    </div>

    <div class="row g-4 mb-4">
        <div class="col-md-4">
            <div class="card shadow-sm border-0 bg-success text-white p-3">
                <div class="card-body">
                    <h6 class="text-uppercase fw-semibold mb-2">Total Collected (Paid)</h6>
                    <h2 class="display-6 fw-bold mb-0">₹{total_collected:,.0f}</h2>
                </div>
            </div>
        </div>
        <div class="col-md-4">
            <div class="card shadow-sm border-0 bg-warning text-dark p-3">
                <div class="card-body">
                    <h6 class="text-uppercase fw-semibold mb-2">Pending Dues</h6>
                    <h2 class="display-6 fw-bold mb-0">₹{total_pending:,.0f}</h2>
                </div>
            </div>
        </div>
        <div class="col-md-4">
            <div class="card shadow-sm border-0 bg-primary text-white p-3">
                <div class="card-body">
                    <h6 class="text-uppercase fw-semibold mb-2">Total Billed Volume</h6>
                    <h2 class="display-6 fw-bold mb-0">₹{total_billed:,.0f}</h2>
                </div>
            </div>
        </div>
    </div>

    <div class="card shadow-sm">
        <div class="card-header bg-white py-3">
            <h5 class="mb-0 text-primary">Consultation Ledger</h5>
        </div>
        <div class="card-body p-0">
            <div class="table-responsive">
                <table class="table table-hover align-middle mb-0">
                    <thead class="table-light">
                        <tr>
                            <th>#</th>
                            <th>Date</th>
                            <th>Patient Name & Phone</th>
                            <th>Diagnosis / Notes</th>
                            <th>Fee Amount</th>
                            <th>Payment Status</th>
                        </tr>
                    </thead>
                    <tbody>
                        {rows}
                    </tbody>
                </table>
            </div>
        </div>
    </div>

    <style>
        @media print {{
            .navbar, .btn, .no-print {{ display: none !important; }}
            body {{ background: white !important; }}
        }}
    </style>
    """
    return render_page(body)


@app.route('/appointments', methods=['GET', 'POST'])
@login_required
def appointments_queue():
    db = get_db()
    uid = session['user_id']
    selected_date = request.args.get('date', str(date.today()))
    error = None
    success = None

    if request.method == 'POST':
        action = request.form.get('action')

        if action == 'add':
            patient_id = request.form.get('patient_id')
            appt_date = request.form.get('appointment_date')
            time_slot = request.form.get('time_slot') or 'Walk-In'

            try:
                db.table('appointments').insert({
                    "user_id": uid,
                    "patient_id": int(patient_id),
                    "appointment_date": appt_date,
                    "time_slot": time_slot,
                    "status": "Waiting"
                }).execute()
                success = "Patient added to waiting queue!"
            except Exception as e:
                error = f"Error adding appointment: {str(e)}"

        elif action == 'update_status':
            appt_id = request.form.get('appointment_id')
            new_status = request.form.get('status')
            try:
                db.table('appointments').update({"status": new_status}).eq('id', appt_id).eq('user_id', uid).execute()
                success = f"Status updated to {new_status}."
            except Exception as e:
                error = f"Error updating status: {str(e)}"

        elif action == 'collect_fee':
            pt_id = request.form.get('patient_id')
            fee_amt = float(request.form.get('fee_amount') or 500)
            pay_mode = request.form.get('payment_mode') or 'UPI'
            try:
                today_visits = (
                    db.table('visits')
                    .select('id, notes')
                    .eq('user_id', uid)
                    .eq('patient_id', int(pt_id))
                    .order('created_at', desc=True)
                    .limit(1)
                    .execute()
                ).data or []
                if today_visits:
                    v_row = today_visits[0]
                    updated_notes = f"{v_row.get('notes') or ''}\n[Fee Paid via {pay_mode}: ₹{fee_amt:,.0f}]".strip()
                    db.table('visits').update({
                        "consultation_fee": fee_amt,
                        "payment_status": "Paid",
                        "notes": updated_notes
                    }).eq('id', v_row['id']).eq('user_id', uid).execute()
                else:
                    db.table('visits').insert({
                        "user_id": uid,
                        "patient_id": int(pt_id),
                        "diagnosis_tags": f"OPD Consultation ({pay_mode})",
                        "notes": f"Consultation fee of ₹{fee_amt:,.0f} collected via {pay_mode}.",
                        "consultation_fee": fee_amt,
                        "payment_status": "Paid"
                    }).execute()
                success = f"Recorded ₹{fee_amt:,.0f} ({pay_mode}) as Paid!"
            except Exception as e:
                error = f"Could not record fee: {str(e)}"

    p_res = db.table('patients').select('id, name, phone').eq('user_id', uid).order('name').execute()
    patients = p_res.data if p_res.data else []

    a_res = db.table('appointments').select('*, patients(name, phone, id)').eq('user_id', uid).eq('appointment_date', selected_date).order('created_at').order('id').execute()
    appointments = a_res.data if a_res.data else []

    waiting_count = sum(1 for a in appointments if a.get('status') == 'Waiting')
    completed_count = sum(1 for a in appointments if a.get('status') == 'Completed')

    patient_options = "".join([f'<option value="{p["id"]}">{p["name"]} ({p["phone"]})</option>' for p in patients])

    rows = ""
    if appointments:
        for idx, a in enumerate(appointments, 1):
            p_info = a.get('patients') or {}
            p_name = p_info.get('name', 'Unknown')
            p_id = p_info.get('id', '#')
            status = a.get('status', 'Waiting')
            slot = a.get('time_slot', 'Walk-in')
            slot_badge = '<span class="badge bg-primary-subtle text-primary border ms-1">QR</span>' if 'QR' in str(slot) else ''

            badge_color = "bg-warning text-dark"
            if status == "In Consultation":
                badge_color = "bg-info text-dark"
            elif status == "Completed":
                badge_color = "bg-success"
            elif status == "Cancelled":
                badge_color = "bg-danger"

            rows += f"""
            <tr>
                <td class="fw-bold">#{idx}</td>
                <td><a href="/patient/{p_id}" class="text-decoration-none fw-bold">{p_name}</a></td>
                <td>{slot} {slot_badge}</td>
                <td><span class="badge {badge_color}">{status}</span></td>
                <td>
                    <form method="POST" class="d-inline me-1">
                        <input type="hidden" name="action" value="update_status">
                        <input type="hidden" name="appointment_id" value="{a['id']}">
                        <select name="status" onchange="this.form.submit()" class="form-select form-select-sm d-inline-block w-auto">
                            <option value="Waiting" {'selected' if status == 'Waiting' else ''}>Waiting</option>
                            <option value="In Consultation" {'selected' if status == 'In Consultation' else ''}>In Consultation</option>
                            <option value="Completed" {'selected' if status == 'Completed' else ''}>Completed</option>
                            <option value="Cancelled" {'selected' if status == 'Cancelled' else ''}>Cancelled</option>
                        </select>
                    </form>
                    <form method="POST" class="d-inline-flex align-items-center gap-1">
                        <input type="hidden" name="action" value="collect_fee">
                        <input type="hidden" name="patient_id" value="{p_id}">
                        <input type="number" name="fee_amount" value="500" class="form-control form-control-sm" style="width:72px;">
                        <select name="payment_mode" class="form-select form-select-sm" style="width:82px;">
                            <option value="UPI">UPI</option>
                            <option value="Cash">Cash</option>
                        </select>
                        <button type="submit" class="btn btn-sm btn-outline-success">Paid</button>
                    </form>
                </td>
            </tr>
            """
    else:
        rows = '<tr><td colspan="5" class="text-center py-4 text-muted">No appointments scheduled for this date.</td></tr>'

    body = f"""
    <div class="row">
        <div class="col-md-12">
            <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-3">
                <h3 class="mb-0">📅 Daily Appointment Queue</h3>
                <div>
                    <span class="badge bg-warning text-dark fs-6 me-2">⏳ Waiting: {waiting_count}</span>
                    <span class="badge bg-success fs-6">✅ Completed: {completed_count}</span>
                </div>
            </div>
            {f'<div class="alert alert-success">{success}</div>' if success else ''}
            {f'<div class="alert alert-danger">{error}</div>' if error else ''}
        </div>

        <div class="col-md-8">
            <div class="card shadow-sm mb-4 p-3">
                <form method="GET" class="row g-3 align-items-center mb-3">
                    <div class="col-auto">
                        <label class="col-form-label fw-bold">Select Date:</label>
                    </div>
                    <div class="col-auto">
                        <input type="date" name="date" value="{selected_date}" class="form-control" onchange="this.form.submit()">
                    </div>
                </form>
                <div class="table-responsive">
                    <table class="table table-hover align-middle mb-0">
                        <thead class="table-light">
                            <tr>
                                <th>Token</th>
                                <th>Patient Name</th>
                                <th>Source / Slot</th>
                                <th>Status</th>
                                <th>Queue & Fee Payment</th>
                            </tr>
                        </thead>
                        <tbody>
                            {rows}
                        </tbody>
                    </table>
                </div>
            </div>
        </div>

        <div class="col-md-4">
            <div class="card shadow-sm p-4">
                <h5 class="text-primary mb-3">➕ Add Patient to Queue</h5>
                <form method="POST">
                    <input type="hidden" name="action" value="add">
                    <div class="mb-3">
                        <label class="form-label">Select Patient</label>
                        <select name="patient_id" class="form-select" required>
                            <option value="">-- Choose Patient --</option>
                            {patient_options}
                        </select>
                        <div class="form-text">Patient not listed? <a href="/register">Register here</a></div>
                    </div>
                    <div class="mb-3">
                        <label class="form-label">Appointment Date</label>
                        <input type="date" name="appointment_date" value="{selected_date}" class="form-control" required>
                    </div>
                    <div class="mb-3">
                        <label class="form-label">Time / Slot</label>
                        <input type="text" name="time_slot" class="form-control" placeholder="e.g. 10:30 AM or Walk-In">
                    </div>
                    <button type="submit" class="btn btn-primary w-100">Add to Queue</button>
                </form>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/register', methods=['GET', 'POST'])
@login_required
def register_patient():
    db = get_db()
    uid = session['user_id']
    error = None
    if request.method == 'POST':
        name = request.form.get('name')
        phone = request.form.get('phone')
        abha_id = request.form.get('abha_id', '').strip()
        age = request.form.get('age')
        gender = request.form.get('gender')

        payload = {
            "user_id": uid,
            "name": name,
            "phone": phone,
            "age": int(age) if age else None,
            "gender": gender
        }
        if abha_id:
            payload["abha_id"] = abha_id

        try:
            response = db.table('patients').insert(payload).execute()

            if response.data:
                patient_id = response.data[0]['id']
                if request.form.get('add_to_queue') == '1':
                    try:
                        db.table('appointments').insert({
                            "user_id": uid,
                            "patient_id": patient_id,
                            "appointment_date": str(date.today()),
                            "time_slot": "Walk-In",
                            "status": "Waiting"
                        }).execute()
                    except Exception:
                        pass
                return redirect(url_for('patient_profile', patient_id=patient_id))
        except Exception as e:
            error = f"Error registering patient: {str(e)}"

    body = f"""
    <div class="row justify-content-center">
        <div class="col-md-6">
            <div class="card shadow-sm p-4">
                <h3 class="mb-3 text-primary">Register New Patient</h3>
                {f'<div class="alert alert-danger">{error}</div>' if error else ''}
                <form method="POST">
                    <div class="mb-3">
                        <label class="form-label">Patient Full Name</label>
                        <input type="text" name="name" class="form-control" required>
                    </div>
                    <div class="mb-3">
                        <label class="form-label">Phone Number (Unique ID)</label>
                        <input type="text" name="phone" class="form-control" required>
                    </div>
                    <div class="mb-3">
                        <label class="form-label">ABHA Health ID (Optional - 14-Digit or @abdm)</label>
                        <input type="text" name="abha_id" class="form-control" placeholder="e.g. 91-1234-5678-9012 or name@abdm">
                        <div class="form-text">No ABHA ID yet? Patient can generate one free at <a href="https://abha.abdm.gov.in/abha/v3/register" target="_blank">abha.abdm.gov.in</a></div>
                    </div>
                    <div class="row">
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Age</label>
                            <input type="number" name="age" class="form-control">
                        </div>
                        <div class="col-md-6 mb-3">
                            <label class="form-label">Gender</label>
                            <select name="gender" class="form-select">
                                <option value="Male">Male</option>
                                <option value="Female">Female</option>
                                <option value="Other">Other</option>
                            </select>
                        </div>
                    </div>
                    <div class="form-check mb-3 p-3 bg-light rounded border">
                        <input class="form-check-input ms-0 me-2" type="checkbox" name="add_to_queue" id="add_to_queue" value="1" checked>
                        <label class="form-check-label fw-semibold text-success" for="add_to_queue">
                            📅 Add to Today's Walk-In Doctor Queue immediately
                        </label>
                    </div>
                    <button type="submit" class="btn btn-primary w-100">Save & Continue</button>
                </form>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/search', methods=['GET'])
@login_required
def search_patients():
    db = get_db()
    uid = session['user_id']
    query = request.args.get('q', '')
    patients = []
    try:
        if query:
            res = (
                db.table('patients')
                .select('*')
                .eq('user_id', uid)
                .or_(f"name.ilike.%{query}%,phone.ilike.%{query}%,abha_id.ilike.%{query}%")
                .execute()
            )
            patients = res.data or []
        else:
            res = db.table('patients').select('*').eq('user_id', uid).order('created_at', desc=True).limit(15).execute()
            patients = res.data or []
    except Exception as e:
        if "JWT" in str(e) or "401" in str(e) or "expired" in str(e).lower():
            session.clear()
            return redirect(url_for('login', next='/search'))
        patients = []

    rows = ""
    if patients:
        for p in patients:
            abha_val = p.get('abha_id') or '—'
            rows += f"""
            <tr>
                <td class="fw-semibold">{p['name']}</td>
                <td>{p['phone']}</td>
                <td><span class="badge bg-light text-dark border">{abha_val}</span></td>
                <td>{p.get('age', '')}</td>
                <td>{p.get('gender', '')}</td>
                <td class="text-end">
                    <form method="POST" action="/queue/quick-add/{p['id']}" class="d-inline me-1">
                        <button type="submit" class="btn btn-sm btn-success">+ Queue</button>
                    </form>
                    <a href="/patient/{p['id']}" class="btn btn-sm btn-outline-primary">View Profile</a>
                </td>
            </tr>
            """
    else:
        rows = '<tr><td colspan="6" class="text-center py-4 text-muted">No patients found.</td></tr>'

    body = f"""
    <div class="row justify-content-center">
        <div class="col-md-10">
            <h3 class="mb-4">Patient Directory & Search</h3>
            <form method="GET" class="input-group mb-4">
                <input type="text" name="q" value="{query}" class="form-control" placeholder="Search by name, phone number, or ABHA ID...">
                <button class="btn btn-primary" type="submit">Search</button>
            </form>
            <div class="card shadow-sm">
                <div class="card-body p-0">
                    <table class="table table-hover mb-0 align-middle">
                        <thead class="table-light">
                            <tr>
                                <th>Name</th>
                                <th>Phone</th>
                                <th>ABHA ID</th>
                                <th>Age</th>
                                <th>Gender</th>
                                <th class="text-end">Action</th>
                            </tr>
                        </thead>
                        <tbody>
                            {rows}
                        </tbody>
                    </table>
                </div>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/patient/<int:patient_id>', methods=['GET', 'POST'])
@login_required
def patient_profile(patient_id):
    db = get_db()
    uid = session['user_id']
    if request.method == 'POST' and request.form.get('action') == 'update_abha':
        new_abha = request.form.get('abha_id', '').strip()
        try:
            db.table('patients').update({"abha_id": new_abha or None}).eq('id', patient_id).eq('user_id', uid).execute()
        except Exception:
            pass
        return redirect(url_for('patient_profile', patient_id=patient_id))

    p_res = db.table('patients').select('*').eq('id', patient_id).eq('user_id', uid).execute()
    if not p_res.data:
        return "Patient not found or unauthorized access.", 404
    patient = p_res.data[0]

    v_res = db.table('visits').select('*, prescriptions(*)').eq('patient_id', patient_id).order('created_at', desc=True).execute()
    visits = v_res.data or []

    today_str = str(date.today())
    todays_visit = next((v for v in visits if str(v.get('visit_date', v.get('created_at', '')))[:10] == today_str), None)

    token = generate_share_token(patient['id'], patient['phone'])
    share_url = url_for('public_patient_share', patient_id=patient['id'], token=token, _external=True)
    wa_phone = format_whatsapp_phone(patient['phone'])
    clinic_name = session.get('clinic_name', 'ClinicDesk')
    wa_message = (
        f"Hello {patient['name']},\n"
        f"Here is your digital prescription, scan summary & medical record from {clinic_name}. "
        f"You can view, print, or share this link with any doctor for a second opinion:\n{share_url}"
    )
    wa_link = f"https://wa.me/{wa_phone}?text={urllib.parse.quote(wa_message)}"

    visit_cards = ""
    if visits:
        for v in visits:
            visit_date = v.get('visit_date', v.get('created_at', ''))[:10]
            fee = v.get('consultation_fee', 0)
            pay_status = v.get('payment_status', 'Paid')
            pay_badge = "bg-success" if pay_status == "Paid" else "bg-warning text-dark"
            diag_badges = render_diagnosis_badges(v.get('diagnosis_tags', ''))
            formatted_notes_html = render_visit_notes_with_report_alerts(v.get('notes', ''))

            rx_list = v.get('prescriptions') or []
            rx_section = render_attachments_gallery(rx_list, max_height="140px", show_large_link=False)

            visit_cards += f"""
            <div class="card shadow-sm mb-3">
                <div class="card-body">
                    <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-2">
                        <h6 class="text-primary fw-bold mb-0">Visit Date: {visit_date}</h6>
                        <div class="d-flex flex-wrap align-items-center">
                            <span class="badge bg-dark me-1 mb-1">Fee: ₹{fee}</span>
                            <span class="badge {pay_badge} me-2 mb-1">{pay_status}</span>
                            {diag_badges}
                        </div>
                    </div>
                    {formatted_notes_html}
                    {rx_section}
                    <div class="mt-3 pt-2 border-top d-flex justify-content-end flex-wrap gap-2">
                        <a href="/visit/{v['id']}/edit-report" class="btn btn-sm btn-warning fw-semibold">✏️ Edit / Verify Report</a>
                        <a href="/visit/{v['id']}/add-report" class="btn btn-sm btn-outline-primary">➕ Add Another Report / Scan to This Visit</a>
                    </div>
                </div>
            </div>
            """
    else:
        visit_cards = '<div class="alert alert-info text-center">No consultation history recorded yet.</div>'

    abha_display = patient.get('abha_id') or ''
    attach_today_btn = (
        f'<a href="/visit/{todays_visit["id"]}/add-report" class="btn btn-primary w-100 mb-2">📎 Add Report to Today\'s Visit (No Extra Fee)</a>'
        if todays_visit else ""
    )
    new_visit_btn_class = "btn btn-outline-success w-100 mb-2" if todays_visit else "btn btn-success w-100 mb-2"
    report_saved_banner = (
        '<div class="alert alert-success py-2">✅ Report updated and synced with the patient share link!</div>'
        if request.args.get('report_updated') == '1' else ''
    )

    body = f"""
    <div class="row">
        <div class="col-md-4">
            <div class="card shadow-sm p-4 mb-4">
                <h4 class="text-primary">{patient['name']}</h4>
                <p class="mb-1"><strong>Phone:</strong> {patient['phone']}</p>
                <p class="mb-1"><strong>Age:</strong> {patient.get('age', '')} | <strong>Gender:</strong> {patient.get('gender', '')}</p>
                
                <form method="POST" class="mt-2 mb-3 p-2 bg-light rounded border">
                    <input type="hidden" name="action" value="update_abha">
                    <label class="form-label small fw-bold mb-1 text-secondary">🇮🇳 ABHA Health ID</label>
                    <div class="input-group input-group-sm">
                        <input type="text" name="abha_id" value="{abha_display}" class="form-control" placeholder="14-digit ABHA ID">
                        <button type="submit" class="btn btn-outline-primary">Save</button>
                    </div>
                </form>

                {attach_today_btn}
                <a href="/visit/new/{patient['id']}" class="{new_visit_btn_class}">🩺 Log Visit, Digital Rx & Fee</a>
                <a href="{wa_link}" target="_blank" class="btn btn-outline-success w-100 mb-2">📲 Send Rx & Records on WhatsApp</a>
                <button type="button" onclick="copyShareLink()" class="btn btn-outline-primary w-100 mb-2">🔗 Copy Second-Opinion Link</button>
                <a href="/patient/{patient['id']}/print" target="_blank" class="btn btn-outline-secondary w-100">🖨️ Print / Save PDF Rx Summary</a>
                <div id="copyAlert" class="text-success small mt-2 text-center fw-semibold" style="display:none;">✅ Second-opinion link copied!</div>
            </div>
        </div>
        <div class="col-md-8">
            <h4 class="mb-3">Consultation History, Prescriptions & Billing</h4>
            {report_saved_banner}
            {visit_cards}
        </div>
    </div>
    <script>
        function copyShareLink() {{
            navigator.clipboard.writeText("{share_url}");
            document.getElementById("copyAlert").style.display = "block";
            setTimeout(() => {{ document.getElementById("copyAlert").style.display = "none"; }}, 3000);
        }}
    </script>
    """
    return render_page(body)


@app.route('/visit/<int:visit_id>/edit-report', methods=['GET', 'POST'])
@login_required
def edit_visit_report(visit_id):
    """Lets the doctor/radiologist edit AI-generated findings, update status tags, and mark the report verified."""
    db = get_db()
    uid = session.get('user_id')
    if not uid:
        return redirect(url_for('logout'))

    try:
        v_res = db.table('visits').select('*, patients(id, name)').eq('id', visit_id).eq('user_id', uid).execute()
        if not v_res.data:
            return "Visit not found or unauthorized access.", 404
        visit = v_res.data[0]
        patient_info = visit.get('patients') or {}
        patient_id = patient_info.get('id') or visit.get('patient_id')
        patient_name = patient_info.get('name', 'Patient')
    except Exception as e:
        return f"<div style='padding:20px;font-family:sans-serif;'><h3>Database Error</h3><p>{str(e)}</p><a href='/'>Back to Dashboard</a></div>", 500

    error = None
    if request.method == 'POST':
        updated_diag = (request.form.get('diagnosis_tags') or '').strip()
        updated_notes = (request.form.get('notes') or '').strip()
        mark_verified = request.form.get('mark_verified') == '1'

        if mark_verified:
            doctor_label = session.get('doctor_name', 'Radiologist')
            verify_stamp = f"✅ [Verified by Radiologist / {doctor_label} on {date.today()}]"
            if "[AI Preliminary Image Observation — Verify with Radiologist Report]" in updated_notes:
                updated_notes = updated_notes.replace(
                    "⚠️ [AI Preliminary Image Observation — Verify with Radiologist Report]",
                    verify_stamp
                ).replace(
                    "[AI Preliminary Image Observation — Verify with Radiologist Report]",
                    verify_stamp
                )
            elif "Verified by Radiologist" not in updated_notes:
                updated_notes = f"{verify_stamp}\n\n{updated_notes}"

        try:
            db.table('visits').update({
                "diagnosis_tags": updated_diag or "General Consultation",
                "notes": updated_notes
            }).eq('id', visit_id).eq('user_id', uid).execute()
            return redirect(url_for('patient_profile', patient_id=patient_id, report_updated='1'))
        except Exception as e:
            error = f"Error saving edited report: {str(e)}"

    current_diag = (visit.get('diagnosis_tags') or '').replace('"', '&quot;')
    current_notes = (visit.get('notes') or '')
    visit_date = str(visit.get('visit_date', visit.get('created_at', '')))[:10]

    body = f"""
    <div class="row justify-content-center">
        <div class="col-md-9">
            <div class="card shadow-sm border-warning p-4">
                <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-2">
                    <h3 class="text-primary mb-0">✏️ Edit & Verify AI Report</h3>
                    <span class="badge bg-warning text-dark">Radiologist Review Mode</span>
                </div>
                <p class="text-muted small mb-3">Patient: <strong>{patient_name}</strong> | Visit Date: <strong>{visit_date}</strong> — Any edits you save here automatically update the patient's share link and printed PDF.</p>
                {f'<div class="alert alert-danger">{error}</div>' if error else ''}
                <form method="POST">
                    <div class="mb-3">
                        <label class="form-label fw-semibold">Diagnosis / Status Badges</label>
                        <input type="text" name="diagnosis_tags" value="{current_diag}" class="form-control" placeholder="e.g. NORMAL [MRI #1]: Unremarkable study">
                        <div class="form-text">Tip: Start with <code>NORMAL [...]</code> or <code>ABNORMAL [...]</code> (separated by <code>|</code> for multiple reports).</div>
                    </div>
                    <div class="mb-3">
                        <label class="form-label fw-semibold">Report Findings & Notes (Editable)</label>
                        <textarea name="notes" class="form-control font-monospace" rows="16" required>{current_notes}</textarea>
                    </div>
                    <div class="form-check mb-3 p-3 bg-success-subtle border border-success rounded">
                        <input class="form-check-input ms-0 me-2" type="checkbox" name="mark_verified" id="mark_verified" value="1" checked>
                        <label class="form-check-label fw-semibold text-success" for="mark_verified">
                            ✅ Mark as Verified by Radiologist ({session.get('doctor_name', 'Doctor')})
                        </label>
                    </div>
                    <div class="d-flex gap-2">
                        <a href="/patient/{patient_id}" class="btn btn-outline-secondary w-50">Cancel</a>
                        <button type="submit" class="btn btn-success w-50 fw-semibold">💾 Save & Sign Off Report</button>
                    </div>
                </form>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/visit/<int:visit_id>/add-report', methods=['GET', 'POST'])
@login_required
def add_report_to_visit(visit_id):
    """Attaches one or more extra scans/reports to an existing visit without duplicating the visit or fee."""
    db = get_db()
    uid = session.get('user_id')
    if not uid:
        return redirect(url_for('logout'))

    try:
        v_res = db.table('visits').select('*, patients(id, name)').eq('id', visit_id).eq('user_id', uid).execute()
        if not v_res.data:
            return "Visit not found or unauthorized access.", 404
        visit = v_res.data[0]
        patient_info = visit.get('patients') or {}
        patient_id = patient_info.get('id') or visit.get('patient_id')
        patient_name = patient_info.get('name', 'Patient')
    except Exception as e:
        return f"<div style='padding:20px;font-family:sans-serif;'><h3>Database Error</h3><p>{str(e)}</p><a href='/'>Back to Dashboard</a></div>", 500

    error = None
    if request.method == 'POST':
        document_type = request.form.get('document_type', 'Lab Report')
        files = request.files.getlist('prescription_files')
        use_ai_ocr = request.form.get('use_ai_ocr')

        valid_files = [f for f in files if f and f.filename != '']
        if not valid_files:
            error = "Please choose at least one report or scan file to attach."
        else:
            try:
                existing_notes = (visit.get('notes') or '').strip()
                existing_diag = (visit.get('diagnosis_tags') or '').strip()
                existing_rx_count = len(
                    db.table('prescriptions').select('id').eq('visit_id', visit_id).execute().data or []
                )
                diag_segments = [
                    s.strip() for s in existing_diag.split('|')
                    if s.strip() and s.strip() != "General Consultation"
                ]
                appended_notes = []
                processed_for_compare = []

                for offset, file in enumerate(valid_files, 1):
                    idx = existing_rx_count + offset
                    raw_bytes = file.read()
                    raw_mime = file.content_type or 'image/jpeg'
                    file_bytes, mime_type = compress_image_for_ocr(raw_bytes, raw_mime)
                    processed_for_compare.append((idx, file.filename, file_bytes, mime_type, document_type))

                    report_label = f"{document_type} #{idx} ({file.filename})"
                    if use_ai_ocr and file_bytes:
                        ai_diag, ai_notes = extract_medical_file_with_ai(file_bytes, mime_type, document_type)
                        diag_segments.append(build_report_abnormal_tag(report_label, ai_diag))
                        appended_notes.append(f"--- {report_label} ---\n{ai_notes}")

                    filename = secure_filename(file.filename) or f"report_{idx}.jpg"
                    file_path = f"visit_{visit_id}_{int(time.time())}_{idx}_{filename}"

                    db.storage.from_('prescriptions').upload(
                        file_path, file_bytes, {"content-type": mime_type}
                    )
                    public_url = db.storage.from_('prescriptions').get_public_url(file_path)

                    db.table('prescriptions').insert({
                        "visit_id": visit_id,
                        "prescription_url": public_url,
                        "document_type": document_type
                    }).execute()

                if use_ai_ocr and len(processed_for_compare) >= 2:
                    cmp_diag, cmp_notes = analyze_xray_and_report_comparison(processed_for_compare)
                    if cmp_notes:
                        appended_notes.append(cmp_notes)
                        if cmp_diag:
                            diag_segments.append(build_report_abnormal_tag("X-Ray vs Report Check", cmp_diag))

                if appended_notes or diag_segments:
                    joined_new = "\n\n".join(appended_notes)
                    updated_notes = f"{existing_notes}\n\n{joined_new}".strip() if existing_notes else joined_new
                    updated_diag = " | ".join(diag_segments) if diag_segments else (existing_diag or "General Consultation")
                    db.table('visits').update({
                        "diagnosis_tags": updated_diag,
                        "notes": updated_notes
                    }).eq('id', visit_id).eq('user_id', uid).execute()

                return redirect(url_for('patient_profile', patient_id=patient_id))
            except Exception as e:
                error = f"Error attaching report: {str(e)}"

    visit_date = visit.get('visit_date', visit.get('created_at', ''))[:10]

    body = f"""
    <div class="row justify-content-center">
        <div class="col-md-7">
            <div class="card shadow-sm p-4">
                <h3 class="mb-1 text-primary">➕ Add Reports / Scans to Existing Visit</h3>
                <p class="text-muted small mb-3">Patient: <strong>{patient_name}</strong> | Visit Date: <strong>{visit_date}</strong> (No extra fee will be charged)</p>
                {f'<div class="alert alert-danger">{error}</div>' if error else ''}
                <form method="POST" enctype="multipart/form-data">
                    <div class="mb-3">
                        <label class="form-label">Document Type</label>
                        <select name="document_type" class="form-select">
                            <option value="Lab Report">Blood / Lab Report (PDF / Image)</option>
                            <option value="X-Ray">X-Ray Image / Bone Scan</option>
                            <option value="Ultrasound">Ultrasound / Echo</option>
                            <option value="MRI">MRI / CT Scan</option>
                            <option value="Prescription">Prescription</option>
                        </select>
                    </div>
                    <div class="mb-3">
                        <label class="form-label">Select One or Multiple Files (Images / PDFs)</label>
                        <input type="file" name="prescription_files" class="form-control" accept="image/*,.pdf" multiple required>
                        <div class="form-text">Hold <strong>Ctrl</strong> (or select multiple photos/PDFs on phone) to attach all pages/reports at once.</div>
                        <div class="form-check mt-2">
                            <input class="form-check-input" type="checkbox" name="use_ai_ocr" id="use_ai_ocr" value="1" checked>
                            <label class="form-check-label fw-semibold text-success" for="use_ai_ocr">
                                🤖 Extract & Append Separate Abnormal Findings with Gemini AI Vision
                            </label>
                        </div>
                    </div>
                    <div class="d-flex gap-2">
                        <a href="/patient/{patient_id}" class="btn btn-outline-secondary w-50">Cancel</a>
                        <button type="submit" class="btn btn-primary w-50">Attach Reports to Visit</button>
                    </div>
                </form>
            </div>
        </div>
    </div>
    """
    return render_page(body)


@app.route('/share/<int:patient_id>/<token>')
def public_patient_share(patient_id, token):
    """Public read-only patient medical record & scan portal for second opinions (no login required)."""
    p_res = supabase.table('patients').select('*').eq('id', patient_id).execute()
    if not p_res.data:
        return "Record not found", 404
    patient = p_res.data[0]

    expected_token = generate_share_token(patient['id'], patient['phone'])
    if not hmac.compare_digest(token, expected_token):
        return "Invalid or expired share link.", 403

    clinic_info = get_clinic_info(patient.get('user_id'))
    v_res = supabase.table('visits').select('*, prescriptions(*)').eq('patient_id', patient_id).order('created_at', desc=True).execute()
    visits = v_res.data

    visit_cards = ""
    if visits:
        for v in visits:
            visit_date = v.get('visit_date', v.get('created_at', ''))[:10]
            diag_badges = render_diagnosis_badges(v.get('diagnosis_tags', 'Consultation'))
            formatted_notes_html = render_visit_notes_with_report_alerts(v.get('notes', ''))
            rx_list = v.get('prescriptions') or []
            rx_section = render_attachments_gallery(rx_list, max_height="200px", show_large_link=True)

            visit_cards += f"""
            <div class="card shadow-sm mb-3">
                <div class="card-body">
                    <div class="d-flex justify-content-between align-items-center flex-wrap gap-2 mb-2">
                        <h6 class="text-primary fw-bold mb-0">Consultation Date: {visit_date}</h6>
                        <div class="d-flex flex-wrap">{diag_badges}</div>
                    </div>
                    {formatted_notes_html}
                    {rx_section}
                </div>
            </div>
            """
    else:
        visit_cards = '<div class="alert alert-info">No consultation records available yet.</div>'

    abha_line = f"<p class='mb-0'><strong>ABHA Health ID:</strong> {patient['abha_id']}</p>" if patient.get('abha_id') else ""

    html = f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>Patient Medical Records - {patient['name']}</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
    </head>
    <body class="bg-light">
        <nav class="navbar navbar-dark bg-primary shadow-sm mb-4">
            <div class="container">
                <span class="navbar-brand fw-bold">🏥 {clinic_info['clinic_name']} — Digital Health Record</span>
                <button onclick="window.print()" class="btn btn-outline-light btn-sm">🖨️ Print / Save PDF</button>
            </div>
        </nav>
        <div class="container mb-5" style="max-width: 850px;">
            <div class="card shadow-sm p-4 mb-4 border-primary">
                <div class="d-flex justify-content-between align-items-start">
                    <div>
                        <h3 class="text-primary mb-1">{patient['name']}</h3>
                        <p class="mb-1"><strong>Age:</strong> {patient.get('age', 'N/A')} | <strong>Gender:</strong> {patient.get('gender', 'N/A')}</p>
                        {abha_line}
                    </div>
                    <div class="text-end">
                        <span class="badge bg-success mb-1">Verified Digital Record</span>
                        <div class="small text-muted">Consulting: {clinic_info['doctor_name']}</div>
                    </div>
                </div>
            </div>
            <h5 class="mb-3 text-secondary">Medical History, Prescriptions & Diagnostic Scans</h5>
            {visit_cards}
        </div>
    </body>
    </html>
    """
    return html


@app.route('/patient/<int:patient_id>/print')
@login_required
def print_patient_summary(patient_id):
    db = get_db()
    uid = session['user_id']
    clinic_name = session.get('clinic_name', 'ClinicDesk')
    doctor_name = session.get('doctor_name', 'Doctor')

    p_res = db.table('patients').select('*').eq('id', patient_id).eq('user_id', uid).execute()
    if not p_res.data:
        return "Patient not found", 404
    patient = p_res.data[0]

    v_res = db.table('visits').select('*, prescriptions(*)').eq('patient_id', patient_id).order('created_at', desc=True).execute()
    visits = v_res.data

    visit_rows = ""
    if visits:
        for v in visits:
            visit_date = v.get('visit_date', v.get('created_at', ''))[:10]
            fee = v.get('consultation_fee', 0)
            pay_status = v.get('payment_status', 'Paid')
            formatted_notes_html = render_visit_notes_with_report_alerts(v.get('notes', ''))
            rx_html = ""
            for idx, rx in enumerate(v.get('prescriptions') or [], 1):
                rx_url = rx['prescription_url']
                doc_type = rx.get('document_type', 'Prescription')
                if not rx_url.lower().endswith('.pdf'):
                    rx_html += f'<div style="display:inline-block; margin: 10px 10px 0 0; vertical-align:top;"><p class="mb-1"><strong>[{doc_type} #{idx}]</strong></p><img src="{rx_url}" style="max-width: 240px; border: 1px solid #ccc; padding: 4px;" alt="Scan"></div>'
                else:
                    rx_html += f'<div style="margin-top: 8px;"><p class="mb-1"><strong>[{doc_type} #{idx}]</strong> - <a href="{rx_url}" target="_blank">View PDF Document</a></p></div>'

            visit_rows += f"""
            <div style="border-bottom: 1px solid #ddd; padding-bottom: 15px; margin-bottom: 15px;">
                <p><strong>Date:</strong> {visit_date} | <strong>Findings Summary:</strong> {v.get('diagnosis_tags', 'N/A')} | <strong>Fee:</strong> ₹{fee} ({pay_status})</p>
                <div>{formatted_notes_html}</div>
                <div>{rx_html}</div>
            </div>
            """
    else:
        visit_rows = "<p>No visit history recorded.</p>"

    abha_print = f"<div class='col-md-12 mt-2'><strong>ABHA ID:</strong> {patient['abha_id']}</div>" if patient.get('abha_id') else ""

    html = f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>Patient Medical & Rx Summary - {patient['name']}</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
        <style>
            @media print {{
                .no-print {{ display: none !important; }}
                body {{ background: white !important; font-size: 14px; }}
            }}
        </style>
    </head>
    <body class="bg-white p-5" onload="window.print()">
        <div class="container">
            <div class="d-flex justify-content-between align-items-center border-bottom pb-3 mb-4">
                <div>
                    <h2>🏥 {clinic_name} — Digital Prescription & Summary</h2>
                    <p class="text-muted mb-0">Attending Physician: {doctor_name} | Powered by ClinicDesk</p>
                </div>
                <button onclick="window.print()" class="btn btn-primary no-print">🖨️ Print / Save PDF</button>
            </div>

            <div class="card p-3 mb-4 bg-light border-0">
                <h4 class="text-primary">{patient['name']}</h4>
                <div class="row">
                    <div class="col-md-4"><strong>Phone:</strong> {patient['phone']}</div>
                    <div class="col-md-4"><strong>Age:</strong> {patient.get('age', 'N/A')}</div>
                    <div class="col-md-4"><strong>Gender:</strong> {patient.get('gender', 'N/A')}</div>
                    {abha_print}
                </div>
            </div>

            <h4 class="mb-3">Visit, Prescription, Scan & Billing History</h4>
            {visit_rows}
        </div>
    </body>
    </html>
    """
    return html


@app.route('/visit/new/<int:patient_id>', methods=['GET', 'POST'])
@login_required
def log_visit(patient_id):
    db = get_db()
    uid = session.get('user_id')
    if not uid:
        return redirect(url_for('logout'))

    try:
        p_res = db.table('patients').select('*').eq('id', patient_id).eq('user_id', uid).execute()
        if not p_res.data:
            return "Patient not found or unauthorized access.", 404
        patient = p_res.data[0]
        patient_name = patient['name']

        v_check = db.table('visits').select('id, created_at, visit_date, notes').eq('patient_id', patient_id).order('created_at', desc=True).limit(25).execute()
        patient_visits_list = v_check.data or []
        today_str = str(date.today())
        todays_visit = next(
            (v for v in patient_visits_list if str(v.get('visit_date', v.get('created_at', '')))[:10] == today_str),
            None
        )

        last_rx_items = []
        for prev_v in patient_visits_list:
            extracted = extract_rx_entries_from_notes(prev_v.get('notes') or '')
            if extracted:
                last_rx_items = extracted
                break

        med_suggestions = {
            "Tab. Paracetamol 650mg", "Tab. Crocin 650mg", "Tab. Dolo 650mg",
            "Tab. Pan-D 40mg", "Tab. Augmentin 625mg", "Tab. Azithral 500mg",
            "Tab. Allegra 120mg", "Tab. Montair LC", "Tab. Zerodol-SP",
            "Tab. Telma 40mg", "Tab. Glycomet-GP 1", "Cap. Becosules Z",
            "Syp. Grilinctus 100ml", "Tab. Ondem 4mg", "Tab. Pantop 40mg",
            "Tab. Combiflam", "Tab. Cetirizine 10mg", "Tab. Amoxyclav 625mg",
            "Tab. Metformin 500mg", "Tab. Syndopa 110mg"
        }
        clinic_visits_list = []
        try:
            all_v = db.table('visits').select('notes, visit_date, created_at').eq('user_id', uid).order('created_at', desc=True).limit(120).execute()
            clinic_visits_list = all_v.data or []
            for row in clinic_visits_list:
                for item in extract_rx_entries_from_notes(row.get('notes') or ''):
                    med_suggestions.add(item["name"])
        except Exception:
            pass

        rep_stats = build_medicine_repetition_stats(patient_visits_list, clinic_visits_list)
    except Exception as e:
        return f"<div style='padding:20px;font-family:sans-serif;'><h3>Database Error</h3><p>{str(e)}</p><a href='/'>Back to Dashboard</a></div>", 500

    error = None
    if request.method == 'POST':
        diagnosis = (request.form.get('diagnosis') or '').strip()
        notes = (request.form.get('notes') or '').strip()
        document_type = request.form.get('document_type', 'Prescription')
        fee = request.form.get('consultation_fee', 0)
        payment_status = request.form.get('payment_status', 'Paid')
        payment_mode = request.form.get('payment_mode', 'UPI')
        followup_days = (request.form.get('followup_days') or '').strip()
        files = request.files.getlist('prescription_files')
        use_ai_ocr = request.form.get('use_ai_ocr')

        med_names = request.form.getlist('med_name[]')
        med_doses = request.form.getlist('med_dose[]')
        med_timings = request.form.getlist('med_timing[]')
        med_durations = request.form.getlist('med_duration[]')

        rx_lines = []
        for idx_m, m_name in enumerate(med_names):
            m_clean = (m_name or '').strip()
            if m_clean:
                dose = med_doses[idx_m] if idx_m < len(med_doses) else '1-0-1'
                timing = med_timings[idx_m] if idx_m < len(med_timings) else 'After Food'
                dur = (med_durations[idx_m] if idx_m < len(med_durations) else '5 Days').strip() or '5 Days'
                salt_resolved = resolve_medicine_salt(m_clean)
                salt_tag = f" [Salt: {salt_resolved}]" if salt_resolved else ""
                rx_lines.append(f"{len(rx_lines) + 1}. {m_clean}{salt_tag}  —  [{dose}] ({timing}) for {dur}")

        rx_block = ""
        if rx_lines:
            rx_block = "💊 DIGITAL PRESCRIPTION (Rx):\n" + "\n".join(rx_lines)
        if followup_days:
            rx_block += f"\n\n📅 Follow-Up Advice: Review after {followup_days}."

        fee_note = f"Payment Mode: {payment_mode} ({payment_status})"
        if notes:
            notes = f"{notes}\n{fee_note}"
        else:
            notes = fee_note

        if rx_block:
            notes = f"{rx_block}\n\n{notes}".strip()

        doc_types_list = request.form.getlist('file_doc_type[]')
        valid_files = []
        last_doc_type = document_type
        for idx_f, f in enumerate(files):
            if f and f.filename != '':
                if idx_f < len(doc_types_list) and doc_types_list[idx_f]:
                    last_doc_type = doc_types_list[idx_f]
                valid_files.append((f, last_doc_type))

        try:
            processed_files = []
            ai_summaries = []
            diag_segments = [diagnosis] if diagnosis else []

            for idx, (file, f_doc_type) in enumerate(valid_files, 1):
                raw_bytes = file.read()
                raw_mime = file.content_type or 'image/jpeg'
                file_bytes, mime_type = compress_image_for_ocr(raw_bytes, raw_mime)
                processed_for_compare_item = (idx, file.filename, file_bytes, mime_type, f_doc_type)
                processed_files.append(processed_for_compare_item)

                report_label = f"{f_doc_type} #{idx} ({file.filename})"
                if use_ai_ocr and file_bytes:
                    ai_diag, ai_notes = extract_medical_file_with_ai(file_bytes, mime_type, f_doc_type)
                    diag_segments.append(build_report_abnormal_tag(report_label, ai_diag))
                    ai_summaries.append(f"--- {report_label} ---\n{ai_notes}")

            if use_ai_ocr and len(processed_files) >= 2:
                cmp_diag, cmp_notes = analyze_xray_and_report_comparison(processed_files)
                if cmp_notes:
                    ai_summaries.append(cmp_notes)
                    if cmp_diag:
                        diag_segments.append(build_report_abnormal_tag("X-Ray vs Report Check", cmp_diag))

            if ai_summaries:
                combined_ai = "\n\n".join(ai_summaries)
                notes = f"{notes}\n\n{combined_ai}" if notes else combined_ai

            final_diagnosis = " | ".join(diag_segments) if diag_segments else "General Consultation"

            v_res = db.table('visits').insert({
                "user_id": uid,
                "patient_id": patient_id,
                "diagnosis_tags": final_diagnosis,
                "notes": notes,
                "consultation_fee": float(fee) if fee else 0,
                "payment_status": payment_status
            }).execute()

            if v_res.data and processed_files:
                visit_id = v_res.data[0]['id']
                for idx, orig_name, file_bytes, mime_type, f_doc_type in processed_files:
                    filename = secure_filename(orig_name) or f"scan_{idx}.jpg"
                    file_path = f"visit_{visit_id}_{int(time.time())}_{idx}_{filename}"

                    db.storage.from_('prescriptions').upload(
                        file_path, file_bytes, {"content-type": mime_type}
                    )
                    public_url = db.storage.from_('prescriptions').get_public_url(file_path)

                    db.table('prescriptions').insert({
                        "visit_id": visit_id,
                        "prescription_url": public_url,
                        "document_type": f_doc_type
                    }).execute()

            try:
                db.table('appointments').update({"status": "Completed"}).eq('user_id', uid).eq('patient_id', patient_id).eq('appointment_date', str(date.today())).in_('status', ['Waiting', 'In Consultation']).execute()
            except Exception:
                pass

            return redirect(url_for('patient_profile', patient_id=patient_id))
        except Exception as e:
            error = f"Error saving consultation: {str(e)}"

    datalist_options = "".join([f'<option value="{med}">' for med in sorted(med_suggestions)])
    last_rx_json = json.dumps(last_rx_items)
    repeat_rx_btn = (
        '<button type="button" class="btn btn-sm btn-success me-2" onclick="repeatLastRx()">🔁 Repeat Last Rx</button>'
        if last_rx_items else ""
    )

    crocin_pt = rep_stats["crocin_patient"]
    crocin_dates_str = ", ".join(crocin_pt["dates"]) if crocin_pt["dates"] else "None"
    pcm_brands_str = ", ".join(rep_stats["paracetamol_patient_brands"]) if rep_stats["paracetamol_patient_brands"] else "None"
    crocin_banner = f"""
    <div class="alert alert-info border-info py-2 px-3 small mb-3">
        <strong>💊 Crocin / Paracetamol Salt & Brand Tracker:</strong>
        Crocin given to <strong>{patient_name}</strong>: <strong>{crocin_pt['count']} time(s)</strong> (Dates: {crocin_dates_str})
        &nbsp;|&nbsp; Any <strong>Paracetamol</strong> brand to {patient_name}: <strong>{rep_stats['paracetamol_patient_count']} time(s)</strong> ({pcm_brands_str})
        &nbsp;|&nbsp; Clinic recent visits: Crocin <strong>{rep_stats['crocin_clinic_count']}x</strong>, Paracetamol salt <strong>{rep_stats['paracetamol_clinic_count']}x</strong>.
    </div>
    """

    top_med_pills = "".join([
        f'<span class="badge bg-white text-dark border me-1 mb-1">{m["display"]}: <strong>{m["count"]}x</strong></span>'
        for m in rep_stats["top_clinic_meds"]
    ]) or '<span class="text-muted small">No prior prescriptions logged yet.</span>'

    same_day_warning = ""
    if todays_visit:
        same_day_warning = f"""
        <div class="alert alert-warning border-warning shadow-sm">
            <strong>⚠️ Same-Day Visit Detected:</strong> {patient_name} already has a visit logged today.<br>
            If the patient is simply handing over an extra report or scan from today's consultation,
            <a href="/visit/{todays_visit['id']}/add-report" class="alert-link fw-bold">click here to attach it to today's visit without charging a duplicate fee</a>.
        </div>
        """

    rep_history_json = json.dumps(rep_stats["patient_med_history"])
    salt_history_json = json.dumps(rep_stats["patient_salt_history"])
    known_salts_json = json.dumps(KNOWN_MEDICINE_SALTS)

    body = f"""
    <div class="row justify-content-center">
        <div class="col-md-9">
            <div class="card shadow-sm p-4">
                <h3 class="mb-3 text-primary">🩺 Log Visit, Digital Rx & Scans for {patient_name}</h3>
                {same_day_warning}
                {crocin_banner}
                {f'<div class="alert alert-danger">{error}</div>' if error else ''}
                <form method="POST" enctype="multipart/form-data">
                    <div class="mb-3">
                        <label class="form-label fw-semibold">Diagnosis / Symptoms (Optional if AI OCR is checked)</label>
                        <input type="text" name="diagnosis" class="form-control" placeholder="e.g. Fever, Gall bladder stone, or let AI fill this">
                    </div>

                    <div class="card bg-light border-primary-subtle mb-3 p-3">
                        <div class="d-flex justify-content-between align-items-center mb-2 flex-wrap gap-2">
                            <span class="fw-bold text-primary">💊 1-Click Digital Prescription Pad (Rx)</span>
                            <div>
                                {repeat_rx_btn}
                                <button type="button" class="btn btn-sm btn-outline-primary" onclick="addMedRow()">+ Add Medicine</button>
                            </div>
                        </div>
                        <datalist id="clinicMedList">
                            {datalist_options}
                        </datalist>
                        <div id="rxContainer">
                            <div class="row g-2 mb-2 rx-row">
                                <div class="col-md-5">
                                    <div class="input-group input-group-sm">
                                        <input type="text" name="med_name[]" list="clinicMedList" class="form-control med-name-input" placeholder="Type medicine (e.g. Tab. Crocin 650mg or Levodopa)" oninput="checkMedRepetition(this)" onchange="checkMedRepetition(this)">
                                        <button type="button" class="btn btn-outline-secondary" onclick="lookupSaltForRow(this)">Find Salt</button>
                                    </div>
                                    <div class="small text-muted salt-preview mt-1" style="font-size:0.78rem;"></div>
                                </div>
                                <div class="col-md-2">
                                    <select name="med_dose[]" class="form-select form-select-sm">
                                        <option value="1-0-1">1-0-1 (M-N)</option>
                                        <option value="1-0-0">1-0-0 (Morning)</option>
                                        <option value="0-0-1">0-0-1 (Night)</option>
                                        <option value="1-1-1">1-1-1 (TDS)</option>
                                        <option value="SOS">SOS (As needed)</option>
                                    </select>
                                </div>
                                <div class="col-md-3">
                                    <select name="med_timing[]" class="form-select form-select-sm">
                                        <option value="After Food">After Food</option>
                                        <option value="Before Breakfast">Before Breakfast</option>
                                        <option value="Before Food">Before Food</option>
                                        <option value="At Bedtime">At Bedtime</option>
                                    </select>
                                </div>
                                <div class="col-md-2">
                                    <input type="text" name="med_duration[]" class="form-control form-control-sm" placeholder="5 Days" value="5 Days">
                                </div>
                            </div>
                        </div>
                        <div id="medRepeatAlert" class="alert alert-warning py-1 px-2 small mt-2 mb-2" style="display:none;"></div>
                        <div class="mt-2 pt-2 border-top small">
                            <span class="fw-semibold text-secondary me-1">📊 Top Prescribed in Clinic:</span>
                            {top_med_pills}
                        </div>
                        <div class="row g-2 mt-2 align-items-center">
                            <div class="col-auto">
                                <label class="small fw-semibold text-secondary mb-0">📅 Follow-Up Review:</label>
                            </div>
                            <div class="col-md-4">
                                <select name="followup_days" class="form-select form-select-sm">
                                    <option value="">No specific follow-up</option>
                                    <option value="3 Days">After 3 Days</option>
                                    <option value="5 Days">After 5 Days</option>
                                    <option value="7 Days">After 7 Days</option>
                                    <option value="15 Days">After 15 Days</option>
                                    <option value="1 Month (with Repeat Labs)">After 1 Month (with Repeat Labs)</option>
                                    <option value="3 Months (HbA1c / Routine)">After 3 Months (HbA1c / Routine)</option>
                                </select>
                            </div>
                        </div>
                    </div>

                    <div class="mb-3">
                        <label class="form-label">Clinical Notes / Additional Advice</label>
                        <textarea name="notes" class="form-control" rows="2" placeholder="Add custom notes or leave for AI extraction..."></textarea>
                    </div>

                    <div class="card bg-light border-secondary-subtle mb-3 p-3">
                        <div class="d-flex justify-content-between align-items-center mb-2">
                            <span class="fw-bold text-dark">📎 Upload Prescriptions, Lab Reports (PDF) & X-Ray Images</span>
                            <button type="button" class="btn btn-sm btn-outline-success fw-semibold" onclick="addFileRow()">+ Add Another File</button>
                        </div>
                        <div id="fileRowsContainer">
                            <div class="row g-2 mb-2 file-upload-row align-items-center">
                                <div class="col-md-4">
                                    <select name="file_doc_type[]" class="form-select form-select-sm">
                                        <option value="Lab Report">Lab / Radiologist Report (PDF / Image)</option>
                                        <option value="X-Ray">X-Ray Image / Bone Scan</option>
                                        <option value="Prescription">Prescription</option>
                                        <option value="Ultrasound">Ultrasound / Echo</option>
                                        <option value="MRI">MRI / CT Scan</option>
                                    </select>
                                </div>
                                <div class="col-md-8">
                                    <input type="file" name="prescription_files" class="form-control form-control-sm" accept="image/*,.pdf">
                                </div>
                            </div>
                        </div>
                        <div class="form-text">Click <strong>+ Add Another File</strong> to upload multiple reports/scans—each report's abnormal findings are extracted and shown separately on the patient chart.</div>
                        <div class="form-check mt-2">
                            <input class="form-check-input" type="checkbox" name="use_ai_ocr" id="use_ai_ocr" value="1" checked>
                            <label class="form-check-label fw-semibold text-success" for="use_ai_ocr">
                                🤖 Extract Separate Abnormal Findings Per Report with Gemini AI
                            </label>
                        </div>
                    </div>
                    <div class="row">
                        <div class="col-md-4 mb-3">
                            <label class="form-label">Consultation Fee (₹)</label>
                            <input type="number" name="consultation_fee" class="form-control" placeholder="500" value="500">
                        </div>
                        <div class="col-md-4 mb-3">
                            <label class="form-label">Payment Mode</label>
                            <select name="payment_mode" class="form-select">
                                <option value="UPI">UPI / QR</option>
                                <option value="Cash">Cash</option>
                            </select>
                        </div>
                        <div class="col-md-4 mb-3">
                            <label class="form-label">Payment Status</label>
                            <select name="payment_status" class="form-select">
                                <option value="Paid">Paid</option>
                                <option value="Pending">Pending</option>
                            </select>
                        </div>
                    </div>
                    <button type="submit" class="btn btn-primary w-100">Save Consultation & Complete Queue Token</button>
                </form>
            </div>
        </div>
    </div>
    <script>
        const previousRxData = {last_rx_json};
        const patientMedHistory = {rep_history_json};
        const patientSaltHistory = {salt_history_json};
        const knownSalts = {known_salts_json};

        function normalizeMed(str) {{
            return (str || '')
                .toLowerCase()
                .replace(/\b(tab|cap|syp|inj|drop|drops|gel|cream|oint|ointment)\.?\s*/g, '')
                .replace(/[^a-z0-9\s]+/g, ' ')
                .replace(/\s+/g, ' ')
                .trim();
        }}

        function findKnownSalt(medStr) {{
            const norm = normalizeMed(medStr);
            if (!norm) return '';
            for (const [k, saltVal] of Object.entries(knownSalts)) {{
                if (norm.includes(k) || k.includes(norm)) {{
                    return saltVal;
                }}
            }}
            return '';
        }}

        function checkMedRepetition(inputEl) {{
            const alertBox = document.getElementById('medRepeatAlert');
            const rowEl = inputEl.closest('.rx-row');
            const saltPreviewEl = rowEl ? rowEl.querySelector('.salt-preview') : null;

            const norm = normalizeMed(inputEl.value);
            const detectedSalt = findKnownSalt(inputEl.value);

            if (saltPreviewEl) {{
                saltPreviewEl.innerHTML = detectedSalt
                    ? `Salt: <strong>${{detectedSalt}}</strong>`
                    : (norm.length >= 3 ? 'Salt: <em>Click "Find Salt" or auto-resolved on save</em>' : '');
            }}

            if (!norm || norm.length < 3) {{
                alertBox.style.display = "none";
                return;
            }}

            let totalPtCount = 0;
            let datesFound = [];
            let matchedLabel = inputEl.value.trim();

            for (const [key, info] of Object.entries(patientMedHistory)) {{
                if (key.includes(norm) || norm.includes(key)) {{
                    totalPtCount += info.count;
                    matchedLabel = info.display;
                    if (info.dates) datesFound = datesFound.concat(info.dates);
                }}
            }}

            let saltRepeatCount = 0;
            let saltBrands = [];
            if (detectedSalt) {{
                const saltNorm = detectedSalt.toLowerCase();
                for (const [sKey, sInfo] of Object.entries(patientSaltHistory)) {{
                    if (sKey.includes(saltNorm) || saltNorm.includes(sKey)) {{
                        saltRepeatCount += sInfo.count;
                        if (sInfo.brands) saltBrands = saltBrands.concat(sInfo.brands);
                    }}
                }}
            }}

            const messages = [];
            if (totalPtCount > 0) {{
                const uniqueDates = [...new Set(datesFound)].join(', ');
                messages.push(`<strong>${{matchedLabel}}</strong> brand given <strong>${{totalPtCount}} time(s)</strong> (Dates: ${{uniqueDates || 'on file'}})`);
            }}
            if (saltRepeatCount > 0) {{
                const uniqueBrands = [...new Set(saltBrands)].join(', ');
                messages.push(`Salt <strong>${{detectedSalt}}</strong> already given <strong>${{saltRepeatCount}} time(s)</strong> (Brands: ${{uniqueBrands || 'prior visit'}})`);
            }}

            if (messages.length > 0) {{
                alertBox.innerHTML = '⚠️ ' + messages.join(' &nbsp;|&nbsp; ');
                alertBox.style.display = "block";
            }} else {{
                alertBox.style.display = "none";
            }}
        }}

        async function lookupSaltForRow(btnEl) {{
            const rowEl = btnEl.closest('.rx-row');
            const inputEl = rowEl ? rowEl.querySelector('.med-name-input') : null;
            const saltPreviewEl = rowEl ? rowEl.querySelector('.salt-preview') : null;
            if (!inputEl) return;

            const medVal = inputEl.value.trim();
            if (!medVal) return;

            const known = findKnownSalt(medVal);
            if (known) {{
                if (saltPreviewEl) saltPreviewEl.innerHTML = `Salt: <strong>${{known}}</strong>`;
                checkMedRepetition(inputEl);
                return;
            }}

            if (saltPreviewEl) saltPreviewEl.innerHTML = 'Salt: <em>Looking up...</em>';
            try {{
                const resp = await fetch('/api/find-salt', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ med_name: medVal }})
                }});
                const resJson = await resp.json();
                const foundSalt = (resJson && resJson.salt) ? resJson.salt : '';
                if (foundSalt) {{
                    knownSalts[normalizeMed(medVal)] = foundSalt;
                    if (saltPreviewEl) saltPreviewEl.innerHTML = `Salt: <strong>${{foundSalt}}</strong>`;
                }} else {{
                    if (saltPreviewEl) saltPreviewEl.innerHTML = 'Salt: <em>Not found — check spelling or Gemini key</em>';
                }}
                checkMedRepetition(inputEl);
            }} catch (e) {{
                if (saltPreviewEl) saltPreviewEl.innerHTML = 'Salt: <em>Lookup failed</em>';
            }}
        }}

        function repeatLastRx() {{
            if (!previousRxData || !previousRxData.length) return;
            const container = document.getElementById('rxContainer');
            const templateRow = container.querySelector('.rx-row').cloneNode(true);
            container.innerHTML = '';
            previousRxData.forEach(item => {{
                const row = templateRow.cloneNode(true);
                const nameInp = row.querySelector('input[name="med_name[]"]');
                nameInp.value = item.name;
                row.querySelector('select[name="med_dose[]"]').value = item.dose;
                row.querySelector('select[name="med_timing[]"]').value = item.timing;
                row.querySelector('input[name="med_duration[]"]').value = item.dur;
                container.appendChild(row);
                checkMedRepetition(nameInp);
            }});
        }}
        function addMedRow() {{
            const container = document.getElementById('rxContainer');
            const firstRow = container.querySelector('.rx-row');
            const clone = firstRow.cloneNode(true);
            clone.querySelectorAll('input').forEach(inp => {{
                inp.value = inp.name === 'med_duration[]' ? '5 Days' : '';
            }});
            const sp = clone.querySelector('.salt-preview');
            if (sp) sp.innerHTML = '';
            container.appendChild(clone);
        }}
        function addFileRow() {{
            const container = document.getElementById('fileRowsContainer');
            const firstRow = container.querySelector('.file-upload-row');
            const clone = firstRow.cloneNode(true);
            clone.querySelector('input[type="file"]').value = '';
            container.appendChild(clone);
        }}
    </script>
    """
    return render_page(body)


@app.errorhandler(500)
def handle_500_error(err):
    err_str = str(getattr(err, "original_exception", err))
    if "JWT" in err_str or "expired" in err_str.lower() or "401" in err_str:
        session.clear()
        return redirect(url_for('login'))
    return render_page(f"""
        <div class="alert alert-danger shadow-sm">
            <h5 class="fw-bold">⚠️ Temporary Server Error</h5>
            <p class="mb-2">{err_str}</p>
            <a href="/logout" class="btn btn-sm btn-primary">Refresh Session & Log In</a>
        </div>
    """), 500


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)