"""Product admin blueprint (/api/admin).

The in-house replacement for the portfolio auth service's admin panel, scoped to
PRODUCT operations only (users, usage/quota, feedback, resumes, tailoring,
applications, interview-prep, activity). Portfolio-only admin (ephemeral
environments / infra) is intentionally dropped.

Every route is gated by @admin_required (users.is_admin, plus a seed allowlist
for fresh databases). Reads existing collections — no schema changes.
"""
import logging
import functools
import re
from datetime import datetime, timezone, timedelta

from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity

from utils.db_connect import DBConnect
from services import usage_service
from services import admin_metrics_service as ops
from services import stripe_service as billing

admin_bp = Blueprint("admin", __name__)
logger = logging.getLogger(__name__)

ADMIN_EMAILS = {"harshith@aithrex.tech", "mannesiddardha@gmail.com"}
FEEDBACK_STATUSES = {"open", "responded", "resolved"}


def _db():
    return DBConnect().get_db()


def _now():
    return datetime.now(timezone.utc)


def _iso(v):
    if not hasattr(v, "isoformat"):
        return None
    s = v.isoformat()
    return s if s.endswith("Z") or "+" in s else s + "Z"


def _is_admin(email: str) -> bool:
    if email in ADMIN_EMAILS:
        return True
    doc = _db().users.find_one({"email": email}, {"is_admin": 1})
    return bool(doc and doc.get("is_admin"))


def admin_required(fn):
    @functools.wraps(fn)
    @jwt_required()
    def wrapper(*args, **kwargs):
        email = get_jwt_identity()
        if not _is_admin(email):
            return jsonify({"error": "forbidden", "message": "Admin access required."}), 403
        return fn(*args, **kwargs)
    return wrapper


# ------------------------------------------------------------------
# Ops cockpit (§6.9) — health, redacted-by-default users, content ratings,
# audited PII reveal, per-user entitlement overrides.
# ------------------------------------------------------------------
@admin_bp.route("/ops/health", methods=["GET"])
@admin_required
def ops_health():
    try:
        hours = int(request.args.get("window_hours", 24))
    except (TypeError, ValueError):
        hours = 24
    return jsonify(ops.ops_health(hours)), 200


@admin_bp.route("/ops/tech-feed", methods=["GET"])
@admin_required
def ops_tech_feed():
    """Read-only tech-feed operations. Aggregate counts only; no PII."""
    return jsonify(ops.tech_feed_ops()), 200


@admin_bp.route("/ops/browser-radar", methods=["GET"])
@admin_required
def ops_browser_radar():
    """Listings received from browsers, per account and day. `?days=` 1 to 30."""
    from services import browser_radar_service as radar
    return jsonify(radar.uploads_summary(request.args.get("days", 7))), 200


@admin_bp.route("/ops/user-search", methods=["GET"])
@admin_required
def ops_user_search():
    return jsonify(ops.user_search(request.args.get("q", ""))), 200


@admin_bp.route("/ops/user/<path:email>", methods=["GET"])
@admin_required
def ops_user_detail(email):
    unredact = request.args.get("unredact") in ("1", "true", "yes")
    return jsonify(ops.user_detail(email, redact=not unredact, actor=get_jwt_identity())), 200


# --- Email delivery diagnostics -------------------------------------------
# `/auth/request-password-reset` answers "ok" whether or not the mail actually
# went out (deliberately — it must not leak which addresses have accounts). That
# makes a broken provider indistinguishable from a happy path from the outside,
# so these three admin-only routes are where "the reset email never arrived"
# gets answered: what the config is, what the provider says, and un-suppressing
# an address that a past bounce/complaint parked on the deny list.
@admin_bp.route("/ops/email-health", methods=["GET"])
@admin_required
def ops_email_health():
    from services import email_service
    email = (request.args.get("email") or "").strip().lower()
    payload = email_service.diagnose(email)
    if email:
        user = _db().users.find_one({"email": email}, {"auth_providers": 1, "password_hash": 1, "is_deleted": 1})
        payload["account_exists"] = bool(user)
        payload["account_has_password"] = bool(user and user.get("password_hash"))
        payload["account_providers"] = (user or {}).get("auth_providers", [])
        payload["account_closed"] = bool(user and user.get("is_deleted"))
        # A reset mail is only ever attempted for an address that resolves to a
        # user, so "no token rows" means the lookup missed, not that mail failed.
        payload["reset_tokens_issued"] = _db().password_reset_tokens.count_documents({"user_email": email})
        last = _db().password_reset_tokens.find_one({"user_email": email}, sort=[("created_at", -1)])
        payload["last_reset_token_at"] = _iso((last or {}).get("created_at"))
        payload["last_reset_token_used"] = bool((last or {}).get("used"))
    return jsonify(payload), 200


@admin_bp.route("/ops/email-test", methods=["POST"])
@admin_required
def ops_email_test():
    from services import email_service
    d = request.get_json(force=True, silent=True) or {}
    to = (d.get("email") or get_jwt_identity() or "").strip().lower()
    if not to:
        return jsonify({"error": "email is required"}), 400
    res = email_service.send_test(to, ignore_suppression=bool(d.get("ignore_suppression")))
    logger.info("[ops] email-test to=%s sent=%s error=%s", to, res.get("sent"), res.get("error"))
    return jsonify(res), (200 if res.get("sent") else 502)


@admin_bp.route("/ops/email-unsuppress", methods=["POST"])
@admin_required
def ops_email_unsuppress():
    from services import email_suppression
    d = request.get_json(force=True, silent=True) or {}
    to = (d.get("email") or "").strip().lower()
    if not to:
        return jsonify({"error": "email is required"}), 400
    email_suppression.remove_suppression(to)
    logger.info("[ops] email-unsuppress email=%s actor=%s", to, get_jwt_identity())
    return jsonify({"ok": True, "email": to, "suppressed": email_suppression.is_suppressed(to)}), 200


@admin_bp.route("/ops/content-samples", methods=["GET"])
@admin_required
def ops_content_samples():
    return jsonify(ops.content_samples(request.args.get("kind", ""))), 200


@admin_bp.route("/ops/rate-sample", methods=["POST"])
@admin_required
def ops_rate_sample():
    d = request.get_json(force=True, silent=True) or {}
    res = ops.rate_sample(d.get("kind"), d.get("sample_id"), d.get("rating"), get_jwt_identity(), d.get("notes"))
    return jsonify(res), (200 if res.get("ok") else 400)


@admin_bp.route("/ops/plan-distribution", methods=["GET"])
@admin_required
def ops_plan_distribution():
    return jsonify(ops.plan_distribution()), 200


@admin_bp.route("/ops/quota-breaches", methods=["GET"])
@admin_required
def ops_quota_breaches():
    return jsonify(ops.quota_breaches()), 200


@admin_bp.route("/ops/audit", methods=["GET"])
@admin_required
def ops_audit():
    return jsonify({"audit": ops.recent_audit()}), 200


@admin_bp.route("/ops/override/<path:email>", methods=["GET"])
@admin_required
def ops_get_override(email):
    return jsonify(billing.get_override(email)), 200


@admin_bp.route("/ops/override/<path:email>", methods=["PUT"])
@admin_required
def ops_set_override(email):
    d = request.get_json(force=True, silent=True) or {}
    res = billing.set_override(email, d.get("overrides"), actor=get_jwt_identity())
    return jsonify(res), (400 if res.get("error") else 200)


# ---------------------------------------------------------------------------
# Guest Onboarding runtime config (platform_config._id="guest_onboarding")
# ---------------------------------------------------------------------------
# The admin tailoring-control surface for the guest funnel: quotas, score
# threshold, circuit breaker, retention — all editable at runtime, no deploy.
# Validation (types + sane bounds) lives in platform_config_service so the
# route stays thin. PUT writes audit fields (updated_at/updated_by).
@admin_bp.route("/guest-config", methods=["GET"])
@admin_required
def guest_config_get():
    from services import platform_config_service as pconfig
    from services.guest_service import guest_onboarding_env_enabled

    cfg = pconfig.get_guest_config(force_refresh=True)
    cfg["updated_at"] = _iso(cfg.get("updated_at"))
    # Surface the env kill-switch state so the admin UI can explain why the
    # feature is off even when the runtime `enabled` knob is on.
    cfg["env_flag_enabled"] = guest_onboarding_env_enabled()
    return jsonify(cfg), 200


@admin_bp.route("/guest-config", methods=["PUT"])
@admin_required
def guest_config_put():
    from services import platform_config_service as pconfig
    from services.guest_service import guest_onboarding_env_enabled

    body = request.get_json(force=True, silent=True) or {}
    clean, errors = pconfig.validate_guest_config_patch(body)
    if errors:
        return jsonify({"error": "invalid_config", "fields": errors}), 400
    if not clean:
        return jsonify({"error": "invalid_config", "fields": {"_body": "No valid keys provided"}}), 400
    cfg = pconfig.update_guest_config(clean, updated_by=get_jwt_identity())
    cfg["updated_at"] = _iso(cfg.get("updated_at"))
    cfg["env_flag_enabled"] = guest_onboarding_env_enabled()
    logger.info("guest-config updated by %s: keys=%s", get_jwt_identity(), sorted(clean.keys()))
    return jsonify(cfg), 200


@admin_bp.route("/guest-retention-cleanup", methods=["POST"])
@admin_required
def guest_retention_cleanup():
    """Admin-invokable guest retention sweep (spec v2 §guest_retention_cleanup).

    Enqueues the async `guest_retention_cleanup` job on the resume Lambda
    (invoke_async rewrites -auth- → -resume-; long work never runs inline —
    invariant #2). Deletes ONLY expired UNCLAIMED guest data per the runtime
    `retention_days` knob (0 = keep forever → the job reports skipped).
    EventBridge also fires this daily via the `guest_retention` schedule.
    Poll the result at GET /api/resume/job/<job_id>.
    """
    try:
        from services.resume_service import get_resume_service, ResumeService

        job_id = get_resume_service().create_job(
            "guest_retention_cleanup", {}, user_email=get_jwt_identity()
        )
        ResumeService.invoke_async(job_id, "guest_retention_cleanup", {})
        logger.info("guest retention cleanup enqueued by %s", get_jwt_identity())
        return jsonify({"job_id": job_id}), 202
    except Exception as e:
        logger.error("guest retention cleanup enqueue failed: %s", e)
        return jsonify({"error": "Failed to start retention cleanup"}), 500


# ---------------------------------------------------------------------------
# A failed tracker read is unavailable, never an empty pipeline.
def _pipelines(emails=None):
    try:
        return ops.tracker_pipelines(emails)
    except Exception:
        logger.exception("Unable to read admin application counts")
        return {}


def _sign_ins(db, now):
    """One last_login per account. A sign-in does not establish live presence."""
    windows = {"24h": 1, "7d": 7, "30d": 30}
    # One scan independent of the registration-sorted directory page. Only
    # eight identities leave Mongo, even when the counts cover many accounts.
    facets = {
        key: [{"$match": {"last_login": {"$gte": now - timedelta(days=days)}}},
              {"$count": "n"}]
        for key, days in windows.items()
    }
    facets["latest"] = [{"$sort": {"last_login": -1, "_id": -1}}, {"$limit": 8}]
    report = next(db.users.aggregate([
        {"$match": {"last_login": {"$type": "date", "$lte": now},
                    "email": {"$type": "string", "$ne": ""}, "is_deleted": {"$ne": True}}},
        {"$project": {"email": 1, "name": 1, "last_login": 1}},
        {"$facet": facets},
    ]))
    return {
        "measured_at": _iso(now),
        "accounts": {key: report[key][0]["n"] if report[key] else 0 for key in windows},
        "latest": [{"email": row["email"], "name": row.get("name"),
                    "last_login": _iso(row["last_login"])} for row in report["latest"]],
    }


# Stats
# ---------------------------------------------------------------------------
@admin_bp.route("/stats", methods=["GET"])
@admin_required
def stats():
    db = _db()
    now = _now()
    d7, d30 = now - timedelta(days=7), now - timedelta(days=30)

    def _safe(fn, default=0):
        try:
            return fn()
        except Exception as e:
            logger.warning("admin stat failed: %s", e)
            return default

    total_users = _safe(lambda: db.users.count_documents({}))
    users_7d = _safe(lambda: db.users.count_documents({"created_at": {"$gte": d7}}))
    users_30d = _safe(lambda: db.users.count_documents({"created_at": {"$gte": d30}}))

    # Resume Platform v3: base uploads live in resume_assets; generated files
    # are the rendered version files on tailoring_records.
    total_base = _safe(lambda: db.resume_assets.count_documents({"owner_type": "user"}))
    legacy_gen = _safe(lambda: db.tailoring_records.count_documents(
        {"versions.files.pdf.s3_key": {"$exists": True}}))
    total_parsed = _safe(lambda: db.resume_assets.count_documents(
        {"owner_type": "user", "parse_status": "parsed"}))

    sessions = {"deleted": {"$ne": True}, "source": {"$ne": "pipeline_stub"}}
    total_tailoring = _safe(lambda: db.tailoring_records.count_documents(sessions))
    tailoring_7d = _safe(lambda: db.tailoring_records.count_documents({**sessions, "created_at": {"$gte": d7}}))
    tailoring_30d = _safe(lambda: db.tailoring_records.count_documents({**sessions, "created_at": {"$gte": d30}}))

    def _versions():
        cur = db.tailoring_records.aggregate([
            {"$project": {"n": {"$size": {"$ifNull": ["$versions", []]}}}},
            {"$group": {"_id": None, "total": {"$sum": "$n"}}},
        ])
        for row in cur:
            return int(row.get("total", 0))
        return 0

    pipeline = _pipelines().get(None)
    total_prep = _safe(lambda: db.tailoring_records.count_documents({"interview_prep": {"$exists": True, "$ne": None}}))

    return jsonify({
        "total_users": total_users,
        "sign_ins": _safe(lambda: _sign_ins(db, now), default=None),
        "users_7d": users_7d,
        "users_30d": users_30d,
        "total_parsed_resumes": total_parsed,
        "total_base_resumes": total_base,
        "legacy_generated_resumes": legacy_gen,
        "total_tailoring_sessions": total_tailoring,
        "tailoring_7d": tailoring_7d,
        "tailoring_30d": tailoring_30d,
        "total_versions": _safe(_versions),
        "cached_pdf_files": 0,
        "cached_docx_files": 0,
        "pipeline": pipeline,
        "total_applications": pipeline["total"] if pipeline else None,
        "applications_by_status": pipeline["by_status"] if pipeline else None,
        "total_interview_prep_packs": total_prep,
    }), 200


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------
@admin_bp.route("/users", methods=["GET"])
@admin_required
def users():
    db = _db()
    query = {"email": {"$type": "string", "$ne": ""}}
    text = request.args.get("q", "").strip()[:200]
    if text:
        query["$or"] = [{key: {"$regex": re.escape(text), "$options": "i"}}
                        for key in ("name", "email", "role")]
    fields = {k: 1 for k in ("email", "name", "role", "sector", "created_at", "last_login",
                             "last_login_ip", "login_attempts", "daily_tailor_limit", "plan")}
    docs = list(db.users.find(query, fields).sort([("created_at", -1), ("_id", -1)]).limit(1001))
    has_more = len(docs) > 1000
    docs = docs[:1000]
    emails = [d["email"] for d in docs if d.get("email")]
    today = usage_service.get_today_usage_for_users(emails) if emails else {}

    out = []
    pipelines = _pipelines(emails)
    counts = ops.user_resume_counts(emails)
    for d in docs:
        email = d.get("email")
        metrics = counts.get(email, {})
        custom = d.get("daily_tailor_limit")
        out.append({
            "id": str(d.get("_id")),
            "email": email,
            "name": d.get("name"),
            "role": d.get("role"),
            "sector": d.get("sector"),
            "created_at": _iso(d.get("created_at")),
            "last_login": _iso(d.get("last_login")),
            "last_login_ip": d.get("last_login_ip"),
            "login_attempts": int(d.get("login_attempts", 0)),
            "pipeline": pipelines.get(email),
            "base_resumes": metrics.get("base", 0),
            "generated_resumes": metrics.get("generated", 0),
            "tailoring_sessions": metrics.get("sessions", 0),
            "has_parsed_resume": bool(metrics.get("parsed")),
            "daily_tailor_limit_custom": custom if isinstance(custom, int) else None,
            "daily_tailor_limit_effective": usage_service.limit_for_user_doc(d),
            "tailored_today": today.get(email, 0),
            "plan": d.get("plan") or "free",
        })
    return jsonify({"users": out, "has_more": has_more, "default_daily_limit": usage_service.DEFAULT_DAILY_LIMIT}), 200


@admin_bp.route("/user/<path:email>/quota", methods=["PATCH"])
@admin_required
def update_quota(email):
    data = request.get_json(force=True, silent=True) or {}
    limit = data.get("daily_tailor_limit")
    if limit is not None and (not isinstance(limit, int) or limit < 0):
        return jsonify({"error": "daily_tailor_limit must be a non-negative integer or null"}), 400
    usage_service.set_user_limit(email, limit if limit is not None else -1)
    today = usage_service.get_today_usage_for_users([email]).get(email, 0)
    user = _db().users.find_one({"email": email}, {"daily_tailor_limit": 1})
    custom = (user or {}).get("daily_tailor_limit")
    return jsonify({
        "email": email,
        "daily_tailor_limit_custom": custom if isinstance(custom, int) else None,
        "daily_tailor_limit_effective": usage_service.get_user_limit(email),
        "tailored_today": today,
    }), 200


@admin_bp.route("/user/<path:email>", methods=["GET"])
@admin_required
def user_detail(email):
    # This legacy route returns full PII; audit every reveal so it can't bypass the
    # §6.9 audited-access control (admins are trusted, but access is attributable).
    try:
        ops.write_audit(get_jwt_identity(), "view_user_pii", email)
    except Exception:
        pass
    db = _db()
    u = db.users.find_one({"email": email})
    if not u:
        return jsonify({"error": "user not found"}), 404
    metrics = ops.user_resume_counts([email]).get(email, {})
    user = {
        "base_resumes": metrics.get("base", 0),
        "generated_resumes": metrics.get("generated", 0),
        "tailoring_sessions": metrics.get("sessions", 0),
        "id": str(u.get("_id")),
        "email": u.get("email"),
        "name": u.get("name"),
        "role": u.get("role"),
        "sector": u.get("sector"),
        "created_at": _iso(u.get("created_at")),
        "last_login": _iso(u.get("last_login")),
        "last_login_ip": u.get("last_login_ip"),
        "login_attempts": int(u.get("login_attempts", 0)),
        "fingerprint_hash": (u.get("fingerprints") or [None])[0],
        "session_id": u.get("session_id"),
        "plan": u.get("plan") or "free",
        "auth_providers": u.get("auth_providers", []),
    }
    # Resume Platform v3: base uploads = resume_assets (heavy fields projected
    # out); the parsed view = the active asset's structured content.
    base = list(db.resume_assets.find(
        {"user_email": email, "owner_type": "user"},
        {"raw_text": 0},
    ).sort("created_at", -1).limit(50))
    parsed = next(
        (r.get("structured") for r in base if r.get("structured")), None
    )
    for r in base:
        r.pop("structured", None)
        r.pop("quota_subject_id", None)  # server-only, never exposed
    # This is an audited preview, not a resume export. Never send all versions,
    # recruiter contacts, tracker notes or job descriptions for 100 records.
    records = list(db.tailoring_records.find(
        {"user_email": email, "deleted": {"$ne": True}},
        {"record_id": 1, "created_at": 1, "base_resume_filename": 1, "source": 1,
         "jd_analysis.company": 1, "jd_analysis.job_title": 1, "application.status": 1,
         "ats_scores.overall": 1},
    ).sort("created_at", -1).limit(100))
    return jsonify({
        "user": user,
        "pipeline": _pipelines([email]).get(email),
        "parsed_resume": parsed,
        "base_resumes": [_clean(r) for r in base],
        "generated_resumes": [],  # legacy user_resumes generated rows retired (v3)
        "tailoring_records": [_clean(r) for r in records],
    }), 200


# ---------------------------------------------------------------------------
# Feedback
# ---------------------------------------------------------------------------
@admin_bp.route("/feedback", methods=["GET"])
@admin_required
def feedback_list():
    db = _db()
    status = (request.args.get("status") or "").strip().lower()
    query = {"status": status} if status in FEEDBACK_STATUSES else {}
    docs = list(db.feedback.find(query).sort("created_at", -1).limit(500))
    return jsonify({"feedback": [_feedback_view(d) for d in docs]}), 200


@admin_bp.route("/feedback/<fid>", methods=["PATCH"])
@admin_required
def feedback_update(fid):
    from bson import ObjectId
    db = _db()
    data = request.get_json(force=True, silent=True) or {}
    updates = {}
    if "admin_response" in data:
        updates["admin_response"] = (data.get("admin_response") or "")[:4000] or None
        updates["responded_at"] = _now()
    if "status" in data:
        st = (data.get("status") or "").lower()
        if st not in FEEDBACK_STATUSES:
            return jsonify({"error": "invalid status"}), 400
        updates["status"] = st
    if not updates:
        return jsonify({"error": "nothing to update"}), 400
    try:
        oid = ObjectId(fid)
    except Exception:
        return jsonify({"error": "invalid id"}), 400
    db.feedback.update_one({"_id": oid}, {"$set": updates})
    doc = db.feedback.find_one({"_id": oid})
    if not doc:
        return jsonify({"error": "not found"}), 404
    return jsonify(_feedback_view(doc)), 200


# ---------------------------------------------------------------------------
# Resumes / tailoring / applications / interview-prep / activity
# ---------------------------------------------------------------------------
@admin_bp.route("/resumes", methods=["GET"])
@admin_required
def resumes():
    # Resume Platform v3: list resume_assets (heavy fields projected out).
    docs = list(_db().resume_assets.find(
        {}, {"structured": 0, "raw_text": 0, "quota_subject_id": 0}
    ).sort("created_at", -1).limit(500))
    return jsonify({"resumes": [_clean(d) for d in docs]}), 200


@admin_bp.route("/tailoring", methods=["GET"])
@admin_required
def tailoring():
    db = _db()
    status = (request.args.get("status") or "").strip()
    try:
        limit = max(1, min(int(request.args.get("limit", 200)), 2000))
    except (TypeError, ValueError):
        limit = 200
    query = {"deleted": {"$ne": True}}
    if status:
        query["application.status"] = status
    docs = list(db.tailoring_records.find(query, {"versions": 0}).sort("created_at", -1).limit(limit))
    return jsonify({"records": [_clean(d) for d in docs]}), 200


@admin_bp.route("/tailoring/<record_id>", methods=["GET"])
@admin_required
def tailoring_detail(record_id):
    db = _db()
    include_resume = request.args.get("include_current_resume") in ("1", "true", "yes")
    rec = db.tailoring_records.find_one({"record_id": record_id})
    if not rec:
        return jsonify({"error": "not found"}), 404
    if not include_resume:
        rec.pop("versions", None)
    return jsonify({"record": _clean(rec)}), 200


@admin_bp.route("/applications", methods=["GET"])
@admin_required
def applications():
    db = _db()
    status = (request.args.get("status") or "").strip()
    query = {"application.status": {"$exists": True, "$ne": None}, "deleted": {"$ne": True}}
    if status:
        query["application.status"] = status
    docs = list(db.tailoring_records.find(query, {"versions": 0, "interview_prep": 0}).sort("updated_at", -1).limit(1000))
    return jsonify({"applications": [_clean(d) for d in docs]}), 200


@admin_bp.route("/interview-prep", methods=["GET"])
@admin_required
def interview_prep():
    db = _db()
    docs = list(
        db.tailoring_records.find(
            {"interview_prep": {"$exists": True, "$ne": None}},
            {"versions": 0},
        ).sort("updated_at", -1).limit(500)
    )
    return jsonify({"prep_packs": [_clean(d) for d in docs]}), 200


@admin_bp.route("/resume-url", methods=["GET"])
@admin_required
def resume_url():
    s3_key = request.args.get("s3_key")
    if not s3_key:
        return jsonify({"error": "s3_key required"}), 400
    try:
        from services.s3_service import get_storage_service
        url = get_storage_service().get_presigned_url(s3_key)
        content_type = "application/pdf" if s3_key.lower().endswith(".pdf") else "application/octet-stream"
        return jsonify({"url": url, "content_type": content_type}), 200
    except Exception as e:
        logger.warning("resume-url presign failed: %s", e)
        return jsonify({"error": "could not sign url"}), 500


@admin_bp.route("/activity", methods=["GET"])
@admin_required
def activity():
    """Recent product activity feed: latest tailoring sessions + applications."""
    db = _db()
    out = []
    for r in db.tailoring_records.find({"deleted": {"$ne": True}}).sort("updated_at", -1).limit(50):
        app = r.get("application") or {}
        jd = r.get("jd_analysis") or {}
        out.append({
            "type": "application" if app.get("status") else "tailoring",
            "email": r.get("user_email", ""),
            "detail": app.get("status") or "tailored",
            "company": jd.get("company"),
            "ats_score": (r.get("ats_scores") or {}).get("overall"),
            "timestamp": _iso(r.get("updated_at") or r.get("created_at")),
        })
    return jsonify({"activities": out}), 200


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------
def _clean(doc: dict) -> dict:
    """Make a Mongo doc JSON-safe: stringify _id, ISO-ify datetimes (shallow)."""
    if not doc:
        return {}
    doc = dict(doc)
    if "_id" in doc:
        doc["_id"] = str(doc["_id"])
    for k, v in list(doc.items()):
        if isinstance(v, datetime):
            doc[k] = _iso(v)
    return doc


def _feedback_view(d: dict) -> dict:
    return {
        "id": str(d.get("_id")),
        "email": d.get("email", ""),
        "message": d.get("message", ""),
        "type": d.get("type", "general"),
        "status": d.get("status", "open"),
        "admin_response": d.get("admin_response"),
        "created_at": _iso(d.get("created_at")),
        "responded_at": _iso(d.get("responded_at")),
    }


# ------------------------------------------------------------------
# Gmail access. While Google's consent screen is in Testing, only addresses on
# Google's test-user list can connect Gmail, and only the owner can add one, by
# hand, in Google Cloud. These routes keep the app's copy of that list
# (services/gmail_access_service.py). They never talk to Google.
# ------------------------------------------------------------------
@admin_bp.route("/gmail-access", methods=["GET"])
@admin_required
def gmail_access_overview():
    from services import gmail_access_service
    try:
        return jsonify(gmail_access_service.overview()), 200
    except Exception as e:
        logger.exception("gmail access overview error: %s", e)
        return jsonify({"error": "Could not load Gmail access requests."}), 500


@admin_bp.route("/gmail-access/preview", methods=["POST"])
@admin_required
def gmail_access_preview():
    """Compare a private Google Cloud snapshot without recording or notifying anyone."""
    from services import gmail_service, gmail_tester_service
    if gmail_service.consent_mode() != "testing":
        return jsonify({"error": "The consent screen is not in testing."}), 409
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Expected a tester list and quota used."}), 400
    try:
        result = gmail_tester_service.preview(payload.get("existing"), payload.get("used"))
    except ValueError:
        return jsonify({"error": "Check the tester list and quota used in Google Cloud."}), 400
    except Exception as exc:
        logger.error("gmail tester preview failed (%s)", type(exc).__name__)
        return jsonify({"error": "Could not compare testers."}), 500
    return jsonify(result), 200, {"Cache-Control": "private, no-store"}


def _gmail_access_change(action):
    from services import gmail_access_service
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Expected a JSON object."}), 400
    google_email, user_email = data.get("google_email"), data.get("user_email")
    for value in (google_email, user_email):
        if value is not None and not isinstance(value, str):
            return jsonify({"error": "Addresses must be text."}), 400
    try:
        if action == "approve":
            result = gmail_access_service.approve(
                get_jwt_identity(), google_email=google_email, user_email=user_email)
        else:
            result = {"removed": gmail_access_service.remove(
                google_email=google_email, user_email=user_email)}
        return jsonify({**result, **gmail_access_service.overview()}), 200
    except gmail_access_service.GmailAccessError as e:
        return jsonify({"error": str(e), "code": e.code}), 409 if e.code == "gmail_testers_disabled" else 400
    except Exception as e:
        logger.exception("gmail access %s error: %s", action, e)
        return jsonify({"error": "That change could not be saved."}), 500


@admin_bp.route("/gmail-access/approve", methods=["POST"])
@admin_required
def gmail_access_approve():
    """Body: {user_email} to approve a request, or {google_email} to record an
    address added at Google ahead of any request."""
    return _gmail_access_change("approve")


@admin_bp.route("/gmail-access/remove", methods=["POST"])
@admin_required
def gmail_access_remove():
    return _gmail_access_change("remove")
