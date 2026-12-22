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
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

KEY_FILE = ".gemini_key.txt"
AYUPULSE_BASE_URL = "https://ayupulse-h34b.onrender.com"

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
    base = re.sub(r'[^a-z0-9]+', '-', (clinic_name or 'clinic').lower()).strip('-') or 'clinic'
    suffix = hashlib.sha256(str(user_id).encode('utf-8')).hexdigest()[:6]
    return f"{base[:28]}-{suffix}"


def resolve_clinic_by_slug(clinic_slug):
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
    s = re.sub(r'\b(tab|cap|syp|inj|drop|drops|gel|cream|oint|ointment)\.?\s*', '', str(med_label or '').lower())
    s = re.sub(r'[^a-z0-9\s]+', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def resolve_medicine_salt(med_name):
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
            headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
            payload = {
                "contents": [{
                    "parts": [{
                        "text": (
                            f"What is the active generic salt / composition of the medicine '{med_name}'? "
                            "Reply ONLY with the salt name(s) separated by ' + ' (for example: 'Paracetamol' or 'Pantoprazole + Domperidone'). "
                            "Do not include sentences, brand explanations, or extra text."
                        )
                    }]
                }]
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
    patient_med_history = {}
    patient_salt_history = {}
    for v in (patient_visits or []):
        v_date = str(v.get('visit_date') or v.get('created_at') or '')[:10]
        seen_med_in_visit = set()
        seen_salt_in_visit = set()
        for item in extract_rx_entries_from_notes(v.get('notes') or ''):
            key = normalize_med_key(item["name"])
            if key:
                entry = patient_med_history.setdefault(key, {"display": item["name"], "salt": item.get("salt") or "", "count": 0, "dates": []})
                entry["count"] += 1
                if v_date and v_date not in seen_med_in_visit:
                    entry["dates"].append(v_date)
                    seen_med_in_visit.add(v_date)
            salt_str = (item.get("salt") or "").strip()
            if salt_str:
                s_key = salt_str.lower()
                s_entry = patient_salt_history.setdefault(s_key, {"salt": salt_str, "count": 0, "brands": [], "dates": []})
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
                c_entry = clinic_med_counts.setdefault(key, {"display": item["name"], "count": 0})
                c_entry["count"] += 1
            salt_str = (item.get("salt") or "").strip()
            if salt_str:
                s_key = salt_str.lower()
                cs_entry = clinic_salt_counts.setdefault(s_key, {"salt": salt_str, "count": 0})
                cs_entry["count"] += 1

    crocin_patient = {"count": 0, "dates": [], "display": "Crocin"}
    for key, val in patient_med_history.items():
        if "crocin" in key:
            crocin_patient["count"] += val["count"]
            crocin_patient["dates"].extend(val["dates"])
            crocin_patient["display"] = val["display"]

    crocin_clinic_count = sum(val["count"] for key, val in clinic_med_counts.items() if "crocin" in key)
    paracetamol_patient_count = 0
    paracetamol_patient_brands = []
    for s_key, s_val in patient_salt_history.items():
        if "paracetamol" in s_key:
            paracetamol_patient_count += s_val["count"]
            paracetamol_patient_brands.extend(s_val["brands"])
    paracetamol_clinic_count = sum(val["count"] for s_key, val in clinic_salt_counts.items() if "paracetamol" in s_key)
    top_clinic_meds = sorted(clinic_med_counts.values(), key=lambda x: x["count"], reverse=True)[:6]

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
    raw = f"{patient_id}:{phone}".encode("utf-8")
    return hmac.new(app.secret_key.encode("utf-8"), raw, hashlib.sha256).hexdigest()[:16]


def format_whatsapp_phone(phone):
    digits = "".join(filter(str.isdigit, str(phone or "")))
    return f"91{digits}" if len(digits) == 10 else digits


def compress_image_for_ocr(file_bytes, mime_type):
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


def build_report_abnormal_tag(report_label, ai_diag):
    clean_diag = (ai_diag or "Reviewed").strip()
    if "ABNORMAL" in clean_diag.upper():
        detail = re.sub(r'^ABNORMAL\s*:\s*', '', clean_diag, flags=re.IGNORECASE).strip()
        return f"ABNORMAL [{report_label}]: {detail}"
    return f"NORMAL [{report_label}]: {clean_diag}"


def render_diagnosis_badges(raw_diag):
    if not raw_diag:
        return ""
    badges = ""
    for part in str(raw_diag).split('|'):
        p_clean = part.strip()
        if not p_clean:
            continue
        upper_p = p_clean.upper()
        if 'ABNORMAL' in upper_p:
            badges += f'<span class="badge bg-danger text-white me-1 mb-1">⚠️ {p_clean}</span>'
        elif upper_p.startswith('NORMAL ['):
            badges += f'<span class="badge bg-success-subtle text-success border border-success me-1 mb-1">✅ {p_clean}</span>'
        else:
            badges += f'<span class="badge bg-info text-dark me-1 mb-1">{p_clean}</span>'
    return badges


def render_visit_notes_with_report_alerts(notes_text):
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
                if "ABNORMAL" in line_s.upper():
                    clean_ab = re.sub(r'^[•\-\*\s]*(?:⚠️\s*)?ABNORMAL\s*:\s*', '', line_s, flags=re.IGNORECASE).strip()
                    if clean_ab and "AI Preliminary Image Observation" not in clean_ab:
                        abnormal_lines.append(clean_ab)
                    formatted_lines.append(f'<div class="text-danger fw-semibold">{line}</div>')
                else:
                    formatted_lines.append(f'<div>{line}</div>')
            if abnormal_lines:
                ab_summary = "; ".join(abnormal_lines[:4])
                status_banner = f'<div class="alert alert-danger py-1 px-2 mb-2 small fw-semibold">⚠️ Abnormal Finding ({report_title}): {ab_summary}</div>'
                border_cls, header_cls = "border-danger", "bg-danger-subtle text-danger"
            else:
                status_banner = f'<div class="alert alert-success py-1 px-2 mb-2 small fw-semibold">✅ No Abnormal Values Flagged ({report_title})</div>'
                border_cls, header_cls = "border-success-subtle", "bg-light text-dark"
            body_html = "".join(formatted_lines)
            html_parts.append(
                f'<div class="card {border_cls} mb-2"><div class="card-header {header_cls} py-1 px-3 fw-bold small">📄 {report_title}</div>'
                f'<div class="card-body py-2 px-3 small">{status_banner}<div>{body_html}</div></div></div>'
            )
        else:
            html_parts.append(f'<p class="mt-2 mb-2" style="white-space: pre-line;">{blk_s}</p>')
    return "".join(html_parts)


def _call_gemini_multimodal(parts, timeout=90):
    api_key = get_active_gemini_key()
    if not api_key:
        return None, "AI API Key not configured."
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    payload = {"contents": [{"parts": parts}]}
    errors = []
    for model_name in ["gemini-3.8-flash", "gemini-3.5-flash-lite"]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=timeout)
            result = response.json()
            if "candidates" in result:
                return result["candidates"][0]["content"]["parts"][0]["text"], None
            errors.append(f"{model_name}: {result.get('error', {}).get('message', str(result))}")
        except Exception as e:
            errors.append(f"{model_name}: {str(e)}")
            time.sleep(1)
    return None, " | ".join(errors)


def extract_medical_file_with_ai(file_bytes, mime_type, document_type="Prescription"):
    if not get_active_gemini_key():
        return "AI API Key not configured.", "OCR skipped. Please verify GEMINI_API_KEY in server environment."
    file_bytes, mime_type = compress_image_for_ocr(file_bytes, mime_type)
    is_imaging_scan = document_type in {"X-Ray", "Ultrasound", "MRI"}
    prompt_text = (
        f"You are assisting a physician reviewing a {document_type} image or report. "
        "Extract visible anatomical observations, printed film labels, measurements, or report text strictly in two sections:\n"
        "DIAGNOSIS: [If abnormal findings exist, write 'ABNORMAL: <key finding> | <scan region/impression>', otherwise write '<scan region/impression>']\n"
        "NOTES: [Detailed visual observations, measurements (prefix abnormal findings with '⚠️ ABNORMAL:'), and printed text clearly]"
        if is_imaging_scan else
        f"Extract the medical details from this {document_type} strictly in two sections:\n"
        "DIAGNOSIS: [If any lab value or finding is out of reference range/abnormal, start with 'ABNORMAL: <abnormal items> | ' followed by conditions/tests separated by commas; otherwise list conditions/tests separated by commas]\n"
        "NOTES: [All medications (include generic salt in brackets if visible), dosages, lab values (prefix out-of-range values with '⚠️ ABNORMAL:'), and doctor instructions clearly]"
    )
    parts = [
        {"text": prompt_text},
        {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(file_bytes).decode('utf-8')}}
    ]
    text, err = _call_gemini_multimodal(parts, timeout=90)
    if text:
        diagnosis, notes = "AI Extracted Report", text
        if "DIAGNOSIS:" in text and "NOTES:" in text:
            seg = text.split("NOTES:", 1)
            diag_part = seg[0].replace("DIAGNOSIS:", "").strip()
            if diag_part:
                clean_items = [re.sub(r'^[\*\-\•\#\s]+', '', line).replace('**', '').replace('*', '').strip() for line in diag_part.splitlines() if line.strip()]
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
    xray_items = [item for item in processed_files if item[4] == "X-Ray"]
    report_items = [item for item in processed_files if item[4] != "X-Ray"]
    if not xray_items or not report_items or not get_active_gemini_key():
        return None, None
    parts = [{
        "text": (
            "You are assisting a consulting physician. The patient brought BOTH X-Ray image(s) and Lab/Radiology Report file(s).\n"
            "Respond strictly in two sections:\n"
            "DIAGNOSIS: [If abnormal or mismatch exists, start with 'ABNORMAL: <key finding> | <region/comparison>', otherwise '<region> — Lab & AI Review']\n"
            "NOTES:\n1. LAB DOCTOR'S FINDING:\n2. AI VISUAL OBSERVATION:\n3. COMPARISON & ALIGNMENT CHECK:\n4. CLINICAL NOTE: Assistive screening summary only."
        )
    }]
    for idx, orig_name, f_bytes, f_mime, f_doc_type in xray_items + report_items:
        parts.append({"text": f"[Attached {f_doc_type} #{idx}: {orig_name}]"})
        parts.append({"inline_data": {"mime_type": f_mime, "data": base64.b64encode(f_bytes).decode("utf-8")}})
    text, _ = _call_gemini_multimodal(parts, timeout=90)
    if not text:
        return None, None
    diagnosis, notes = "X-Ray & Lab Report Comparison", text
    if "DIAGNOSIS:" in text and "NOTES:" in text:
        seg = text.split("NOTES:", 1)
        diag_part = seg[0].replace("DIAGNOSIS:", "").strip()
        if diag_part:
            clean_diag = ", ".join([re.sub(r'^[\*\-\•\#\s]+', '', line).replace('**', '').replace('*', '').strip() for line in diag_part.splitlines() if line.strip()])
            if clean_diag:
                diagnosis = clean_diag[:97] + "..." if len(clean_diag) > 100 else clean_diag
        notes = seg[1].strip()
    return diagnosis, f"--- X-Ray + Report Side-by-Side AI Comparison ---\n{clean_markdown_for_chart(notes)}"


def render_attachments_gallery(prescriptions_list, max_height="140px", show_large_link=False):
    if not prescriptions_list:
        return ""
    cards = ""
    for idx, rx in enumerate(prescriptions_list, 1):
        rx_url = rx.get('prescription_url', '')
        doc_type = rx.get('document_type', 'Report')
        if rx_url.lower().endswith('.pdf'):
            preview = f'<a href="{rx_url}" target="_blank" class="btn btn-sm btn-outline-secondary d-block">📄 Open PDF #{idx}</a>'
        else:
            preview = f'<a href="{rx_url}" target="_blank"><img src="{rx_url}" alt="{doc_type}" class="img-thumbnail" style="max-height: {max_height}; object-fit: contain;"></a>'
        link_label = "🔍 Open High-Res" if show_large_link else "🔍 View Full"
        cards += (
            f'<div class="border rounded p-2 bg-light text-center" style="min-width: 150px;">'
            f'<span class="badge bg-secondary mb-1 d-block">{doc_type} (#{idx})</span><div>{preview}</div>'
            f'<div class="mt-1"><a href="{rx_url}" target="_blank" class="text-decoration-none small">{link_label}</a></div></div>'
        )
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
    if 'user' in session and 'user_id' in session:
        revenue_nav = '<a href="/revenue" class="btn btn-outline-light btn-sm me-2">💰 Revenue Reports</a>' if role_mode == 'doctor' else ''
        account_nav = '<a href="/account" class="btn btn-outline-light btn-sm me-2">⚙️ Account</a>' if role_mode == 'doctor' else ''
        mode_badge = '<span class="badge bg-warning text-dark me-2">🖥️ Reception Mode</span>' if role_mode == 'reception' else '<span class="badge bg-light text-primary me-2">🩺 Doctor Mode</span>'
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
            .standee-6x4 {{ width: 6in; height: 4in; max-width: 100%; margin: 0 auto; box-sizing: border-box; background: #fff; border: 2px solid #0d6efd; border-radius: 12px; padding: 0.25in; display: flex; flex-direction: column; justify-content: space-between; align-items: center; text-align: center; }}
            @media print {{
                @page {{ size: 6in 4in; margin: 0; }}
                body * {{ visibility: hidden; }}
                #standeePrintArea, #standeePrintArea * {{ visibility: visible; }}
                #standeePrintArea {{ position: fixed; left: 0; top: 0; width: 6in; height: 4in; margin: 0; padding: 0; }}
                .no-print {{ display: none !important; }}
            }}
        </style>
    </head>
    <body class="bg-light">
        <nav class="navbar navbar-dark bg-primary shadow-sm mb-4 no-print">
            <div class="container">
                <a class="navbar-brand fw-bold" href="/">🏥 {clinic_brand}</a>
                <div class="d-flex align-items-center flex-wrap gap-1">{nav_links}</div>
            </div>
        </nav>
        <div class="container mb-5">{body_content}</div>
    </body>
    </html>
    """
    return render_template_string(html, **kwargs)


def render_landing_page():
    return """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>ClinicDesk — Smart OPD, Queue, AI Scans & Digital Rx SaaS</title>
        <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css" rel="stylesheet">
        <style>
            .hero-grad { background: linear-gradient(135deg, #0d6efd 0%, #0a49b8 100%); }
            .feat-card { border: 0; border-radius: 14px; transition: transform .15s ease; }
            .feat-card:hover { transform: translateY(-3px); }
        </style>
    </head>
    <body class="bg-light">
        <nav class="navbar navbar-expand-lg navbar-dark bg-primary shadow-sm">
            <div class="container">
                <a class="navbar-brand fw-bold" href="/">🏥 ClinicDesk</a>
                <div class="d-flex gap-2">
                    <a href="/login" class="btn btn-outline-light btn-sm">Doctor Login</a>
                    <a href="/signup" class="btn btn-light btn-sm text-primary fw-semibold">Register New Clinic</a>
                </div>
            </div>
        </nav>
        <section class="hero-grad text-white py-5">
            <div class="container py-3">
                <div class="row align-items-center g-4">
                    <div class="col-lg-8">
                        <span class="badge bg-light text-primary mb-3 px-3 py-2 fw-semibold">Built for Indian Clinics, Polyclinics & Solo Doctors</span>
                        <h1 class="display-5 fw-bold mb-3">Run Your OPD Queue, AI Reports & Digital Rx in One Place</h1>
                        <p class="lead opacity-90 mb-4">
                            ClinicDesk turns busy waiting rooms into a smooth digital workflow—QR self check-in, live token tracking,
                            Gemini AI lab/X-Ray extraction, salt-level repetition alerts, and PIN-protected reception mode.
                        </p>
                        <div class="d-flex flex-wrap gap-3">
                            <a href="/signup" class="btn btn-light btn-lg text-primary fw-bold px-4">Register New Clinic</a>
                            <a href="/login" class="btn btn-outline-light btn-lg px-4">Doctor Login</a>
                        </div>
                    </div>
                    <div class="col-lg-4">
                        <div class="card border-0 shadow-lg rounded-4 text-dark p-4">
                            <h5 class="fw-bold text-primary mb-3">What Your Clinic Gets</h5>
                            <ul class="list-unstyled small mb-0 vstack gap-2">
                                <li>✅ <strong>6"×4" QR Standee</strong> for instant patient tokens</li>
                                <li>✅ <strong>AI OCR & Abnormal Alerts</strong> per uploaded report</li>
                                <li>✅ <strong>X-Ray + Report Check</strong> side-by-side review</li>
                                <li>✅ <strong>Rx & Salt Tracker</strong> (duplicate salt warnings)</li>
                                <li>✅ <strong>Doctor PIN Lock</strong> to hide revenue at reception</li>
                            </ul>
                        </div>
                    </div>
                </div>
            </div>
        </section>
        <section class="py-5">
            <div class="container">
                <div class="row g-4">
                    <div class="col-md-4"><div class="card feat-card shadow-sm h-100 p-4"><h5 class="fw-bold text-primary">📱 QR Check-In & Live Queue</h5><p class="text-muted small mb-0">Patients scan your printable 6"×4" standee to join today's queue and track live updates.</p></div></div>
                    <div class="col-md-4"><div class="card feat-card shadow-sm h-100 p-4"><h5 class="fw-bold text-primary">🤖 AI Scan & Lab Extraction</h5><p class="text-muted small mb-0">Upload PDFs, labs, X-Rays, Ultrasounds, or MRIs—each report flags abnormal values separately.</p></div></div>
                    <div class="col-md-4"><div class="card feat-card shadow-sm h-100 p-4"><h5 class="fw-bold text-primary">💊 Smart Rx & Salt Safety</h5><p class="text-muted small mb-0">1-click digital prescriptions, repeat-last-Rx support, salt lookup, and repetition alerts.</p></div></div>
                    <div class="col-md-4"><div class="card feat-card shadow-sm h-100 p-4"><h5 class="fw-bold text-primary">❤️ AyuPulse Pre-Visit Inbox</h5><p class="text-muted small mb-0">Share a WhatsApp pre-visit link so triage summaries land in your clinic inbox before consultation.</p></div></div>
                    <div class="col-md-4"><div class="card feat-card shadow-sm h-100 p-4"><h5 class="fw-bold text-primary">🔒 Doctor & Reception Modes</h5><p class="text-muted small mb-0">Front-desk staff manage check-ins and UPI/Cash fees while revenue ledgers stay PIN-locked.</p></div></div>
                    <div class="col-md-4"><div class="card feat-card shadow-sm h-100 p-4"><h5 class="fw-bold text-primary">🇮🇳 ABHA & Second-Opinion Links</h5><p class="text-muted small mb-0">Store ABHA Health IDs, print clean PDF summaries, and share read-only links via WhatsApp.</p></div></div>
                </div>
            </div>
        </section>
    </body>
    </html>
    """ @app.route('/api/checkin/status/<clinic_slug>/<int:appt_id>')
def api_checkin_status(clinic_slug, appt_id):
    clinic = resolve_clinic_by_slug(clinic_slug)
    if not clinic:
        return jsonify({"ok": False}), 404
    clinic_uid = str(clinic.get('user_id'))
    today_str = str(date.today())
    try:
        today_appts = (
            supabase.table('appointments').select('id, status, created_at')
            .eq('user_id', clinic_uid).eq('appointment_date', today_str)
            .order('created_at').order('id').execute()
        ).data or []
        my_idx = next((idx for idx, a in enumerate(today_appts) if a.get('id') == appt_id), None)
        if my_idx is None:
            return jsonify({"ok": False}), 404
        waiting_ahead = sum(1 for idx, a in enumerate(today_appts) if idx < my_idx and a.get('status') in ('Waiting', 'In Consultation'))
        return jsonify({"ok": True, "token": my_idx + 1, "status": today_appts[my_idx].get('status', 'Waiting'), "waiting_ahead": waiting_ahead})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/checkin/<clinic_slug>', methods=['GET', 'POST'])
def public_qr_checkin(clinic_slug):
    clinic = resolve_clinic_by_slug(clinic_slug)
    if not clinic:
        return "Invalid or inactive clinic QR check-in link.", 404
    clinic_uid = str(clinic.get('user_id'))
    clinic_name = clinic.get('clinic_name') or 'ClinicDesk'
    doctor_name = clinic.get('doctor_name') or 'Doctor'
    today_str = str(date.today())
    error = None
    assigned_token = assigned_appt_id = None
    waiting_ahead = 0
    patient_name = patient_phone = ""
    if request.method == 'POST':
        patient_name = (request.form.get('name') or '').strip()
        digits_phone = "".join(filter(str.isdigit, (request.form.get('phone') or '').strip()))
        age_raw = (request.form.get('age') or '').strip()
        gender = (request.form.get('gender') or 'Other').strip()
        if not patient_name or len(digits_phone) < 10:
            error = "Please enter your full name and a valid 10-digit mobile number."
        else:
            clean_phone = digits_phone[-10:]
            try:
                existing_p = supabase.table('patients').select('*').eq('user_id', clinic_uid).eq('phone', clean_phone).limit(1).execute()
                if existing_p.data:
                    patient_id = existing_p.data[0]['id']
                    patient_name = existing_p.data[0].get('name') or patient_name
                else:
                    ins_p = supabase.table('patients').insert({
                        "user_id": clinic_uid, "name": patient_name, "phone": clean_phone,
                        "age": int(age_raw) if age_raw.isdigit() else None,
                        "gender": gender if gender in ("Male", "Female", "Other") else "Other",
                    }).execute()
                    patient_id = ins_p.data[0]['id']
                today_appts = (
                    supabase.table('appointments').select('id, patient_id, status, created_at')
                    .eq('user_id', clinic_uid).eq('appointment_date', today_str)
                    .order('created_at').order('id').execute()
                ).data or []
                existing_idx = next((idx for idx, a in enumerate(today_appts) if a.get('patient_id') == patient_id and a.get('status') in ('Waiting', 'In Consultation')), None)
                if existing_idx is not None:
                    assigned_token = existing_idx + 1
                    assigned_appt_id = today_appts[existing_idx].get('id')
                    waiting_ahead = sum(1 for idx, a in enumerate(today_appts) if idx < existing_idx and a.get('status') in ('Waiting', 'In Consultation'))
                else:
                    ins_appt = supabase.table('appointments').insert({
                        "user_id": clinic_uid, "patient_id": patient_id,
                        "appointment_date": today_str, "time_slot": "QR Check-In", "status": "Waiting",
                    }).execute()
                    assigned_appt_id = ins_appt.data[0]['id'] if ins_appt.data else None
                    assigned_token = len(today_appts) + 1
                    waiting_ahead = sum(1 for a in today_appts if a.get('status') in ('Waiting', 'In Consultation'))
                patient_phone = clean_phone
            except Exception as e:
                error = f"Could not complete check-in: {str(e)}"
    current_waiting_count = 0
    try:
        q_rows = supabase.table('appointments').select('id, status').eq('user_id', clinic_uid).eq('appointment_date', today_str).execute().data or []
        current_waiting_count = sum(1 for r in q_rows if r.get('status') == 'Waiting')
    except Exception:
        pass
    if assigned_token is not None:
        ahead_badge_html = '<span id="aheadBadge" class="badge bg-success fs-6">🎉 You are Next! (0 Patients Ahead)</span>' if waiting_ahead == 0 else f'<span id="aheadBadge" class="badge bg-dark fs-6">Patients Waiting Ahead: {waiting_ahead}</span>'
        status_block = f"""
        <div class="alert alert-success text-center p-4 rounded-3">
            <h1 class="display-3 fw-bold text-success mb-2">Token #{assigned_token}</h1>
            <p class="mb-1"><strong>Patient:</strong> {patient_name} ({patient_phone})</p>
            <p class="mb-2"><strong>Clinic:</strong> {clinic_name} — {doctor_name}</p>
            {ahead_badge_html}
        </div>
        <a href="/checkin/{clinic_slug}" class="btn btn-outline-primary w-100 mt-2">Register Another Family Member</a>
        """
    else:
        status_block = f"""
        {f'<div class="alert alert-danger">{error}</div>' if error else ''}
        <form method="POST">
            <div class="mb-3"><label class="form-label fw-semibold">Patient Full Name *</label><input type="text" name="name" value="{patient_name}" class="form-control form-control-lg" required></div>
            <div class="mb-3"><label class="form-label fw-semibold">Mobile Number (10 Digits) *</label><input type="tel" name="phone" value="{patient_phone}" class="form-control form-control-lg" required></div>
            <div class="row">
                <div class="col-6 mb-3"><label class="form-label">Age</label><input type="number" name="age" class="form-control"></div>
                <div class="col-6 mb-3"><label class="form-label">Gender</label><select name="gender" class="form-select"><option value="Male">Male</option><option value="Female">Female</option><option value="Other">Other</option></select></div>
            </div>
            <button type="submit" class="btn btn-primary btn-lg w-100 fw-semibold">🎫 Join Queue & Get Token</button>
        </form>
        """
    return f"<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width, initial-scale=1'><link href='https://cdn.jsdelivr.net/npm/bootstrap@5.3.0/dist/css/bootstrap.min.css' rel='stylesheet'></head><body class='bg-light'><div class='container py-4' style='max-width:480px;'><div class='card shadow-sm border-0 p-4 rounded-4'><div class='text-center mb-3'><h4 class='fw-bold text-primary mb-1'>{clinic_name}</h4><div class='small text-muted'>Dr. {doctor_name} • Waiting: <strong>{current_waiting_count}</strong></div></div>{status_block}</div></div></body></html>"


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
        visits_data = db.table('visits').select('id, consultation_fee, payment_status').eq('user_id', uid).execute().data or []
        total_visits = len(visits_data)
        total_revenue = sum(float(v.get('consultation_fee') or 0) for v in visits_data if v.get('payment_status') == 'Paid')
    except Exception:
        total_visits = total_revenue = 0

    today_str = str(date.today())
    try:
        today_rows = (
            db.table('appointments').select('id, status, patient_id, created_at, patients(id, name, phone)')
            .eq('user_id', uid).eq('appointment_date', today_str).order('created_at').order('id').execute()
        ).data or []
        today_appts = len(today_rows)
        waiting_now = sum(1 for r in today_rows if r.get('status') == 'Waiting')
    except Exception:
        today_rows = []
        today_appts = waiting_now = 0

    recent_patients, seen_pids = [], set()
    for row in today_rows:
        if row.get('status') in ('Waiting', 'In Consultation'):
            p_info = row.get('patients') or {}
            pid = p_info.get('id') or row.get('patient_id')
            if pid and pid not in seen_pids and p_info.get('name'):
                seen_pids.add(pid)
                recent_patients.append({'id': pid, 'name': p_info.get('name'), 'phone': p_info.get('phone') or ''})
        if len(recent_patients) >= 5:
            break

    ayupulse_triage_link = f"{AYUPULSE_BASE_URL}/?clinic={urllib.parse.quote(clinic_name)}&clinic_uid={urllib.parse.quote(uid)}"
    wa_triage_share = f"https://wa.me/?text={urllib.parse.quote(f'Please complete your AyuPulse Pre-Visit Check for {clinic_name}: {ayupulse_triage_link}')}"
    recent_rows = "".join(
        f"<tr><td>{p['name']}</td><td>{p['phone']}</td><td class='text-end'><a href='/visit/new/{p['id']}' class='btn btn-sm btn-success me-1'>🩺 Consult</a><a href='/patient/{p['id']}' class='btn btn-sm btn-outline-primary'>Profile</a></td></tr>"
        for p in recent_patients
    ) or '<tr><td colspan="3" class="text-center text-muted py-3">No pending patients in today\'s list.</td></tr>'

    if role_mode == 'doctor':
        mode_switcher_card = '<div class="card shadow-sm border-primary mb-4 no-print"><div class="card-body py-3 d-flex justify-content-between align-items-center flex-wrap gap-2"><span class="badge bg-primary">🩺 Doctor Mode Active</span><form method="POST" action="/switch-mode" class="m-0"><input type="hidden" name="target_mode" value="reception"><button type="submit" class="btn btn-sm btn-warning fw-semibold">🖥️ Switch to Reception Mode</button></form></div></div>'
        revenue_stat_card = f'<div class="col-md-3"><div class="card shadow-sm border-0 bg-dark text-white p-3"><div class="card-body"><h6>Collected Revenue</h6><h2 class="display-5 fw-bold mb-0">₹{total_revenue:,.0f}</h2></div></div></div>'
        revenue_quick_btn = '<a href="/revenue" class="btn btn-outline-dark">💰 View Financial Reports</a>'
        qr_standee_section = qr_script = ""
    else:
        mode_switcher_card = '<div class="card shadow-sm border-warning bg-warning-subtle mb-4 no-print"><div class="card-body py-3 d-flex justify-content-between align-items-center flex-wrap gap-2"><span class="badge bg-warning text-dark">🖥️ Reception Mode Active</span><form method="POST" action="/switch-mode" class="d-flex gap-2 m-0"><input type="hidden" name="target_mode" value="doctor"><input type="password" name="doctor_pin" maxlength="4" class="form-control form-control-sm" style="width:120px;" placeholder="Doctor PIN" required><button type="submit" class="btn btn-sm btn-primary fw-semibold">🔓 Unlock Doctor Mode</button></form></div></div>'
        revenue_stat_card = '<div class="col-md-3"><div class="card shadow-sm border-0 bg-secondary text-white p-3"><div class="card-body"><h6>Revenue Ledger</h6><h2 class="display-5 fw-bold mb-0">🔒 Hidden</h2></div></div></div>'
        revenue_quick_btn = ""
        qr_standee_section = f'<div class="col-md-4"><div class="card shadow-sm p-4 h-100 text-center"><h5 class="text-primary">📱 Check-In QR</h5><div id="clinicQrBox" class="d-flex justify-content-center my-2"></div><a href="/checkin/{clinic_slug}" target="_blank" class="btn btn-sm btn-primary">Open Check-In</a></div></div>'
        qr_script = f'new QRCode(document.getElementById("clinicQrBox"), {{ text: "{qr_checkin_url}", width: 130, height: 130 }});'

    alert_banner = (
        '<div class="alert alert-danger py-2">❌ Incorrect Doctor PIN.</div>' if pin_error == '1' else
        '<div class="alert alert-success py-2">✅ Doctor PIN updated!</div>' if pin_saved == '1' else
        '<div class="alert alert-success py-2">✅ Patient added to Queue!</div>' if queued_ok == '1' else ""
    )

    body = f"""
    <h2 class="fw-bold text-primary">🏥 {clinic_name} — Workspace Dashboard</h2>
    <p class="text-muted">Welcome, <strong>{doctor_name}</strong> | Today ({today_str}) • Waiting: <strong>{waiting_now}</strong></p>
    {alert_banner}{mode_switcher_card}
    <div class="row g-4 mb-4">
        <div class="col-md-3"><div class="card shadow-sm border-0 bg-primary text-white p-3"><div class="card-body"><h6>Total Patients</h6><h2 class="display-5 fw-bold mb-0">{total_patients}</h2></div></div></div>
        <div class="col-md-3"><div class="card shadow-sm border-0 bg-success text-white p-3"><div class="card-body"><h6>Waiting Now</h6><h2 class="display-5 fw-bold mb-0">{waiting_now}</h2><small>Total today: {today_appts}</small></div></div></div>
        <div class="col-md-3"><div class="card shadow-sm border-0 bg-info text-white p-3"><div class="card-body"><h6>Consultations</h6><h2 class="display-5 fw-bold mb-0">{total_visits}</h2></div></div></div>
        {revenue_stat_card}
    </div>
    <div class="row g-4">
        <div class="col-md-4"><div class="card shadow-sm p-4 h-100"><h5 class="text-primary mb-3">⚡ Quick Actions</h5><div class="d-grid gap-2"><a href="/appointments" class="btn btn-outline-primary">📅 Queue ({waiting_now})</a>{revenue_quick_btn}<a href="/register" class="btn btn-primary">➕ Register Patient</a><a href="{wa_triage_share}" target="_blank" class="btn btn-sm btn-success">📲 WhatsApp Triage Link</a></div></div></div>
        {qr_standee_section}
        <div class="col-md-4"><div class="card shadow-sm h-100"><div class="card-header bg-white py-3"><h5 class="mb-0 text-primary">Today's Pending Patients</h5></div><table class="table table-hover mb-0 align-middle"><tbody>{recent_rows}</tbody></table></div></div>
    </div>
    <script>{qr_script}</script>
    """
    return render_page(body)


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
        if (request.form.get('doctor_pin') or '').strip() == get_clinic_info(uid)['doctor_pin']:
            session['role_mode'] = 'doctor'
            return redirect(url_for('index'))
        return redirect(url_for('index', pin_error='1'))
    return redirect(url_for('index'))


@app.route('/signup', methods=['GET', 'POST'])
def signup():
    error = None
    if request.method == 'POST':
        clinic_name = request.form.get('clinic_name', '').strip()
        doctor_name = request.form.get('doctor_name', '').strip()
        phone = request.form.get('phone', '').strip()
        doctor_pin = (request.form.get('doctor_pin') or '1234').strip()
        email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        try:
            response = supabase.auth.sign_up({"email": email, "password": password})
            if response.user:
                user_id = str(response.user.id)
                if response.session:
                    session['access_token'] = response.session.access_token
                    session['refresh_token'] = response.session.refresh_token
                get_db().table('clinics').insert({"user_id": user_id, "clinic_name": clinic_name, "doctor_name": doctor_name, "phone": phone, "doctor_pin": doctor_pin}).execute()
                if response.session:
                    session.update({'user': email, 'user_id': user_id, 'clinic_name': clinic_name, 'doctor_name': doctor_name, 'role_mode': 'doctor'})
                    return redirect(url_for('index'))
                return redirect(url_for('login', registered='1'))
        except Exception as e:
            error = f"Registration failed: {str(e)}"
    return render_page(f'<div class="row justify-content-center mt-4"><div class="col-md-6"><div class="card shadow-sm p-4"><h3 class="text-primary text-center">🏥 Register New Clinic</h3>{f"<div class=\'alert alert-danger\'>{error}</div>" if error else ""}<form method="POST"><div class="mb-3"><label class="form-label">Clinic Name</label><input type="text" name="clinic_name" class="form-control" required></div><div class="mb-3"><label class="form-label">Doctor Name</label><input type="text" name="doctor_name" class="form-control" required></div><div class="mb-3"><label class="form-label">Phone</label><input type="text" name="phone" class="form-control" required></div><div class="mb-3"><label class="form-label">Email</label><input type="email" name="email" class="form-control" required></div><div class="mb-3"><label class="form-label">Password</label><input type="password" name="password" class="form-control" minlength="6" required></div><div class="mb-3"><label class="form-label">4-Digit PIN</label><input type="text" name="doctor_pin" class="form-control" value="1234" maxlength="4" required></div><button class="btn btn-primary w-100">Create Clinic Workspace</button></form></div></div></div>')


@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    next_url = request.args.get('next') or request.form.get('next') or ''
    if request.method == 'POST':
        email = request.form.get('email')
        password = request.form.get('password')
        try:
            response = supabase.auth.sign_in_with_password({"email": email, "password": password})
            if response.user:
                user_id = str(response.user.id)
                if response.session:
                    session['access_token'] = response.session.access_token
                    session['refresh_token'] = response.session.refresh_token
                info = get_clinic_info(user_id)
                session.update({'user': email, 'user_id': user_id, 'clinic_name': info['clinic_name'], 'doctor_name': info['doctor_name'], 'role_mode': 'doctor'})
                if next_url and next_url.startswith('/'):
                    return redirect(next_url)
                return redirect(url_for('index'))
        except Exception:
            error = "Invalid email or password."
    return render_page(f'<div class="row justify-content-center mt-5"><div class="col-md-5"><div class="card shadow-sm p-4"><h3 class="text-primary text-center mb-3">🏥 ClinicDesk Login</h3>{f"<div class=\'alert alert-danger\'>{error}</div>" if error else ""}<form method="POST"><input type="hidden" name="next" value="{next_url}"><div class="mb-3"><label class="form-label">Email</label><input type="email" name="email" class="form-control" required></div><div class="mb-3"><label class="form-label">Password</label><input type="password" name="password" class="form-control" required></div><button class="btn btn-primary w-100">Login</button></form><div class="text-center mt-3 small"><a href="/signup">Register a new clinic account</a></div></div></div></div>')


@app.route('/logout')
def logout():
    session.clear()
    try:
        supabase.auth.sign_out()
    except Exception:
        pass
    return redirect(url_for('index'))


@app.route('/appointments', methods=['GET', 'POST'])
@login_required
def appointments_queue():
    db, uid = get_db(), session['user_id']
    selected_date = request.args.get('date', str(date.today()))
    if request.method == 'POST' and request.form.get('action') == 'add':
        db.table('appointments').insert({"user_id": uid, "patient_id": int(request.form['patient_id']), "appointment_date": request.form['appointment_date'], "time_slot": request.form.get('time_slot') or 'Walk-In', "status": "Waiting"}).execute()
    if request.method == 'POST' and request.form.get('action') == 'update_status':
        db.table('appointments').update({"status": request.form['status']}).eq('id', request.form['appointment_id']).eq('user_id', uid).execute()
    appts = db.table('appointments').select('*, patients(id, name, phone)').eq('user_id', uid).eq('appointment_date', selected_date).execute().data or []
    patients = db.table('patients').select('id, name, phone').eq('user_id', uid).execute().data or []
    opts = "".join(f'<option value="{p["id"]}">{p["name"]} ({p["phone"]})</option>' for p in patients)
    rows = "".join(f'<tr><td>#{i}</td><td><a href="/patient/{(a.get("patients") or {}).get("id")}">{(a.get("patients") or {}).get("name","Unknown")}</a></td><td>{a.get("status")}</td></tr>' for i, a in enumerate(appts, 1)) or '<tr><td colspan="3" class="text-center text-muted">No appointments.</td></tr>'
    return render_page(f'<h3>📅 Queue ({selected_date})</h3><form method="POST" class="row g-2 mb-3"><input type="hidden" name="action" value="add"><div class="col-md-5"><select name="patient_id" class="form-select">{opts}</select></div><div class="col-md-3"><input type="date" name="appointment_date" value="{selected_date}" class="form-control"></div><div class="col-md-2"><input type="text" name="time_slot" value="Walk-In" class="form-control"></div><div class="col-md-2"><button class="btn btn-primary w-100">Add</button></div></form><table class="table bg-white shadow-sm"><tbody>{rows}</tbody></table>')


@app.route('/register', methods=['GET', 'POST'])
@login_required
def register_patient():
    db, uid = get_db(), session['user_id']
    if request.method == 'POST':
        res = db.table('patients').insert({"user_id": uid, "name": request.form['name'], "phone": request.form['phone'], "age": int(request.form['age']) if request.form.get('age') else None, "gender": request.form.get('gender')}).execute()
        if res.data:
            return redirect(url_for('patient_profile', patient_id=res.data[0]['id']))
    return render_page('<div class="card p-4" style="max-width:520px;margin:auto;"><h3>Register Patient</h3><form method="POST"><input name="name" class="form-control mb-2" placeholder="Name" required><input name="phone" class="form-control mb-2" placeholder="Phone" required><input name="age" type="number" class="form-control mb-2" placeholder="Age"><select name="gender" class="form-select mb-3"><option>Male</option><option>Female</option><option>Other</option></select><button class="btn btn-primary w-100">Save</button></form></div>')


@app.route('/search')
@login_required
def search_patients():
    db, uid = get_db(), session['user_id']
    q = request.args.get('q', '')
    rows_data = db.table('patients').select('*').eq('user_id', uid).execute().data or []
    if q:
        rows_data = [p for p in rows_data if q.lower() in (p.get('name', '') + p.get('phone', '')).lower()]
    rows = "".join(f'<tr><td>{p["name"]}</td><td>{p["phone"]}</td><td><a href="/patient/{p["id"]}" class="btn btn-sm btn-outline-primary">Profile</a></td></tr>' for p in rows_data) or '<tr><td colspan="3">No patients</td></tr>'
    return render_page(f'<h3>Patients</h3><form class="d-flex gap-2 mb-3"><input name="q" value="{q}" class="form-control"><button class="btn btn-primary">Search</button></form><table class="table bg-white shadow-sm"><tbody>{rows}</tbody></table>')


@app.route('/patient/<int:patient_id>')
@login_required
def patient_profile(patient_id):
    db, uid = get_db(), session['user_id']
    p_res = db.table('patients').select('*').eq('id', patient_id).eq('user_id', uid).execute()
    if not p_res.data:
        return "Not found", 404
    patient = p_res.data[0]
    visits = db.table('visits').select('*').eq('patient_id', patient_id).order('created_at', desc=True).execute().data or []
    v_html = "".join(f'<div class="card p-3 mb-2"><strong>{v.get("diagnosis_tags","Visit")}</strong><div>{render_visit_notes_with_report_alerts(v.get("notes",""))}</div></div>' for v in visits) or '<p class="text-muted">No visits yet.</p>'
    return render_page(f'<h3>{patient["name"]} ({patient["phone"]})</h3><a href="/visit/new/{patient_id}" class="btn btn-success mb-3">🩺 Log Visit</a>{v_html}')


@app.route('/visit/new/<int:patient_id>', methods=['GET', 'POST'])
@login_required
def log_visit(patient_id):
    db, uid = get_db(), session['user_id']
    if request.method == 'POST':
        db.table('visits').insert({
            "user_id": uid, "patient_id": patient_id,
            "diagnosis_tags": request.form.get('diagnosis') or 'General Consultation',
            "notes": request.form.get('notes') or '',
            "consultation_fee": float(request.form.get('consultation_fee') or 0),
            "payment_status": request.form.get('payment_status') or 'Paid'
        }).execute()
        return redirect(url_for('patient_profile', patient_id=patient_id))
    return render_page('<div class="card p-4" style="max-width:600px;margin:auto;"><h3>Log Visit</h3><form method="POST"><input name="diagnosis" class="form-control mb-2" placeholder="Diagnosis"><textarea name="notes" class="form-control mb-2" rows="4" placeholder="Notes / Rx"></textarea><input name="consultation_fee" type="number" value="500" class="form-control mb-2"><select name="payment_status" class="form-select mb-3"><option>Paid</option><option>Pending</option></select><button class="btn btn-primary w-100">Save</button></form></div>')


@app.route('/revenue')
@login_required
def revenue_reports():
    if session.get('role_mode', 'doctor') != 'doctor':
        return redirect(url_for('index', pin_error='1'))
    visits = get_db().table('visits').select('consultation_fee, payment_status').eq('user_id', session['user_id']).execute().data or []
    total = sum(float(v.get('consultation_fee') or 0) for v in visits if v.get('payment_status') == 'Paid')
    return render_page(f'<h3>💰 Collected Revenue: ₹{total:,.0f}</h3>')


@app.route('/account')
@login_required
def account_settings():
    return render_page(f'<h3>⚙️ {session.get("clinic_name","ClinicDesk")}</h3><p>Doctor: {session.get("doctor_name","")}</p>')


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)

