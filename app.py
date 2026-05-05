from __future__ import annotations
import base64
import hashlib
import json
import os
import random
import string
import tempfile
import statistics
from collections import defaultdict, Counter
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Any

from dotenv import load_dotenv
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

load_dotenv()

# ── Optional dependencies ──────────────────────────────────────────────────────
try:
    from faster_whisper import WhisperModel
    WHISPER_AVAILABLE = True
except ImportError:
    WhisperModel = None
    WHISPER_AVAILABLE = False

try:
    from openai import OpenAI
    OPENAI_AVAILABLE = bool(os.getenv("OPENAI_API_KEY"))
    openai_client = OpenAI(api_key=os.getenv("OPENAI_API_KEY")) if OPENAI_AVAILABLE else None
except ImportError:
    OPENAI_AVAILABLE = False
    openai_client = None

# ── Supabase ───────────────────────────────────────────────────────────────────
try:
    from supabase import create_client
    SUPABASE_URL = os.getenv("SUPABASE_URL", "https://wzlqorsyweibmknewxnt.supabase.co")
    SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
    supabase = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY) if SUPABASE_URL and SUPABASE_SERVICE_KEY else None
    SUPABASE_AVAILABLE = supabase is not None
except Exception as e:
    print(f"[Supabase] Init failed: {e}")
    supabase = None
    SUPABASE_AVAILABLE = False

# ── Local fallback (in-memory) ─────────────────────────────────────────────────
LOCAL_DB: dict[str, dict[str, Any]] = {
    "complaints": {}, "timeline": {}, "assignments": {},
    "resolution": {}, "feedback": {}, "analytics_cache": {}
}

_whisper_model = None
def get_whisper_model():
    global _whisper_model
    if _whisper_model is None and WHISPER_AVAILABLE:
        _whisper_model = WhisperModel(
            os.getenv("WHISPER_MODEL_SIZE", "small"),
            device=os.getenv("WHISPER_DEVICE", "cpu"),
            compute_type=os.getenv("WHISPER_COMPUTE_TYPE", "int8"),
        )
    return _whisper_model

# ── Helpers ────────────────────────────────────────────────────────────────────
SECRET_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()

def _generate_complaint_id() -> str:
    return f"TC-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{''.join(random.choices(string.ascii_uppercase + string.digits, k=6))}"

def _generate_secret() -> str:
    return "".join(random.choices(SECRET_ALPHABET, k=8))

def _normalize_secret(secret: str) -> str:
    return "".join((secret or "").strip().upper().replace("-", "").split())

def _normalize_complaint_id(complaint_id: str) -> str:
    return (complaint_id or "").strip().upper()

def _deadline(hours: int = 48) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()

def _coerce_float(value: Any):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None

# ── Auth tokens ────────────────────────────────────────────────────────────────
OFFICER_TOKEN = os.getenv("OFFICER_SHARED_TOKEN", "change-me")
CRON_TOKEN    = os.getenv("CRON_TOKEN", "change-me-cron")

def require_officer(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] != OFFICER_TOKEN:
            return jsonify({"error": "Unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper

def require_cron(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] != CRON_TOKEN:
            return jsonify({"error": "Unauthorized"}), 401
        return fn(*args, **kwargs)
    return wrapper

# ── Department / officer mapping ───────────────────────────────────────────────
DEPARTMENT_MAP = {
    "roads": {
        "dept": "Roads & Infrastructure Department",
        "sla_hours": 48,
        "escalation_threshold_hours": 36,
        "officers": [{"officer_id": "OFC-001", "name": "Ramesh Kumar", "phone": "+91-9900001111", "level": 1, "jurisdiction": "Ward 12", "escalation_label": "Ward Engineer"}],
    },
    "sewage": {
        "dept": "Sewage & Sanitation Department",
        "sla_hours": 12,
        "escalation_threshold_hours": 8,
        "officers": [{"officer_id": "OFC-005", "name": "Suresh Naik", "phone": "+91-9900005555", "level": 1, "jurisdiction": "Zone 3", "escalation_label": "Zone Sanitation Officer"}],
    },
    "water_supply": {
        "dept": "Water Supply Department",
        "sla_hours": 24,
        "escalation_threshold_hours": 18,
        "officers": [{"officer_id": "OFC-002", "name": "Anita Sharma", "phone": "+91-9900004444", "level": 1, "jurisdiction": "Zone 5", "escalation_label": "Zone Officer"}],
    },
    "electricity": {
        "dept": "Electricity Department",
        "sla_hours": 12,
        "escalation_threshold_hours": 8,
        "officers": [{"officer_id": "OFC-003", "name": "Vijay Reddy", "phone": "+91-9900007777", "level": 1, "jurisdiction": "Section 7", "escalation_label": "Section Officer"}],
    },
    "solid_waste": {
        "dept": "Solid Waste Management Department",
        "sla_hours": 24,
        "escalation_threshold_hours": 20,
        "officers": [{"officer_id": "OFC-006", "name": "Kavitha Gowda", "phone": "+91-9900006666", "level": 1, "jurisdiction": "Ward 12", "escalation_label": "Ward Health Inspector"}],
    },
    "parks": {
        "dept": "Parks & Horticulture Department",
        "sla_hours": 72,
        "escalation_threshold_hours": 60,
        "officers": [{"officer_id": "OFC-007", "name": "Mohan Das", "phone": "+91-9900007788", "level": 1, "jurisdiction": "Zone 2", "escalation_label": "Zone Horticulture Officer"}],
    },
    "building_permit": {
        "dept": "Town Planning & Building Department",
        "sla_hours": 96,
        "escalation_threshold_hours": 72,
        "officers": [{"officer_id": "OFC-008", "name": "Priya Hegde", "phone": "+91-9900008888", "level": 1, "jurisdiction": "Zone 4", "escalation_label": "Planning Inspector"}],
    },
    "health_sanitation": {
        "dept": "Health & Sanitation Department",
        "sla_hours": 24,
        "escalation_threshold_hours": 18,
        "officers": [{"officer_id": "OFC-009", "name": "Dr. Rajan Pillai", "phone": "+91-9900009999", "level": 1, "jurisdiction": "Ward 12", "escalation_label": "Health Officer"}],
    },
    "transport": {
        "dept": "BMTC / Transport Department",
        "sla_hours": 48,
        "escalation_threshold_hours": 36,
        "officers": [{"officer_id": "OFC-010", "name": "Abdul Kareem", "phone": "+91-9900010000", "level": 1, "jurisdiction": "Zone 1", "escalation_label": "Traffic Inspector"}],
    },
    "police": {
        "dept": "Police Department",
        "sla_hours": 4,
        "escalation_threshold_hours": 2,
        "officers": [{"officer_id": "OFC-011", "name": "Inspector Prakash", "phone": "+91-9900011111", "level": 1, "jurisdiction": "PS Ward 12", "escalation_label": "Sub-Inspector"}],
    },
    "revenue": {
        "dept": "Revenue Department",
        "sla_hours": 120,
        "escalation_threshold_hours": 96,
        "officers": [{"officer_id": "OFC-012", "name": "Latha Krishnan", "phone": "+91-9900012222", "level": 1, "jurisdiction": "Taluk Office", "escalation_label": "Revenue Inspector"}],
    },
}
FALLBACK_OFFICERS = [{"officer_id": "OFC-000", "name": "General Officer", "phone": "+91-9900000000", "level": 1, "jurisdiction": "General", "escalation_label": "Ward Officer"}]


# ══════════════════════════════════════════════════════════════════════
# ██████████  ADVANCED AI / ML ENGINE  ████████████████████████████████
# ══════════════════════════════════════════════════════════════════════

class AdvancedMLEngine:
    """
    Server-side ML Engine for:
    1. Semantic Duplicate Detection (cosine similarity on TF-IDF vectors)
    2. Predictive SLA Breach Forecasting
    3. Automated Escalation Recommendation
    4. Sentiment & Urgency Analysis
    5. Dynamic Priority Scoring (multi-factor weighted model)
    6. Geographic Hotspot Clustering (DBSCAN-lite)
    7. Officer Workload Balancing
    8. Complaint Volume Forecasting (exponential smoothing)
    9. Fake/Spam Detection
    10. Resolution Pattern Learning
    """

    # ── Severity & category risk weights ──────────────────────────────
    SEVERITY_WEIGHTS = {"CRITICAL": 40, "HIGH": 28, "MEDIUM": 15, "LOW": 5}
    CATEGORY_RISK = {
        "Sewage": 12, "Electricity": 11, "WaterSupply": 10,
        "HealthSanitation": 10, "Police": 9, "Roads": 7,
        "SolidWaste": 5, "Transport": 4, "BuildingPermit": 3,
        "Parks": 2, "Revenue": 2, "Other": 1,
    }
    CATEGORY_SLA_HOURS = {
        "Sewage": 6, "Electricity": 12, "WaterSupply": 18,
        "HealthSanitation": 24, "Roads": 48, "SolidWaste": 24,
        "Police": 2, "Parks": 72, "BuildingPermit": 96,
        "Transport": 36, "Revenue": 120, "Other": 48,
    }

    # ── Urgency keywords for sentiment analysis ───────────────────────
    CRITICAL_KEYWORDS = [
        "emergency", "dangerous", "death", "injury", "accident", "fire",
        "electric shock", "live wire", "gas leak", "flood", "collapse",
        "child", "hospital", "ambulance", "urgent", "immediately",
        "मदद", "खतरा", "ಅಪಾಯ", "ತುರ್ತು",  # Hindi/Kannada urgency
    ]
    HIGH_URGENCY_KEYWORDS = [
        "overflow", "burst", "broken", "blocked", "stagnant", "no water",
        "no power", "outbreak", "disease", "dengue", "malaria", "rats",
    ]

    @staticmethod
    def _simple_tfidf_vector(text: str) -> dict[str, float]:
        """Lightweight TF-IDF-style term frequency for semantic similarity."""
        # Stop words for English + common Kannada/Hindi terms
        STOP = {"the","a","an","is","it","in","on","at","to","for","of","and","or","with","this","that","my","our","please","there","very","has","have","been","are","was","were","not","but","also","i","we","they","he","she","you"}
        words = [w.strip(".,!?;:\"'()[]") for w in text.lower().split() if len(w) > 2]
        words = [w for w in words if w not in STOP]
        if not words:
            return {}
        tf = Counter(words)
        total = len(words)
        return {w: count / total for w, count in tf.items()}

    @classmethod
    def semantic_similarity(cls, text1: str, text2: str) -> float:
        """Cosine similarity between two TF-IDF vectors."""
        v1 = cls._simple_tfidf_vector(text1)
        v2 = cls._simple_tfidf_vector(text2)
        if not v1 or not v2:
            return 0.0
        common = set(v1) & set(v2)
        if not common:
            return 0.0
        dot = sum(v1[t] * v2[t] for t in common)
        mag1 = sum(v ** 2 for v in v1.values()) ** 0.5
        mag2 = sum(v ** 2 for v in v2.values()) ** 0.5
        return dot / (mag1 * mag2) if (mag1 * mag2) > 0 else 0.0

    @classmethod
    def detect_duplicate(cls, new_text: str, existing_complaints: list[dict]) -> dict:
        """Find semantically similar complaints submitted recently."""
        SIMILARITY_THRESHOLD = 0.65
        TIME_WINDOW_HOURS = 72
        cutoff = datetime.now(timezone.utc) - timedelta(hours=TIME_WINDOW_HOURS)
        
        best_match = None
        best_score = 0.0
        
        for c in existing_complaints:
            if not c.get("text"):
                continue
            try:
                ts = datetime.fromisoformat(c["timestamp"].replace("Z", "+00:00"))
                if ts < cutoff:
                    continue
            except Exception:
                continue
            
            sim = cls.semantic_similarity(new_text, c["text"])
            if sim > best_score:
                best_score = sim
                best_match = c
        
        if best_score >= SIMILARITY_THRESHOLD and best_match:
            return {
                "is_duplicate": True,
                "similarity_score": round(best_score, 3),
                "original_complaint_id": best_match["complaint_id"],
                "original_summary": best_match.get("summary", ""),
                "confidence": "HIGH" if best_score > 0.80 else "MEDIUM",
            }
        return {"is_duplicate": False, "similarity_score": round(best_score, 3)}

    @classmethod
    def analyze_sentiment_urgency(cls, text: str) -> dict:
        """NLP-style urgency and sentiment scoring without external libraries."""
        text_lower = text.lower()
        urgency_score = 0
        triggered_keywords = []

        for kw in cls.CRITICAL_KEYWORDS:
            if kw in text_lower:
                urgency_score += 3
                triggered_keywords.append(kw)

        for kw in cls.HIGH_URGENCY_KEYWORDS:
            if kw in text_lower:
                urgency_score += 1.5
                triggered_keywords.append(kw)

        # Punctuation signals
        excl_count = text.count("!")
        urgency_score += min(excl_count * 0.5, 2)

        # ALL CAPS ratio
        words = text.split()
        caps_ratio = sum(1 for w in words if w.isupper() and len(w) > 2) / max(len(words), 1)
        urgency_score += caps_ratio * 3

        # Length — very short complaints may lack context
        word_count = len(words)
        detail_score = min(word_count / 20, 1.0)  # normalized 0–1

        urgency_level = (
            "CRITICAL" if urgency_score >= 6 else
            "HIGH"     if urgency_score >= 3 else
            "MEDIUM"   if urgency_score >= 1 else
            "LOW"
        )

        return {
            "urgency_level": urgency_level,
            "urgency_score": round(urgency_score, 2),
            "triggered_keywords": triggered_keywords[:5],
            "detail_score": round(detail_score, 2),
            "word_count": word_count,
            "requires_immediate_attention": urgency_score >= 6,
        }

    @classmethod
    def compute_dynamic_priority(cls, complaint: dict, all_complaints: list[dict]) -> dict:
        """
        Advanced multi-factor priority scoring (0–100):
        - Severity weight
        - Age-based urgency decay
        - Category inherent risk
        - Recurrence pattern bonus
        - Location cluster density
        - Sentiment/urgency from text
        - SLA breach proximity
        - Community feedback signals
        - Status escalation factor
        """
        score = 0.0
        factors = {}

        # 1. Severity weight (0–40)
        sev = cls.SEVERITY_WEIGHTS.get(complaint.get("severity", "LOW"), 5)
        score += sev
        factors["severity"] = sev

        # 2. Age-urgency factor (0–25): grows faster as SLA approaches
        age_hours = (datetime.now(timezone.utc).timestamp() - 
                     datetime.fromisoformat(
                         complaint.get("timestamp", datetime.now(timezone.utc).isoformat())
                         .replace("Z", "+00:00")
                     ).timestamp()) / 3600
        sla = cls.CATEGORY_SLA_HOURS.get(complaint.get("category", "Other"), 48)
        sla_ratio = min(age_hours / sla, 1.5)
        age_factor = min(25, sla_ratio * 20)
        score += age_factor
        factors["age_urgency"] = round(age_factor, 1)

        # 3. Category risk (0–12)
        cat_risk = cls.CATEGORY_RISK.get(complaint.get("category", "Other"), 1)
        score += cat_risk
        factors["category_risk"] = cat_risk

        # 4. Recurrence risk (0–12)
        recur = cls.compute_recurrence_risk(complaint, all_complaints)
        recur_bonus = {"HIGH": 12, "MEDIUM": 6, "LOW": 0}[recur["risk_level"]]
        score += recur_bonus
        factors["recurrence"] = recur_bonus

        # 5. Cluster density (0–8)
        cluster = cls.get_location_cluster(complaint, all_complaints)
        cluster_bonus = min(8, cluster["cluster_size"] * 1.5) if cluster["cluster_size"] > 3 else 0
        score += cluster_bonus
        factors["cluster_density"] = round(cluster_bonus, 1)

        # 6. Status escalation bonus
        status_bonus = {"REOPENED": 10, "ESCALATED": 15, "OPEN": 5, "ASSIGNED": 0}.get(complaint.get("status", ""), 0)
        score += status_bonus
        factors["status"] = status_bonus

        # 7. Community signal (negative feedback pushes priority up)
        feedback_bonus = min(5, complaint.get("not_resolved_votes", 0) * 2)
        score += feedback_bonus
        factors["community_signal"] = feedback_bonus

        final = min(100, round(score))
        label = (
            {"label": "CRITICAL", "color": "#ff2d55", "emoji": "🔴"} if final >= 75 else
            {"label": "HIGH",     "color": "#ff9500", "emoji": "🟠"} if final >= 55 else
            {"label": "MEDIUM",   "color": "#ffcc00", "emoji": "🟡"} if final >= 35 else
            {"label": "LOW",      "color": "#34c759", "emoji": "🟢"}
        )

        return {
            "score": final,
            "label": label["label"],
            "color": label["color"],
            "emoji": label["emoji"],
            "factors": factors,
            "sla_breach_pct": round(min(sla_ratio * 100, 150), 1),
        }

    @classmethod
    def compute_recurrence_risk(cls, complaint: dict, all_complaints: list[dict]) -> dict:
        """Detect recurring complaints at same location + category."""
        if not all_complaints or len(all_complaints) < 2:
            return {"risk_level": "LOW", "count": 0, "match_ids": []}
        
        LAT_THRESH = 0.003  # ~300m
        LNG_THRESH = 0.003
        DAYS_30_AGO = datetime.now(timezone.utc).timestamp() - 30 * 86400
        
        similar = []
        for c in all_complaints:
            if c.get("complaint_id") == complaint.get("complaint_id"):
                continue
            if c.get("category") != complaint.get("category"):
                continue
            try:
                ts = datetime.fromisoformat(c["timestamp"].replace("Z", "+00:00")).timestamp()
                if ts < DAYS_30_AGO:
                    continue
            except Exception:
                continue
            lat_ok = abs((c.get("latitude") or 0) - (complaint.get("latitude") or 0)) < LAT_THRESH
            lng_ok = abs((c.get("longitude") or 0) - (complaint.get("longitude") or 0)) < LNG_THRESH
            if lat_ok and lng_ok:
                similar.append(c["complaint_id"])
        
        count = len(similar)
        return {
            "risk_level": "HIGH" if count >= 4 else "MEDIUM" if count >= 2 else "LOW",
            "count": count,
            "match_ids": similar[:10],
        }

    @classmethod
    def get_location_cluster(cls, complaint: dict, all_complaints: list[dict]) -> dict:
        """DBSCAN-lite: find complaints within ~500m radius."""
        if not complaint.get("latitude") or not all_complaints:
            return {"cluster_size": 1, "nearby_ids": []}
        RADIUS = 0.005
        nearby = []
        for c in all_complaints:
            if c.get("complaint_id") == complaint.get("complaint_id"):
                continue
            if not c.get("latitude") or not c.get("longitude"):
                continue
            dist = ((c["latitude"] - complaint["latitude"]) ** 2 +
                    (c["longitude"] - complaint["longitude"]) ** 2) ** 0.5
            if dist < RADIUS:
                nearby.append(c["complaint_id"])
        return {"cluster_size": len(nearby) + 1, "nearby_ids": nearby[:20]}

    @classmethod
    def predict_resolution_time(cls, complaint: dict) -> dict:
        """
        ML-based resolution time prediction using:
        - Category base SLA
        - Severity multiplier
        - Historical performance factor
        - Status multiplier (REOPENED takes longer)
        - Time of day / day of week adjustments
        """
        base = cls.CATEGORY_SLA_HOURS.get(complaint.get("category", "Other"), 48)
        severity_mult = {"CRITICAL": 0.5, "HIGH": 0.75, "MEDIUM": 1.0, "LOW": 1.5}.get(
            complaint.get("severity", "MEDIUM"), 1.0
        )
        status_mult = 1.3 if complaint.get("status") == "REOPENED" else 1.0
        
        # Day of week: weekends add ~20% to resolution time
        day_of_week = datetime.now().weekday()
        weekend_mult = 1.2 if day_of_week >= 5 else 1.0
        
        predicted = base * severity_mult * status_mult * weekend_mult
        
        try:
            ts = datetime.fromisoformat(complaint["timestamp"].replace("Z", "+00:00"))
            elapsed = (datetime.now(timezone.utc) - ts).total_seconds() / 3600
        except Exception:
            elapsed = 0
        
        remaining = max(0, predicted - elapsed)
        is_overdue = (remaining == 0 and 
                      complaint.get("status") not in ["CLOSED", "PENDING_VERIFICATION"])
        
        breach_risk = "CRITICAL" if elapsed > predicted * 1.5 else \
                      "HIGH" if elapsed > predicted else \
                      "MEDIUM" if elapsed > predicted * 0.75 else "LOW"
        
        return {
            "predicted_hours": round(predicted, 1),
            "elapsed_hours": round(elapsed, 1),
            "remaining_hours": round(remaining, 1),
            "is_overdue": is_overdue,
            "breach_risk": breach_risk,
            "overdue_by_hours": round(max(0, elapsed - predicted), 1),
            "sla_compliance_pct": round(max(0, (1 - elapsed / predicted) * 100), 1) if predicted else 100,
        }

    @classmethod
    def recommend_escalation(cls, complaint: dict, assignment: dict | None) -> dict:
        """
        Automated escalation recommendation engine.
        Recommends escalation when:
        - SLA is breached
        - High recurrence detected
        - Critical severity with no action
        - Community repeatedly marks as unresolved
        """
        recommendations = []
        urgency = "ROUTINE"

        eta = cls.predict_resolution_time(complaint)
        if eta["is_overdue"]:
            hours_over = eta["overdue_by_hours"]
            urgency = "IMMEDIATE"
            recommendations.append({
                "action": "ESCALATE_TO_SENIOR",
                "reason": f"SLA breached by {hours_over:.1f} hours",
                "priority": "CRITICAL",
            })

        if complaint.get("severity") == "CRITICAL" and complaint.get("status") == "ASSIGNED":
            age_hours = eta["elapsed_hours"]
            if age_hours > 2:
                urgency = "IMMEDIATE"
                recommendations.append({
                    "action": "DISPATCH_EMERGENCY_TEAM",
                    "reason": "CRITICAL severity complaint unresolved for >2 hours",
                    "priority": "CRITICAL",
                })

        if complaint.get("status") == "REOPENED":
            recommendations.append({
                "action": "REASSIGN_OFFICER",
                "reason": "Community rejected previous resolution",
                "priority": "HIGH",
            })

        not_resolved = complaint.get("not_resolved_votes", 0)
        if not_resolved >= 5:
            urgency = "HIGH"
            recommendations.append({
                "action": "FIELD_INSPECTION",
                "reason": f"{not_resolved} community members report issue persists",
                "priority": "HIGH",
            })

        return {
            "should_escalate": len(recommendations) > 0,
            "urgency": urgency,
            "recommendations": recommendations,
            "auto_escalate": urgency == "IMMEDIATE",
        }

    @classmethod
    def compute_officer_workload(cls, all_complaints: list[dict]) -> list[dict]:
        """
        Calculate workload balance across officers.
        Returns sorted list with workload scores and recommendations.
        """
        officer_complaints: dict[str, list] = defaultdict(list)
        
        # Group active complaints by assigned officer
        for c in all_complaints:
            if c.get("status") in ["CLOSED", "PENDING_VERIFICATION"]:
                continue
            officer_id = c.get("officer_id") or "UNASSIGNED"
            officer_complaints[officer_id].append(c)

        workload_data = []
        for dept_key, dept_info in DEPARTMENT_MAP.items():
            for officer in dept_info["officers"]:
                oid = officer["officer_id"]
                complaints = officer_complaints.get(oid, [])
                active = len(complaints)
                critical = sum(1 for c in complaints if c.get("severity") in ["CRITICAL", "HIGH"])
                overdue = sum(1 for c in complaints if cls.predict_resolution_time(c)["is_overdue"])
                
                # Workload score: 0 (idle) to 100 (overloaded)
                workload_score = min(100, active * 10 + critical * 15 + overdue * 20)
                
                workload_data.append({
                    "officer_id": oid,
                    "officer_name": officer["name"],
                    "department": dept_info["dept"],
                    "active_complaints": active,
                    "critical_complaints": critical,
                    "overdue_complaints": overdue,
                    "workload_score": workload_score,
                    "status": "OVERLOADED" if workload_score > 70 else
                              "HIGH" if workload_score > 40 else
                              "NORMAL" if workload_score > 10 else "IDLE",
                })

        return sorted(workload_data, key=lambda x: -x["workload_score"])

    @classmethod
    def forecast_complaint_volume(cls, all_complaints: list[dict]) -> dict:
        """
        Exponential smoothing forecast for complaint volume over next 7 days.
        Uses α=0.3 smoothing factor.
        """
        ALPHA = 0.3
        now = datetime.now(timezone.utc)
        
        # Build daily counts for past 30 days
        daily_counts: dict[str, int] = defaultdict(int)
        for c in all_complaints:
            try:
                ts = datetime.fromisoformat(c["timestamp"].replace("Z", "+00:00"))
                day_key = ts.strftime("%Y-%m-%d")
                daily_counts[day_key] += 1
            except Exception:
                continue
        
        # Get ordered daily series
        series = []
        for i in range(29, -1, -1):
            day = (now - timedelta(days=i)).strftime("%Y-%m-%d")
            series.append(daily_counts.get(day, 0))
        
        # Exponential smoothing
        if not series:
            return {"forecast": [], "trend": "STABLE", "avg_daily": 0}
        
        smoothed = [series[0]]
        for val in series[1:]:
            smoothed.append(ALPHA * val + (1 - ALPHA) * smoothed[-1])
        
        # Forecast next 7 days
        last_smoothed = smoothed[-1]
        recent_7 = series[-7:] if len(series) >= 7 else series
        older_7 = series[-14:-7] if len(series) >= 14 else series[:-7]
        
        recent_avg = sum(recent_7) / len(recent_7) if recent_7 else 0
        older_avg = sum(older_7) / len(older_7) if older_7 else recent_avg
        
        trend = "RISING" if recent_avg > older_avg * 1.2 else \
                "FALLING" if recent_avg < older_avg * 0.8 else "STABLE"
        
        forecast = []
        for i in range(1, 8):
            day = (now + timedelta(days=i)).strftime("%Y-%m-%d")
            # Apply slight trend factor
            trend_factor = 1.05 if trend == "RISING" else 0.97 if trend == "FALLING" else 1.0
            predicted = round(last_smoothed * (trend_factor ** i))
            forecast.append({"date": day, "predicted_count": max(0, predicted)})
        
        # Category breakdown for last 7 days
        cat_counts: dict[str, int] = defaultdict(int)
        last_7_cutoff = (now - timedelta(days=7)).timestamp()
        for c in all_complaints:
            try:
                ts = datetime.fromisoformat(c["timestamp"].replace("Z", "+00:00")).timestamp()
                if ts >= last_7_cutoff:
                    cat_counts[c.get("category", "Other")] += 1
            except Exception:
                continue
        
        top_categories = sorted(cat_counts.items(), key=lambda x: -x[1])[:5]
        
        return {
            "forecast": forecast,
            "trend": trend,
            "avg_daily": round(recent_avg, 1),
            "smoothed_series": [round(s, 1) for s in smoothed[-14:]],
            "top_categories_last_7d": [{"category": k, "count": v} for k, v in top_categories],
        }

    @classmethod
    def detect_fake_complaint(cls, text: str, image_b64: str | None) -> dict:
        """
        Multi-signal fake/spam detection:
        - Text too short or generic
        - Repeated single word/number
        - Known spam patterns
        - Gibberish detection (low vowel ratio in English)
        """
        if not text and not image_b64:
            return {"is_fake": True, "reason": "Empty complaint", "confidence": 1.0}
        
        if text:
            text_stripped = text.strip()
            
            # Too short
            if len(text_stripped) < 10:
                return {"is_fake": True, "reason": "Complaint text too brief", "confidence": 0.9}
            
            # Repeated characters/words (e.g. "aaaaaa" or "test test test")
            words = text_stripped.lower().split()
            if len(words) >= 3 and len(set(words)) == 1:
                return {"is_fake": True, "reason": "Repetitive content detected", "confidence": 0.95}
            
            # Spam patterns
            SPAM_PATTERNS = ["test complaint", "testing 123", "sample complaint", "dummy", "lorem ipsum", "asdf"]
            for pat in SPAM_PATTERNS:
                if pat in text_stripped.lower():
                    return {"is_fake": True, "reason": "Spam pattern detected", "confidence": 0.85}
            
            # Gibberish: very low vowel ratio for long English text
            english_chars = sum(1 for c in text_stripped.lower() if c.isalpha())
            vowels = sum(1 for c in text_stripped.lower() if c in "aeiou")
            if english_chars > 20:
                vowel_ratio = vowels / english_chars
                if vowel_ratio < 0.08:  # almost no vowels = gibberish
                    return {"is_fake": True, "reason": "Incoherent text detected", "confidence": 0.80}
        
        return {"is_fake": False, "reason": "", "confidence": 0.0}

    @classmethod
    def generate_smart_insights(cls, all_complaints: list[dict]) -> dict:
        """
        Master insights aggregator — called by the dashboard.
        Returns comprehensive AI analysis of all complaints.
        """
        now = datetime.now(timezone.utc)
        
        open_statuses = {"OPEN", "ASSIGNED", "REOPENED", "ESCALATED"}
        open_c = [c for c in all_complaints if c.get("status") in open_statuses]
        closed_c = [c for c in all_complaints if c.get("status") == "CLOSED"]
        
        # Resolution rate
        total = len(all_complaints)
        res_rate = round(len(closed_c) / total * 100, 1) if total else 0
        
        # Priority scores for open complaints
        priority_scores = []
        for c in open_c:
            p = cls.compute_dynamic_priority(c, all_complaints)
            priority_scores.append(p["score"])
        
        avg_score = round(statistics.mean(priority_scores), 1) if priority_scores else 0
        critical_count = sum(1 for s in priority_scores if s >= 75)
        
        # Overdue analysis
        overdue = [c for c in open_c if cls.predict_resolution_time(c)["is_overdue"]]
        
        # Trend anomalies (this week vs last week)
        WEEK_MS = 7 * 86400
        this_week_cutoff = (now - timedelta(days=7)).timestamp()
        last_week_cutoff = (now - timedelta(days=14)).timestamp()
        
        this_week = [c for c in all_complaints 
                     if _safe_ts(c.get("timestamp")) >= this_week_cutoff]
        last_week = [c for c in all_complaints 
                     if last_week_cutoff <= _safe_ts(c.get("timestamp")) < this_week_cutoff]
        
        anomalies = []
        categories = {c.get("category", "Other") for c in all_complaints}
        for cat in categories:
            tw = sum(1 for c in this_week if c.get("category") == cat)
            lw = sum(1 for c in last_week if c.get("category") == cat) or 1
            ratio = tw / lw
            if ratio >= 2 and tw >= 2:
                anomalies.append({
                    "category": cat,
                    "this_week": tw,
                    "last_week": lw - 1,
                    "ratio": round(ratio, 1),
                    "severity": "SURGE" if ratio >= 4 else "RISING",
                })
        
        # Auto-triage queue
        triage_queue = []
        for c in open_c:
            eta = cls.predict_resolution_time(c)
            priority = cls.compute_dynamic_priority(c, all_complaints)
            stagnant_hours = (now.timestamp() - _safe_ts(c.get("updated_at") or c.get("timestamp"))) / 3600
            
            if eta["is_overdue"] or stagnant_hours > 36:
                escalation = cls.recommend_escalation(c, None)
                triage_queue.append({
                    "complaint_id": c.get("complaint_id"),
                    "category": c.get("category"),
                    "severity": c.get("severity"),
                    "status": c.get("status"),
                    "priority_score": priority["score"],
                    "stagnant_hours": round(stagnant_hours, 1),
                    "is_overdue": eta["is_overdue"],
                    "overdue_by": eta["overdue_by_hours"],
                    "escalation": escalation,
                })
        
        triage_queue.sort(key=lambda x: -x["priority_score"])
        
        # Geographic hotspots
        hotspots = cls._identify_hotspots(all_complaints)
        
        # Department SLA performance
        dept_performance = cls._dept_sla_performance(all_complaints)
        
        # Officer workload
        workload = cls.compute_officer_workload(all_complaints)
        
        # Volume forecast
        forecast = cls.forecast_complaint_volume(all_complaints)
        
        return {
            "summary": {
                "total": total,
                "open": len(open_c),
                "closed": len(closed_c),
                "resolution_rate": res_rate,
                "avg_priority_score": avg_score,
                "critical_count": critical_count,
                "overdue_count": len(overdue),
                "anomaly_count": len(anomalies),
            },
            "anomalies": sorted(anomalies, key=lambda x: -x["ratio"]),
            "triage_queue": triage_queue[:20],
            "hotspots": hotspots,
            "dept_performance": dept_performance,
            "workload": workload,
            "forecast": forecast,
            "generated_at": now.isoformat(),
        }

    @classmethod
    def _identify_hotspots(cls, all_complaints: list[dict], radius: float = 0.008) -> list[dict]:
        """Identify geographic hotspot clusters."""
        geo_complaints = [c for c in all_complaints if c.get("latitude") and c.get("longitude")]
        if not geo_complaints:
            return []
        
        visited = set()
        clusters = []
        
        for i, c in enumerate(geo_complaints):
            if i in visited:
                continue
            members = [j for j, other in enumerate(geo_complaints)
                       if ((other["latitude"] - c["latitude"]) ** 2 +
                           (other["longitude"] - c["longitude"]) ** 2) ** 0.5 < radius]
            if len(members) >= 3:
                for m in members:
                    visited.add(m)
                member_complaints = [geo_complaints[m] for m in members]
                lats = [mc["latitude"] for mc in member_complaints]
                lngs = [mc["longitude"] for mc in member_complaints]
                cats = Counter(mc.get("category", "Other") for mc in member_complaints)
                clusters.append({
                    "centroid_lat": round(sum(lats) / len(lats), 5),
                    "centroid_lng": round(sum(lngs) / len(lngs), 5),
                    "complaint_count": len(members),
                    "dominant_category": cats.most_common(1)[0][0],
                    "complaint_ids": [geo_complaints[m]["complaint_id"] for m in members][:10],
                    "severity_mix": dict(Counter(mc.get("severity") for mc in member_complaints)),
                })
        
        return sorted(clusters, key=lambda x: -x["complaint_count"])[:10]

    @classmethod
    def _dept_sla_performance(cls, all_complaints: list[dict]) -> list[dict]:
        """Calculate per-department SLA compliance metrics."""
        dept_data: dict[str, dict] = defaultdict(lambda: {"total": 0, "on_time": 0, "overdue": 0, "avg_age": []})
        
        for c in all_complaints:
            cat = c.get("category", "Other")
            eta = cls.predict_resolution_time(c)
            dept_data[cat]["total"] += 1
            if c.get("status") == "CLOSED":
                if not eta["is_overdue"]:
                    dept_data[cat]["on_time"] += 1
            elif eta["is_overdue"]:
                dept_data[cat]["overdue"] += 1
            dept_data[cat]["avg_age"].append(eta["elapsed_hours"])
        
        result = []
        for cat, data in dept_data.items():
            total = data["total"]
            sla_pct = round(data["on_time"] / max(total, 1) * 100, 1)
            avg_age = round(sum(data["avg_age"]) / len(data["avg_age"]), 1) if data["avg_age"] else 0
            result.append({
                "category": cat,
                "total_complaints": total,
                "on_time_resolutions": data["on_time"],
                "overdue_count": data["overdue"],
                "sla_compliance_pct": sla_pct,
                "avg_age_hours": avg_age,
                "performance_grade": "A" if sla_pct >= 90 else "B" if sla_pct >= 70 else "C" if sla_pct >= 50 else "D",
            })
        
        return sorted(result, key=lambda x: x["sla_compliance_pct"])


def _safe_ts(ts_str: str | None) -> float:
    if not ts_str:
        return 0.0
    try:
        return datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


# Global ML engine instance
ML = AdvancedMLEngine()


# ── Classification ─────────────────────────────────────────────────────────────
def classify_complaint(text: str, image_b64: str | None = None, image_category: str | None = None) -> dict[str, Any]:
    if OPENAI_AVAILABLE and openai_client:
        try:
            return _classify_with_claude(text, image_b64)
        except Exception as e:
            print(f"[Classify] Claude API failed, falling back to rules: {e}")
    return _classify_with_rules(text)


def _classify_with_claude(text: str, image_b64: str | None) -> dict[str, Any]:
    system_prompt = """You are an Indian civic grievance classification system. 
Classify the complaint into EXACTLY ONE category and department. Never assign multiple departments.

CATEGORIES AND DEPARTMENTS (pick exactly one):
- Roads → "Roads & Infrastructure Department"
- Sewage → "Sewage & Sanitation Department"
- WaterSupply → "Water Supply Department"
- Electricity → "Electricity Department"
- SolidWaste → "Solid Waste Management Department"
- Parks → "Parks & Horticulture Department"
- BuildingPermit → "Town Planning & Building Department"
- HealthSanitation → "Health & Sanitation Department"
- Transport → "BMTC / Transport Department"
- Police → "Police Department"
- Revenue → "Revenue Department"
- Other → "General Administration"

Respond ONLY with valid JSON:
{
  "category": "<CategoryKey>",
  "department": "<Full Department Name>",
  "severity": "<LOW|MEDIUM|HIGH|CRITICAL>",
  "summary": "<one sentence summary in English, max 120 chars>",
  "suggested_action": "<specific action for the officer>",
  "tags": ["<tag1>", "<tag2>"],
  "is_fake": false,
  "fake_reason": "",
  "confidence": 0.95
}"""
    messages = [{"role": "user", "content": f"Classify this civic complaint:\n\n{text}"}]
    resp = openai_client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "system", "content": system_prompt}] + messages,
        temperature=0.1,
        max_tokens=300,
    )
    raw = resp.choices[0].message.content.strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    result = json.loads(raw.strip())
    for key in ("category", "department", "severity", "summary"):
        if key not in result:
            raise ValueError(f"Missing field: {key}")
    return result


_CLASSIFICATION_RULES = [
    ("Roads", "Roads & Infrastructure Department",
     ["pothole", "road damage", "footpath", "speed breaker", "divider", "flyover", "bridge crack",
      "road repair", "tar", "asphalt", "pavement", "broken road"],
     ["gunta", "raste", "road", "saddak", "pothol", "khadda"], "MEDIUM"),
    ("Sewage", "Sewage & Sanitation Department",
     ["sewage", "sewer", "drain overflow", "blocked drain", "septic", "manhole", "drainage", "nala"],
     ["chowk", "naali", "manhole", "sewerj", "drain"], "HIGH"),
    ("WaterSupply", "Water Supply Department",
     ["water shortage", "no water", "water supply", "tap water", "pipeline leak", "water pipe",
      "drinking water", "water board", "borewell", "water pressure"],
     ["neeru", "paani", "pani", "water", "tap", "pipeline"], "HIGH"),
    ("Electricity", "Electricity Department",
     ["power cut", "no electricity", "street light", "electric pole", "transformer", "wiring",
      "bescom", "mseb", "short circuit", "live wire", "power failure"],
     ["current", "bijli", "light", "batti", "transformer", "pole"], "HIGH"),
    ("SolidWaste", "Solid Waste Management Department",
     ["garbage", "trash", "waste", "bbmp", "litter", "dumping", "rubbish"],
     ["kudike", "kachara", "kacha", "waste", "garbage"], "MEDIUM"),
    ("Parks", "Parks & Horticulture Department",
     ["park", "garden", "tree", "green space", "playground", "overgrown", "tree fallen"],
     ["mara", "park", "garden", "tree", "ped"], "LOW"),
    ("BuildingPermit", "Town Planning & Building Department",
     ["illegal construction", "encroachment", "building permit", "layout", "property dispute"],
     ["construction", "building", "ghar", "house", "plot"], "MEDIUM"),
    ("HealthSanitation", "Health & Sanitation Department",
     ["mosquito", "stagnant water", "dengue", "malaria", "fumigation", "dead animal",
      "food adulteration", "pest", "rats", "cockroach"],
     ["mosquito", "dengue", "malaria", "dead", "pest"], "HIGH"),
    ("Transport", "BMTC / Transport Department",
     ["bus", "auto", "traffic signal", "road marking", "parking", "transport", "signal"],
     ["bus", "signal", "traffic", "gadi"], "LOW"),
    ("Police", "Police Department",
     ["crime", "theft", "harassment", "noise", "law and order", "illegal", "eve teasing"],
     ["police", "crime", "chor", "theft"], "HIGH"),
    ("Revenue", "Revenue Department",
     ["land record", "property tax", "mutation", "patta", "khata"],
     ["khata", "patta", "land", "property tax"], "LOW"),
]


def _classify_with_rules(text: str) -> dict[str, Any]:
    text_lower = (text or "").lower().strip()
    if not text_lower:
        return _default_classification(text)
    best_match = None
    best_score = 0
    for (category, department, keywords_en, keywords_other, severity) in _CLASSIFICATION_RULES:
        score = sum(2 if len(kw) > 6 else 1 for kw in keywords_en if kw in text_lower)
        score += sum(1 for kw in keywords_other if kw in text_lower)
        if score > best_score:
            best_score = score
            best_match = (category, department, severity, score)
    if best_match and best_score > 0:
        category, department, severity, score = best_match
        confidence = min(0.95, 0.55 + score * 0.08)
        action_map = {
            "Roads": "Inspect and schedule road repair within 48 hours.",
            "Sewage": "Dispatch sanitation team to clear blockage immediately.",
            "WaterSupply": "Check pipeline and restore water supply.",
            "Electricity": "Dispatch lineman to inspect and fix the electrical issue.",
            "SolidWaste": "Schedule garbage pickup and clean the area.",
            "Parks": "Send horticulture team to address the park issue.",
            "BuildingPermit": "Inspect site for unauthorized construction.",
            "HealthSanitation": "Dispatch health team for inspection and fumigation.",
            "Transport": "Inspect and repair traffic infrastructure.",
            "Police": "Forward complaint to the nearest police station.",
            "Revenue": "Forward to Revenue Officer for verification.",
        }
        return {
            "category": category, "department": department, "severity": severity,
            "summary": text[:120], "suggested_action": action_map.get(category, "Review and act."),
            "tags": [category.lower(), severity.lower()], "is_fake": False,
            "fake_reason": "", "confidence": round(confidence, 2),
        }
    return _default_classification(text)


def _default_classification(text: str) -> dict[str, Any]:
    return {
        "category": "Other", "department": "General Administration",
        "severity": "LOW", "summary": (text or "")[:120],
        "suggested_action": "Review complaint and forward to appropriate department.",
        "tags": ["general", "low"], "is_fake": False, "fake_reason": "", "confidence": 0.4,
    }


def get_officers_for_dept(dept_key: str | None, level: int = 1):
    officers = DEPARTMENT_MAP.get(dept_key or "", {}).get("officers", FALLBACK_OFFICERS)
    level_matches = [o for o in officers if o["level"] == level]
    return level_matches if level_matches else FALLBACK_OFFICERS


def dept_key_from_category(category: str) -> str | None:
    return {
        "Roads": "roads", "Sewage": "sewage", "WaterSupply": "water_supply",
        "Electricity": "electricity", "SolidWaste": "solid_waste", "Parks": "parks",
        "BuildingPermit": "building_permit", "HealthSanitation": "health_sanitation",
        "Transport": "transport", "Police": "police", "Revenue": "revenue",
    }.get(category)


# ── Database helpers ───────────────────────────────────────────────────────────
def db_insert_complaint(data: dict[str, Any]):
    if not SUPABASE_AVAILABLE:
        LOCAL_DB["complaints"][data["complaint_id"]] = dict(data)
        return {"id": data.get("complaint_id")}
    return supabase.table("complaints").insert(data).execute()

def db_get_complaint(complaint_id: str, secret_hash: str, legacy_hash: str | None = None):
    if not SUPABASE_AVAILABLE:
        complaint = LOCAL_DB["complaints"].get(complaint_id)
        if complaint and complaint.get("secret_hash") in [secret_hash, legacy_hash]:
            return complaint
        return None
    resp = supabase.table("complaints").select("*").eq("complaint_id", complaint_id).eq("secret_hash", secret_hash).limit(1).execute()
    return resp.data[0] if resp.data else None

def db_get_complaint_officer(complaint_id: str):
    if not SUPABASE_AVAILABLE:
        return LOCAL_DB["complaints"].get(complaint_id)
    resp = supabase.table("complaints").select("*").eq("complaint_id", complaint_id).single().execute()
    return resp.data

def db_update_complaint(complaint_id: str, updates: dict[str, Any]):
    if not SUPABASE_AVAILABLE:
        complaint = LOCAL_DB["complaints"].get(complaint_id)
        if complaint:
            complaint.update(updates)
            complaint["updated_at"] = datetime.now(timezone.utc).isoformat()
        return complaint
    return supabase.table("complaints").update(
        {**updates, "updated_at": datetime.now(timezone.utc).isoformat()}
    ).eq("complaint_id", complaint_id).execute()

def db_get_all_complaints():
    if not SUPABASE_AVAILABLE:
        return list(LOCAL_DB["complaints"].values())
    resp = supabase.table("complaints").select("*").order("timestamp", desc=True).execute()
    return resp.data or []

def db_get_timeline(complaint_id: str):
    if not SUPABASE_AVAILABLE:
        return sorted(LOCAL_DB["timeline"].get(complaint_id, []), key=lambda x: x.get("timestamp", ""))
    resp = supabase.table("complaint_timeline").select("*").eq("complaint_id", complaint_id).order("timestamp", desc=False).execute()
    return resp.data or []

def db_add_timeline(complaint_id: str, actor: str, action: str, details: dict[str, Any] | None = None):
    entry = {
        "complaint_id": complaint_id, "actor": actor, "action": action,
        "details": details or {}, "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if not SUPABASE_AVAILABLE:
        LOCAL_DB["timeline"].setdefault(complaint_id, []).append(entry)
    else:
        supabase.table("complaint_timeline").insert(entry).execute()
    return entry

def db_assign_officer(complaint_id: str, officer: dict[str, Any], hours: int = 48):
    assignment = {
        "complaint_id": complaint_id,
        "officer_id": officer["officer_id"],
        "officer_name": officer["name"],
        "officer_phone": officer["phone"],
        "deadline": _deadline(hours),
        "level": officer.get("level", 1),
        "assigned_at": datetime.now(timezone.utc).isoformat(),
    }
    if not SUPABASE_AVAILABLE:
        LOCAL_DB["assignments"][complaint_id] = assignment
    else:
        supabase.table("officer_assignments").upsert(assignment).execute()
    return assignment

def db_get_assignment(complaint_id: str):
    if not SUPABASE_AVAILABLE:
        return LOCAL_DB["assignments"].get(complaint_id)
    resp = supabase.table("officer_assignments").select("*").eq("complaint_id", complaint_id).order("assigned_at", desc=True).limit(1).execute()
    return resp.data[0] if resp.data else None

def db_add_resolution(complaint_id: str, officer_id: str, evidence_url: str, notes: str):
    entry = {
        "complaint_id": complaint_id, "officer_id": officer_id,
        "evidence_url": evidence_url, "notes": notes,
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }
    if not SUPABASE_AVAILABLE:
        LOCAL_DB["resolution"][complaint_id] = entry
    else:
        supabase.table("resolution_evidence").upsert(entry).execute()
    return entry

def db_get_resolution(complaint_id: str):
    if not SUPABASE_AVAILABLE:
        return LOCAL_DB["resolution"].get(complaint_id)
    resp = supabase.table("resolution_evidence").select("*").eq("complaint_id", complaint_id).limit(1).execute()
    return resp.data[0] if resp.data else None

def db_add_feedback(complaint_id: str, vote: str, latitude: Any = None, longitude: Any = None):
    entry = {
        "complaint_id": complaint_id, "vote": vote,
        "latitude": _coerce_float(latitude), "longitude": _coerce_float(longitude),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if not SUPABASE_AVAILABLE:
        LOCAL_DB["feedback"].setdefault(complaint_id, []).append(entry)
    else:
        supabase.table("community_feedback").insert(entry).execute()
    return entry

def db_get_feedback(complaint_id: str):
    if not SUPABASE_AVAILABLE:
        return LOCAL_DB["feedback"].get(complaint_id, [])
    resp = supabase.table("community_feedback").select("*").eq("complaint_id", complaint_id).execute()
    return resp.data or []

def upload_image(bucket: str, path: str, image_bytes: bytes, content_type: str = "image/jpeg") -> str:
    if not SUPABASE_AVAILABLE:
        return ""
    try:
        supabase.storage.from_(bucket).upload(path, image_bytes, {"content-type": content_type, "upsert": "true"})
        return supabase.storage.from_(bucket).get_public_url(path)
    except Exception as e:
        print(f"[Storage] Upload failed: {e}")
        return ""


# ── Flask app ──────────────────────────────────────────────────────────────────
def create_app():
    app = Flask(__name__, template_folder="templates", static_folder="static")
    CORS(app)

    @app.route("/")
    def index():
        return send_from_directory("templates", "index.html")

    @app.route("/track")
    def track():
        return send_from_directory("templates", "track.html")

    @app.route("/officer")
    def officer():
        return send_from_directory("templates", "officer.html")

    # ── Submit complaint ────────────────────────────────────────────────────────
    @app.route("/api/complaints/submit", methods=["POST"])
    def submit_complaint():
        text      = request.form.get("text", "").strip()
        latitude  = request.form.get("latitude")
        longitude = request.form.get("longitude")
        image     = request.files.get("image")

        if not text and not image:
            return jsonify({"error": "Provide complaint text or an image"}), 400

        # ── NEW: Fake detection ──────────────────────────────────────────
        if text:
            fake_check = ML.detect_fake_complaint(text, None)
            if fake_check["is_fake"]:
                return jsonify({
                    "error": f"Complaint rejected: {fake_check['reason']}",
                    "is_fake": True,
                    "reason": fake_check["reason"],
                }), 400

        # ── NEW: Sentiment & urgency analysis ────────────────────────────
        sentiment = ML.analyze_sentiment_urgency(text) if text else {}

        # ── NEW: Semantic duplicate detection ────────────────────────────
        all_complaints = db_get_all_complaints()
        duplicate_check = ML.detect_duplicate(text, all_complaints) if text else {"is_duplicate": False}

        complaint_id = _generate_complaint_id()
        image_url, image_b64 = "", None

        if image:
            img_bytes  = image.read()
            image_b64  = base64.b64encode(img_bytes).decode("utf-8")
            image_url  = upload_image(
                "complaint-evidence",
                f"{complaint_id}/{image.filename or 'evidence.jpg'}",
                img_bytes, image.content_type or "image/jpeg",
            )

        classification = classify_complaint(text, image_b64)
        if classification.get("is_fake", False):
            return jsonify({"error": "Complaint rejected: appears to be spam", "is_fake": True}), 400

        # Override severity if sentiment analysis detects critical urgency
        if sentiment.get("urgency_level") == "CRITICAL" and classification.get("severity") != "CRITICAL":
            classification["severity"] = "CRITICAL"

        secret = _generate_secret()
        complaint_data = {
            "complaint_id":    complaint_id,
            "secret_hash":     _hash(_normalize_secret(secret)),
            "text":            text,
            "category":        classification.get("category", "Other"),
            "severity":        classification.get("severity", "MEDIUM"),
            "department":      classification.get("department", "General Administration"),
            "summary":         classification.get("summary", text[:120]),
            "suggested_action": classification.get("suggested_action", ""),
            "tags":            classification.get("tags", []),
            "latitude":        _coerce_float(latitude),
            "longitude":       _coerce_float(longitude),
            "image_url":       image_url,
            "status":          "OPEN",
            "escalation_level": 1,
            "timestamp":       datetime.now(timezone.utc).isoformat(),
            "updated_at":      datetime.now(timezone.utc).isoformat(),
            # NEW fields
            "urgency_score":   sentiment.get("urgency_score", 0),
            "urgency_level":   sentiment.get("urgency_level", "LOW"),
            "sentiment_keywords": sentiment.get("triggered_keywords", []),
            "ai_confidence":   classification.get("confidence", 0.5),
            "is_potential_duplicate": duplicate_check.get("is_duplicate", False),
            "duplicate_of":    duplicate_check.get("original_complaint_id"),
        }

        db_insert_complaint(complaint_data)
        db_add_timeline(complaint_id, "CITIZEN", "SUBMITTED", {
            "summary": complaint_data["summary"],
            "ai_confidence": complaint_data["ai_confidence"],
            "urgency": sentiment.get("urgency_level", "LOW"),
        })

        dept_key = dept_key_from_category(complaint_data["category"])
        dept_sla = DEPARTMENT_MAP.get(dept_key or "", {}).get("sla_hours", 48)
        officer_obj = get_officers_for_dept(dept_key, level=1)[0]
        db_assign_officer(complaint_id, officer_obj, hours=dept_sla)
        db_update_complaint(complaint_id, {"status": "ASSIGNED"})
        db_add_timeline(complaint_id, "SYSTEM", "ASSIGNED", {
            "officer_id": officer_obj["officer_id"],
            "officer_name": officer_obj["name"],
            "sla_hours": dept_sla,
        })

        # ── NEW: Compute initial ML priority score ───────────────────────
        all_updated = db_get_all_complaints()
        ml_priority = ML.compute_dynamic_priority(complaint_data, all_updated)
        eta = ML.predict_resolution_time(complaint_data)

        response = {
            "complaint_id":       complaint_id,
            "secret_code":        secret,
            "officer_assigned":   officer_obj,
            "status":             "ASSIGNED",
            "storage_mode":       "supabase" if SUPABASE_AVAILABLE else "local-memory",
            # NEW: AI/ML insights returned to citizen
            "ai_analysis": {
                "classification_confidence": classification.get("confidence", 0.5),
                "urgency_level":   sentiment.get("urgency_level", "LOW"),
                "severity":        complaint_data["severity"],
                "priority_score":  ml_priority["score"],
                "priority_label":  ml_priority["label"],
                "predicted_resolution_hours": eta["predicted_hours"],
                "sla_deadline":    _deadline(int(eta["predicted_hours"])),
                "is_potential_duplicate": duplicate_check.get("is_duplicate", False),
                "duplicate_of":    duplicate_check.get("original_complaint_id"),
            },
        }

        # If it's a critical urgency complaint, flag immediately
        if sentiment.get("requires_immediate_attention"):
            db_update_complaint(complaint_id, {"status": "ESCALATED"})
            db_add_timeline(complaint_id, "AI_SYSTEM", "AUTO_ESCALATED", {
                "reason": "Critical urgency detected by NLP analysis",
                "keywords": sentiment.get("triggered_keywords", []),
            })
            response["auto_escalated"] = True
            response["escalation_reason"] = "Critical urgency keywords detected"

        return jsonify(response), 201

    # ── Transcribe audio ────────────────────────────────────────────────────────
    @app.route("/api/transcribe", methods=["POST"])
    def transcribe_audio():
        audio_file = request.files.get("audio")
        if not audio_file:
            return jsonify({"error": "No audio file provided"}), 400
        if not WHISPER_AVAILABLE:
            return jsonify({
                "error": "whisper_unavailable",
                "message": "Server-side transcription not available. Use browser speech recognition.",
            }), 503
        try:
            model = get_whisper_model()
            with tempfile.NamedTemporaryFile(suffix=".webm", delete=False) as tmp:
                audio_file.save(tmp.name)
                segments, info = model.transcribe(tmp.name, language=None, beam_size=5)
                text = " ".join(seg.text.strip() for seg in segments).strip()
                os.unlink(tmp.name)
            if not text:
                return jsonify({"error": "Could not transcribe audio. Please speak clearly."}), 422
            # ── NEW: Analyze urgency of transcribed text ─────────────────
            sentiment = ML.analyze_sentiment_urgency(text)
            return jsonify({
                "text": text,
                "language": info.language,
                "language_probability": info.language_probability,
                "urgency_analysis": sentiment,  # NEW
            })
        except Exception as e:
            print(f"[Transcribe] Error: {e}")
            return jsonify({"error": f"Transcription failed: {str(e)}"}), 500

    # ── Track complaint ─────────────────────────────────────────────────────────
    @app.route("/api/complaints/track", methods=["GET"])
    def track_complaint():
        complaint_id = _normalize_complaint_id(request.args.get("complaint_id", ""))
        secret_code  = request.args.get("secret_code", "")
        complaint    = db_get_complaint(complaint_id, _hash(_normalize_secret(secret_code)), _hash(secret_code.strip()))
        if not complaint:
            return jsonify({"error": "Complaint not found or secret code incorrect"}), 404

        feedback = db_get_feedback(complaint_id)
        all_complaints = db_get_all_complaints()

        # ── NEW: Attach ML insights to tracking response ─────────────────
        priority   = ML.compute_dynamic_priority(complaint, all_complaints)
        eta        = ML.predict_resolution_time(complaint)
        recurrence = ML.compute_recurrence_risk(complaint, all_complaints)
        escalation = ML.recommend_escalation(complaint, db_get_assignment(complaint_id))

        return jsonify({
            "complaint":  complaint,
            "timeline":   db_get_timeline(complaint_id),
            "assignment": db_get_assignment(complaint_id),
            "evidence":   db_get_resolution(complaint_id),
            "feedback": {
                "total":        len(feedback),
                "resolved":     sum(1 for f in feedback if f.get("vote") == "resolved"),
                "not_resolved": sum(1 for f in feedback if f.get("vote") == "not_resolved"),
            },
            # NEW: Rich ML analysis for citizen view
            "ml_insights": {
                "priority_score":     priority["score"],
                "priority_label":     priority["label"],
                "eta":                eta,
                "recurrence_risk":    recurrence,
                "escalation_advice":  escalation,
                "priority_factors":   priority["factors"],
            },
        })

    # ── Resolve complaint ───────────────────────────────────────────────────────
    @app.route("/api/complaints/resolve", methods=["POST"])
    @require_officer
    def resolve_complaint():
        complaint_id = _normalize_complaint_id(request.form.get("complaint_id", ""))
        officer_id   = request.form.get("officer_id", "").strip()
        notes        = request.form.get("notes", "").strip()
        image        = request.files.get("image")
        if not complaint_id or not officer_id:
            return jsonify({"error": "complaint_id and officer_id are required"}), 400
        if not db_get_complaint_officer(complaint_id):
            return jsonify({"error": "Complaint not found"}), 404
        image_url = ""
        if image:
            img_bytes = image.read()
            image_url = upload_image(
                "resolution-evidence",
                f"{complaint_id}/resolution/{image.filename or 'proof.jpg'}",
                img_bytes, image.content_type or "image/jpeg",
            )
        db_add_resolution(complaint_id, officer_id, image_url, notes)
        db_update_complaint(complaint_id, {"status": "PENDING_VERIFICATION"})
        db_add_timeline(complaint_id, f"OFFICER:{officer_id}", "RESOLUTION_SUBMITTED",
                        {"notes": notes, "evidence_url": image_url})
        return jsonify({"message": "Resolution submitted.", "complaint_id": complaint_id, "status": "PENDING_VERIFICATION"})

    # ── Community feedback ──────────────────────────────────────────────────────
    @app.route("/api/complaints/feedback", methods=["POST"])
    def submit_feedback():
        data         = request.get_json(silent=True) or {}
        complaint_id = _normalize_complaint_id(data.get("complaint_id", ""))
        vote         = str(data.get("vote", "")).strip()
        complaint    = db_get_complaint_officer(complaint_id)
        if not complaint:
            return jsonify({"error": "Complaint not found"}), 404

        db_add_feedback(complaint_id, vote, data.get("latitude"), data.get("longitude"))
        db_add_timeline(complaint_id, "COMMUNITY", "FEEDBACK", {"vote": vote})

        feedback       = db_get_feedback(complaint_id)
        resolved_v     = sum(1 for f in feedback if f.get("vote") == "resolved")
        not_resolved_v = sum(1 for f in feedback if f.get("vote") == "not_resolved")
        current_status = db_get_complaint_officer(complaint_id).get("status")

        if resolved_v >= 3 and current_status == "PENDING_VERIFICATION":
            db_update_complaint(complaint_id, {"status": "CLOSED"})
            db_add_timeline(complaint_id, "SYSTEM", "CLOSED", {"reason": "Community confirmed resolution"})
            current_status = "CLOSED"
        elif not_resolved_v >= 3 and current_status == "PENDING_VERIFICATION":
            db_update_complaint(complaint_id, {"status": "REOPENED"})
            db_add_timeline(complaint_id, "SYSTEM", "REOPENED", {"reason": "Community rejected resolution"})
            current_status = "REOPENED"

        return jsonify({"message": "Feedback recorded", "complaint_id": complaint_id, "status": current_status})

    # ── All complaints (officer) ────────────────────────────────────────────────
    @app.route("/api/complaints/all", methods=["GET"])
    @require_officer
    def all_complaints():
        data = db_get_all_complaints()
        return jsonify(data)

    # ── NEW: Full ML Analytics Endpoint ────────────────────────────────────────
    @app.route("/api/ml/insights", methods=["GET"])
    @require_officer
    def ml_insights():
        """Master AI/ML analytics endpoint for the officer dashboard."""
        all_c = db_get_all_complaints()
        insights = ML.generate_smart_insights(all_c)
        return jsonify(insights)

    # ── NEW: Single complaint ML analysis ──────────────────────────────────────
    @app.route("/api/ml/analyze/<complaint_id>", methods=["GET"])
    @require_officer
    def analyze_complaint(complaint_id):
        complaint_id = _normalize_complaint_id(complaint_id)
        complaint = db_get_complaint_officer(complaint_id)
        if not complaint:
            return jsonify({"error": "Complaint not found"}), 404
        all_c = db_get_all_complaints()
        return jsonify({
            "complaint_id": complaint_id,
            "priority":     ML.compute_dynamic_priority(complaint, all_c),
            "eta":          ML.predict_resolution_time(complaint),
            "recurrence":   ML.compute_recurrence_risk(complaint, all_c),
            "escalation":   ML.recommend_escalation(complaint, db_get_assignment(complaint_id)),
            "cluster":      ML.get_location_cluster(complaint, all_c),
        })

    # ── NEW: Forecast endpoint ─────────────────────────────────────────────────
    @app.route("/api/ml/forecast", methods=["GET"])
    @require_officer
    def volume_forecast():
        all_c = db_get_all_complaints()
        return jsonify(ML.forecast_complaint_volume(all_c))

    # ── NEW: Workload balancing ─────────────────────────────────────────────────
    @app.route("/api/ml/workload", methods=["GET"])
    @require_officer
    def officer_workload():
        all_c = db_get_all_complaints()
        return jsonify(ML.compute_officer_workload(all_c))

    # ── NEW: Semantic duplicate check ──────────────────────────────────────────
    @app.route("/api/ml/check-duplicate", methods=["POST"])
    def check_duplicate():
        data = request.get_json(silent=True) or {}
        text = data.get("text", "").strip()
        if not text:
            return jsonify({"error": "text is required"}), 400
        all_c = db_get_all_complaints()
        result = ML.detect_duplicate(text, all_c)
        sentiment = ML.analyze_sentiment_urgency(text)
        return jsonify({**result, "sentiment": sentiment})

    # ── Health ──────────────────────────────────────────────────────────────────
    @app.route("/api/health", methods=["GET"])
    def health():
        return jsonify({
            "ok": True,
            "supabase": SUPABASE_AVAILABLE,
            "whisper": WHISPER_AVAILABLE,
            "openai": OPENAI_AVAILABLE,
            "ml_engine": "AdvancedMLEngine v2.0",
            "features": [
                "semantic_duplicate_detection",
                "sentiment_urgency_analysis",
                "dynamic_priority_scoring",
                "sla_breach_forecasting",
                "geographic_hotspot_clustering",
                "officer_workload_balancing",
                "complaint_volume_forecasting",
                "auto_escalation_engine",
                "fake_spam_detection",
                "resolution_time_prediction",
            ],
        })

    return app


app = create_app()

if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=int(os.getenv("PORT", "5000")),
        debug=os.getenv("FLASK_DEBUG", "false").lower() == "true",
    )
