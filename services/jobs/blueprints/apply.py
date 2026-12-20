"""
Apply blueprint — backend for the Job Application Autofill Chrome extension.

Mounted at /api/apply/* on the jobs-resume Lambda (which already has the
MongoDB connection + the Claude LLM client). It rides its OWN API Gateway
route ("ANY /api/apply/{proxy+}" in infrastructure/terraform/lambda.tf) — kept
separate from /api/resume so the extension's traffic shows up as its own route
group in CloudWatch and is easy to monitor independently.

Endpoints (both @jwt_required — the extension stores the same JWT the web app
issues from /api/auth and sends it as a Bearer token):

  GET  /api/apply/profile  → ApplicationProfile JSON the extension seeds into
                             local storage (resume-derived base + any cross-device
                             saved vault under "saved").
  PUT  /api/apply/profile  → persist the user's edited vault so other devices can
                             restore it (collection: application_profiles).
  POST /api/apply/answer   → distinctive, resume-grounded answers to an
                             open-ended application question (2-3 variants); each
                             generation is logged to per-company answer history.
  GET  /api/apply/answers  → past generated answers (optionally by company) for
                             reuse (collection: application_answers).
"""
import logging
from datetime import datetime
from urllib.parse import quote

from flask import Blueprint, request, jsonify, redirect, Response
from flask_jwt_extended import jwt_required, get_jwt_identity

from utils.security import InputSanitizer, get_rate_limiter, get_client_ip
from utils.db_connect import DBConnect
from services import entitlements_service
from services import auto_submit_service
from services import autonomy_service
from services import application_ledger_service
from services import approval_token_service
from services import ats_credential_service
from services import reveal_reauth_service
from services import today_inbox_service
from services import apply_onboarding_service

apply_bp = Blueprint("apply", __name__)
logger = logging.getLogger(__name__)

# Cap the stored vault so a malformed/oversized client payload can't bloat Mongo.
_MAX_VAULT_BYTES = 256 * 1024

# Server-side backstop for the extension's client-side fill cap
# (jobpilot-frontend/extension/lib/ratelimit.js — 40/hr, 150/day, self-labeled
# "not a security boundary"). Enforced per AUTHENTICATED USER here so a tampered
# or bypassed client can't spray-and-pray. Uses the same in-process rate limiter
# as the per-IP answer budget below — best-effort per Lambda container (API
# Gateway throttling remains the primary global limit), matching the documented
# behavior of RateLimiter.
_MAX_FILLS_PER_HOUR = 40
_MAX_FILLS_PER_DAY = 150


def _fill_cap_response(scope: str, limit: int):
    """429 in the standard quota shape when a per-user fill cap is hit."""
    return (
        jsonify({
            "error": "fill_limit_exceeded",
            "message": (
                f"You've reached your {scope} autofill limit ({limit}). "
                "Slower, tailored applications convert better, so take a short break."
            ),
            "usage": {"scope": scope, "limit": limit},
        }),
        429,
    )


def _fill_cap_exceeded(user_email: str):
    """Per-user rolling fill cap (hour + day). Returns a 429 response tuple if
    exceeded, else None. Backs the extension's client-only courtesy limit with a
    real server boundary. Hour is checked first so an hour-blocked request does
    not also consume a day slot."""
    limiter = get_rate_limiter()
    if limiter.is_rate_limited(
        f"apply_fill_hour:{user_email}", max_requests=_MAX_FILLS_PER_HOUR, window_seconds=3600
    ):
        return _fill_cap_response("hourly", _MAX_FILLS_PER_HOUR)
    if limiter.is_rate_limited(
        f"apply_fill_day:{user_email}", max_requests=_MAX_FILLS_PER_DAY, window_seconds=86400
    ):
        return _fill_cap_response("daily", _MAX_FILLS_PER_DAY)
    return None


def _charge_feature(user_email: str, feature: str, *, idempotency_key=None):
    """Charge ONE unit of a metered feature, returning ``(allowed, usage)``.

    Defect G: when ``AUTO_APPLY_RESERVE`` is on, spend via the ATOMIC
    reserve+complete ledger (``quota_ledger_service`` — a single guarded ``$inc``,
    no check-then-increment race) so ``auto_submit`` / ``autoapply_answer`` can
    never be double-charged under concurrent Lambdas. Dark by default: the switch
    OFF keeps the legacy ``check_and_increment`` metering byte-identical. The
    per-plan cap is entitlements_service's, either way (never a second copy)."""
    from utils.config import _get_config_value
    reserve_on = str(
        _get_config_value("AUTO_APPLY_RESERVE", "false") or "false"
    ).strip().lower() in ("1", "true", "yes", "on")
    if not reserve_on:
        return entitlements_service.check_and_increment(user_email, feature)
    from services import quota_ledger_service as quota
    res = quota.reserve(user_email, feature, n=1, idempotency_key=idempotency_key)
    if not res.get("reserved"):
        return False, res.get("usage") or {}
    # Immediately settle — this is a synchronous spend (no async job to attach to),
    # so the reserved slot is consumed on the spot.
    for eid in (res.get("entry_ids") or []):
        quota.complete_entry(eid)
    return True, res.get("usage") or {}


def _quota_exceeded_response(usage: dict):
    """429 with friendly copy — mirrors blueprints/resume.py:_quota_exceeded_response."""
    limit = usage.get("limit", 5)
    return (
        jsonify({
            "error": "daily_quota_exceeded",
            "message": (
                f"You've used all {limit} of your daily AI generations. "
                "We cap this to keep it free for everyone. Your counter "
                "resets at midnight UTC."
            ),
            "usage": usage,
        }),
        429,
    )


# ------------------------------------------------------------------
# GET /api/apply/profile — seed data for the extension's local vault
# ------------------------------------------------------------------
@apply_bp.route("/profile", methods=["GET"])
@jwt_required()
def get_profile():
    user_email = get_jwt_identity()
    try:
        from services.resume_service import get_resume_service
        from services.answer_generator import build_application_profile

        svc = get_resume_service()
        base_resume = svc.get_base_resume(user_email=user_email)

        # Work-authorization seed comes from the visa profile if the user has
        # filled one in via the Visa Timeline Copilot — optional, soft-fail.
        visa_profile = None
        try:
            from services.visa_timeline_service import normalize_profile
            db = DBConnect().get_db()
            doc = db.visa_profiles.find_one({"user_email": user_email})
            if doc:
                visa_profile = normalize_profile(doc)
        except Exception as e:
            logger.info("apply/profile: visa profile load soft-fail: %s", e)

        profile = build_application_profile(base_resume, visa_profile)

        # Cross-device restore: the user's last-saved vault (their manual edits —
        # address, custom answers, work-auth wording). The extension prefers this
        # as the merge base, then overlays fresh resume-derived fields on top.
        saved = None
        try:
            db = DBConnect().get_db()
            doc = db.application_profiles.find_one(
                {"user_email": user_email}, {"_id": 0, "vault": 1}
            )
            if doc:
                saved = doc.get("vault")
        except Exception as e:
            logger.info("apply/profile: saved vault load soft-fail: %s", e)

        return jsonify({"profile": profile, "saved": saved}), 200
    except Exception as e:
        logger.exception("apply/profile error: %s", e)
        return jsonify({"error": "Failed to load application profile"}), 500


# ------------------------------------------------------------------
# PUT /api/apply/profile — persist the user's edited vault (cross-device)
# ------------------------------------------------------------------
@apply_bp.route("/profile", methods=["PUT"])
@jwt_required()
def save_profile():
    user_email = get_jwt_identity()
    data = request.get_json(force=True) or {}
    vault = data.get("profile")
    if not isinstance(vault, dict):
        return jsonify({"error": "profile (object) is required"}), 400

    # Size guard — reject obviously oversized payloads before touching Mongo.
    try:
        import json as _json
        if len(_json.dumps(vault)) > _MAX_VAULT_BYTES:
            return jsonify({"error": "profile too large"}), 413
    except (TypeError, ValueError):
        return jsonify({"error": "profile is not serializable"}), 400

    try:
        db = DBConnect().get_db()
        db.application_profiles.update_one(
            {"user_email": user_email},
            {"$set": {"user_email": user_email, "vault": vault, "updated_at": datetime.utcnow()}},
            upsert=True,
        )
        return jsonify({"ok": True}), 200
    except Exception as e:
        logger.exception("apply/profile save error: %s", e)
        return jsonify({"error": "Failed to save profile"}), 500


# ------------------------------------------------------------------
# GET /api/apply/brief: the candidate brief (markdown + cite-able facts)
# ------------------------------------------------------------------
@apply_bp.route("/brief", methods=["GET"])
@jwt_required()
def get_candidate_brief():
    from services import candidate_brief
    try:
        brief = candidate_brief.get_brief(get_jwt_identity())
    except Exception as e:
        logger.exception("apply/brief error: %s", e)
        return jsonify({"error": "brief_unavailable",
                        "message": "Could not build your profile brief right now."}), 500
    if not brief:
        return jsonify({"error": "no_profile",
                        "message": "Upload a resume or answer the application questions first."}), 404
    return jsonify(brief), 200


# ------------------------------------------------------------------
# POST /api/apply/answer — distinctive answer to an open-ended question
# ------------------------------------------------------------------
@apply_bp.route("/answer", methods=["POST"])
@jwt_required()
def generate_answer():
    client_ip = get_client_ip(request)
    limiter = get_rate_limiter()
    # Reuse the resume_tailor IP bucket budget shape — 10 calls / 5 min.
    if limiter.is_rate_limited(f"apply_answer:{client_ip}", max_requests=10, window_seconds=300):
        return jsonify({"error": "Rate limit exceeded. Try again in a few minutes."}), 429

    data = request.get_json(force=True) or {}
    if not isinstance(data, dict):
        return jsonify({"error": "invalid_request"}), 400
    samples = data.get("writing_samples", [])
    if (not isinstance(samples, list) or len(samples) > 3
            or any(not isinstance(x, str) or len(x) > 1000 for x in samples)):
        return jsonify({"error": "invalid_writing_samples"}), 400
    samples = [InputSanitizer.sanitize_string(x, max_length=1000) for x in samples if x.strip()]
    question = data.get("question", "")
    if not question or not isinstance(question, str):
        return jsonify({"error": "question is required"}), 400

    question = InputSanitizer.sanitize_string(question, max_length=2000)
    if not question:
        return jsonify({"error": "Invalid question"}), 400

    job_description = InputSanitizer.sanitize_string(
        data.get("job_description", "") or "", max_length=10000
    )
    company = InputSanitizer.sanitize_string(data.get("company", "") or "", max_length=200)
    role = InputSanitizer.sanitize_string(data.get("role", "") or "", max_length=200)
    tone = InputSanitizer.sanitize_string(data.get("tone", "professional") or "professional", max_length=40)

    # BR-2 (ApplyPilot extension): optional client facts. With them, every
    # variant carries the `used_fact_ids` the extension's integrity check
    # verifies, and a variant citing anything else is dropped server-side.
    # Validated BEFORE any charge: a malformed request spends nothing.
    from services.answer_citations import FactsError, parse_facts
    brief_only = data.get("brief_only") is True
    try:
        raw_facts = data.get("facts")
        if brief_only:
            # A new install can start with only the job and its authenticated
            # server profile. Never accept client evidence under server ids.
            raw_facts = [{"id": f"jd.{key}", "kind": "job", "text": value}
                         for key, value in (("company", company), ("role", role)) if value]
        facts = parse_facts(raw_facts, InputSanitizer.sanitize_string, allow_job_only=brief_only)
        if not brief_only and (samples or data.get("async") is True) and not facts:
            raise FactsError("Extension drafts require candidate facts")
    except FactsError as e:
        return jsonify({"error": "invalid_facts", "message": str(e)}), 400
    try:
        n_variants = max(1, min(int(data.get("n_variants") or 3), 3))
    except (TypeError, ValueError):
        n_variants = 3

    try:
        user_email = get_jwt_identity()

        # Candidate brief (2026-11-26): with client facts, add what Aspirely
        # holds about the person (stable srv.* ids) and serve a repeat question
        # from the answer cache, which spends no quota and no model call.
        from services import candidate_brief
        brief = None
        cache_key = ""
        if facts or brief_only:
            try:
                brief = candidate_brief.get_brief(user_email)
            except Exception as e:  # a brief failure never blocks an answer
                logger.info("apply/answer: brief soft-fail: %s", type(e).__name__)
                brief = None
            if brief_only and not (brief or {}).get("facts"):
                return jsonify({"error": "no_resume",
                                "message": "Add experience or skills in Options or import your resume."}), 400
            if brief:
                facts = candidate_brief.merge_facts(facts, brief.get("facts") or [])
            cache_key = candidate_brief.cache_key(
                user_email, (brief or {}).get("hash", ""), question, company, role, facts,
                context=[job_description, tone, n_variants, samples])
            hit = None if data.get("regenerate") is True else candidate_brief.cache_get(cache_key)
            if hit:
                return jsonify({
                    "variants": hit, "usage": None, "grounding": "client_facts",
                    "cached": True,
                    "brief_hash": (brief or {}).get("hash", ""),
                    "cited_facts": candidate_brief.cited_server_facts(hit, facts),
                }), 200

        # Server-side fill cap (per authenticated user) — gate before any spend.
        fill_capped = _fill_cap_exceeded(user_email)
        if fill_capped is not None:
            return fill_capped

        # Meter the DEDICATED autoapply_answer bucket, not the tailor bucket —
        # so the extension has its own quota and we don't double-count tailor.
        # G: atomic reserve+complete (no check-then-increment race) when enabled.
        allowed, usage = _charge_feature(user_email, "autoapply_answer")
        if not allowed:
            return _quota_exceeded_response(usage)

        from services.resume_service import get_resume_service
        from services.answer_generator import generate_application_answer

        svc = get_resume_service()
        # Cited mode grounds in the client's facts (the user's own profile), so
        # a parsed base résumé is not required for it.
        base_resume = None if facts else svc.get_base_resume(user_email=user_email)
        if not facts and (not base_resume or not base_resume.get("structured")):
            return jsonify({
                "error": "no_resume",
                "message": "Upload and parse a base resume on the portfolio first so "
                           "answers can be grounded in your real experience.",
            }), 400

        payload = dict(user_email=user_email, usage=usage, cache_key=cache_key,
                       brief_hash=(brief or {}).get("hash", ""), question=question,
                       base_resume_doc=base_resume, job_description=job_description,
                       company=company, role=role, tone=tone, n_variants=n_variants,
                       facts=facts, writing_samples=samples)
        if data.get("async") is True:
            # Only the worker needs the source material. Do not persist it on the job.
            from services.resume_service import ResumeService
            job_id = svc.create_job("apply_answer", {}, user_email=user_email)
            try:
                ResumeService.invoke_async(job_id, "apply_answer", payload)
            except Exception:
                svc.fail_job(job_id, "Could not start the draft.")
                raise
            return jsonify({"job_id": job_id}), 202

        # Compatibility for installed clients that expect variants directly.
        body = generate_application_answer(**payload)
        if body is None:
            if facts:
                return jsonify({"error": "no_grounded_answer",
                                "message": "No answer could be grounded in your facts."}), 502
            return jsonify({"error": "Failed to generate an answer. Please try again."}), 502
        return jsonify(body), 200
    except Exception as e:
        logger.exception("apply/answer error: %s", e)
        return jsonify({"error": "Failed to generate answer. Please try again."}), 500


# ------------------------------------------------------------------
# GET /api/apply/answers — past generated answers for reuse
# ------------------------------------------------------------------
@apply_bp.route("/answers", methods=["GET"])
@jwt_required()
def list_answers():
    user_email = get_jwt_identity()
    company = InputSanitizer.sanitize_string(request.args.get("company", "") or "", max_length=200)
    try:
        limit = int(request.args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 100))

    query = {"user_email": user_email}
    if company:
        # Case-insensitive exact match so "Acme" and "acme" collapse. re.escape
        # neutralizes any regex metacharacters in the user-supplied company.
        import re
        query["company"] = {"$regex": f"^{re.escape(company)}$", "$options": "i"}

    try:
        db = DBConnect().get_db()
        cursor = (
            db.application_answers.find(query, {"_id": 0})
            .sort("created_at", -1)
            .limit(limit)
        )
        items = []
        for doc in cursor:
            created = doc.get("created_at")
            items.append({
                "company": doc.get("company", ""),
                "role": doc.get("role", ""),
                "question": doc.get("question", ""),
                "variants": doc.get("variants", []),
                "created_at": created.isoformat() if hasattr(created, "isoformat") else None,
            })
        return jsonify({"answers": items}), 200
    except Exception as e:
        logger.exception("apply/answers error: %s", e)
        return jsonify({"error": "Failed to load answer history"}), 500


# ==================================================================
# OPT-IN AUTO-SUBMIT (§ guardrailed) — all gated by AUTO_SUBMIT_ENABLED.
#
# The shipped default is the never-submit Review Card. Auto-submit only ever
# happens when the master flag is ON *and* the user opted in *and* an eligible,
# single-use, past-undo, unexpired approval exists for that exact application.
# The extension NEVER submits without seeing such a record via .../pending.
# All business/consent failures are 400/403/404/409/429 — never 401.
# ==================================================================
_MAX_AUTO_SUBMIT_ANSWERS_BYTES = 128 * 1024


def _auto_submit_disabled():
    """404 when the master kill-switch is off — the feature is invisible in prod
    until an operator flips AUTO_SUBMIT_ENABLED, mirroring the other flagged
    features (voice_graph / mail_ingress / gmail_oauth)."""
    if not auto_submit_service.auto_submit_enabled():
        return jsonify({"error": "not_found"}), 404
    return None


def _auto_submit_error(e: "auto_submit_service.AutoSubmitError"):
    """Map a typed service error to its HTTP status + JSON body (never 401)."""
    return jsonify({"error": e.error, "message": e.message}), e.status


# ------------------------------------------------------------------
# GET/PUT /api/apply/auto-submit/settings — the per-user opt-in
# ------------------------------------------------------------------
@apply_bp.route("/auto-submit/settings", methods=["GET"])
@jwt_required()
def auto_submit_get_settings():
    disabled = _auto_submit_disabled()
    if disabled is not None:
        return disabled
    user_email = get_jwt_identity()
    try:
        settings = auto_submit_service.get_settings(user_email)
        # Merge the per-user autonomy threshold (confidence gate for hands-off
        # submit). Kept in a separate store, surfaced on the same settings blob.
        settings["autonomy_threshold"] = autonomy_service.get_autonomy_threshold(user_email)
        # Explicit autonomy mode (copilot|approval|autopilot) — the SINGLE source
        # of truth. null until onboarding forces the pick (no implicit default).
        settings["mode"] = autonomy_service.get_mode(user_email)
        return jsonify(settings), 200
    except Exception as e:
        logger.exception("apply/auto-submit settings GET error: %s", e)
        return jsonify({"error": "Failed to load auto-submit settings"}), 500


@apply_bp.route("/auto-submit/settings", methods=["PUT"])
@jwt_required()
def auto_submit_put_settings():
    disabled = _auto_submit_disabled()
    if disabled is not None:
        return disabled
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}
    # Canonical key is `auto_submit_enabled` (matches GET + the FE type + storage).
    # Accept the legacy `enabled` key transitionally so FE/BE deploy ordering can
    # never strand the settings PUT at 400 during rollout (defect A). Remove the
    # fallback once the FE ships the canonical key everywhere.
    enabled = data.get("auto_submit_enabled")
    if enabled is None:
        enabled = data.get("enabled")
    if not isinstance(enabled, bool):
        return jsonify({"error": "auto_submit_enabled (boolean) is required"}), 400

    # Optional autonomy threshold — confidence gate in [0, 1]. Validate BEFORE
    # persisting the opt-in so a bad value never half-applies. bool is a subclass
    # of int/float, so reject it explicitly.
    threshold = data.get("autonomy_threshold")
    if threshold is not None:
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            return jsonify({"error": "autonomy_threshold must be a number in [0, 1]"}), 400
        if not (0.0 <= float(threshold) <= 1.0):
            return jsonify({"error": "autonomy_threshold must be a number in [0, 1]"}), 400

    # Optional explicit autonomy mode (copilot|approval|autopilot|aggressive) —
    # the SINGLE source of truth. Validate the enum BEFORE persisting; a bad
    # value is a business error (400 — never 401).
    #
    # FRONTEND HANDOFF: no implicit default is ever written. Onboarding must
    # force the user to pick a mode and PUT it here; until set, GET returns
    # mode:null and gather refuses to auto-act (mode_required fail-safe).
    mode = data.get("mode")
    if mode is not None and mode not in autonomy_service.VALID_MODES:
        return jsonify({
            "error": "invalid_mode",
            "message": f"mode must be one of {list(autonomy_service.VALID_MODES)}",
        }), 400

    # Optional: tailor-before-apply preference (default True server-side).
    use_tailored = data.get("use_tailored_resume")
    if use_tailored is not None and not isinstance(use_tailored, bool):
        return jsonify({"error": "use_tailored_resume must be a boolean"}), 400

    # Opting IN requires a complete fill profile (READY set). Opting out is always OK.
    # Validated after enum checks so invalid_mode / bad threshold stay precise.
    if enabled is True:
        try:
            payload = apply_onboarding_service.build_questions_payload(user_email)
            if not payload.get("ready_for_autoapply"):
                return jsonify({
                    "error": "profile_incomplete",
                    "message": "Complete your auto-apply profile before enabling submit.",
                    "required_fields": payload.get("required_fields") or [],
                    "ready_for_autoapply": False,
                }), 400
        except Exception as e:
            logger.warning("auto_submit ready check failed for %s: %s", user_email, e)
            return jsonify({
                "error": "profile_incomplete",
                "message": "Could not verify your auto-apply profile. Complete Setup and try again.",
            }), 400

    try:
        result = auto_submit_service.set_settings(
            user_email, enabled, use_tailored_resume=use_tailored,
        )
        if threshold is not None:
            result["autonomy_threshold"] = autonomy_service.set_autonomy_threshold(
                user_email, float(threshold)
            )
        else:
            result["autonomy_threshold"] = autonomy_service.get_autonomy_threshold(user_email)
        if mode is not None:
            autonomy_service.set_mode(user_email, mode)
        result["mode"] = autonomy_service.get_mode(user_email)
        return jsonify(result), 200
    except Exception as e:
        logger.exception("apply/auto-submit settings PUT error: %s", e)
        return jsonify({"error": "Failed to save auto-submit settings"}), 500


# ==================================================================
# AUTO-APPLY ONBOARDING (QT2) — the ask-once declared-profile surface.
#
# GET returns the canonical question bank grouped by category (each field with
# its sensitivity/options/required/default/current/missing) + ready_for_autoapply
# + the autonomy mode. PUT validates each answer against the catalog and persists
# it to the SAME declared store answer_library resolves from (user_preferences),
# so a value declared here is immediately fillable by the executor — and never
# fabricated (protected/EEO/legal are only ever user-declared). Rides the existing
# /api/apply/* edge route — no new prefix. Business failures are 400 — never 401.
# ==================================================================
@apply_bp.route("/onboarding/questions", methods=["GET"])
@jwt_required()
def onboarding_questions():
    user_email = get_jwt_identity()
    try:
        return jsonify(apply_onboarding_service.build_questions_payload(user_email)), 200
    except Exception as e:
        logger.exception("apply/onboarding questions error: %s", e)
        return jsonify({"error": "Failed to load onboarding questions"}), 500


@apply_bp.route("/onboarding/answers", methods=["PUT"])
@jwt_required()
def onboarding_answers():
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}
    answers = data.get("answers")
    if not isinstance(answers, dict):
        return jsonify({
            "error": "invalid_answers",
            "message": "answers (an object of {field_id: value}) is required",
        }), 400
    # Optional autonomy mode pick (copilot|approval|autopilot) — validated in the
    # service against autonomy_service.VALID_MODES (a bad value is a 400).
    mode = data.get("mode")
    try:
        payload = apply_onboarding_service.save_answers(user_email, answers, mode=mode)
        return jsonify(payload), 200
    except apply_onboarding_service.OnboardingError as e:
        return jsonify({"error": e.error, "message": e.message}), e.status
    except Exception as e:
        logger.exception("apply/onboarding answers error: %s", e)
        return jsonify({"error": "Failed to save onboarding answers"}), 500


def _approve_ledger_row(user_email: str, application_id: str) -> dict:
    """Advance the CANONICAL ledger row behind an in-app approval (System B),
    freezing the F approval snapshot — the same edge the emailed magic link
    takes. Returns the detailed approve result
    ({approved, over_quota, usage, ...}); an empty dict when this id has no
    reviewable ledger row (a pure extension/System-A approval), so the caller
    falls back to the legacy path unchanged. Best-effort: a ledger fault is
    logged and degrades to the legacy path, never a 500 on the approval."""
    try:
        row = application_ledger_service.get_application(user_email, application_id)
    except Exception as e:
        logger.info("approve: ledger lookup miss for %s (%s)", application_id, e)
        return {}
    if not row:
        return {}
    try:
        from services import auto_apply_service as _aas
        return auto_submit_service.approve_ledger_detailed(
            user_email, [application_id], approved_by="user",
            snapshot_provider=lambda aid: _aas.build_approval_snapshot(
                user_email, aid))
    except Exception as e:
        logger.warning("approve: ledger approve failed for %s: %s",
                       application_id, e)
        return {}


def _unapprove_ledger_row(user_email: str, application_id: str) -> bool:
    """Roll an approval back to `ready_for_review` — the compensating action when
    the approval RESPONSE is a failure.

    Without this, a row advanced to `approved` before a charge that then fails is
    a REAL filed application: `apply_scheduler` redrives `approved` rows into
    `auto_apply_submit` on the next hourly tick, while the caller was told 429.
    `approved -> ready_for_review` is the existing approval-INVALIDATION edge
    (it also voids the frozen snapshot and releases any reservation), so a fresh
    approval later re-freezes and re-reserves cleanly. Best-effort: a rollback
    fault is logged, never a 500 on top of the original failure."""
    try:
        application_ledger_service.transition(
            user_email, application_id,
            application_ledger_service.STATUS_READY_FOR_REVIEW)
        return True
    except Exception as e:
        logger.error("approve: ROLLBACK FAILED for %s (%s) — row may stay "
                     "approved after a failed charge", application_id, e)
        return False


# ------------------------------------------------------------------
# POST /api/apply/auto-submit/approve — create/approve an approval record
# ------------------------------------------------------------------
@apply_bp.route("/auto-submit/approve", methods=["POST"])
@jwt_required()
def auto_submit_approve():
    disabled = _auto_submit_disabled()
    if disabled is not None:
        return disabled
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}

    # Sanitize the application identifier BEFORE it ever reaches a Mongo filter.
    application_id = InputSanitizer.sanitize_string(
        data.get("application_id") or data.get("job_id") or "", max_length=256
    )
    if not application_id:
        return jsonify({"error": "application_id is required"}), 400

    # The application PAGE url — the extension matches an eligible approval to the
    # current tab by normalized host+path, so store it on the record. Optional
    # (in-app approvals may pass only an id); sanitized, capped.
    application_url = InputSanitizer.sanitize_string(
        data.get("url") or data.get("application_url") or "", max_length=2000
    ) or None

    answers = data.get("answers")
    if not isinstance(answers, (list, dict)):
        return jsonify({"error": "answers (object or array of reviewed values) is required"}), 400
    try:
        import json as _json
        if len(_json.dumps(answers, default=str)) > _MAX_AUTO_SUBMIT_ANSWERS_BYTES:
            return jsonify({"error": "answers payload too large"}), 413
    except (TypeError, ValueError):
        return jsonify({"error": "answers is not serializable"}), 400

    try:
        # Opt-in gate first (403) so a non-opted-in user never consumes quota.
        if not auto_submit_service.user_opted_in(user_email):
            return jsonify({
                "error": "auto_submit_opt_in_required",
                "message": "Turn on auto-submit in settings before approving an application.",
            }), 403

        # Idempotent no-op: a live approval already covers this application — do
        # NOT re-charge quota or the fill cap.
        existing = auto_submit_service.get_active_approval(user_email, application_id)
        if existing is not None:
            return jsonify({"approval": existing, "created": False}), 200

        # Respect the SAME server-side fill cap the autofill path uses — an
        # approved auto-submit is a real application action.
        fill_capped = _fill_cap_exceeded(user_email)
        if fill_capped is not None:
            return fill_capped

        # ---------------------------------------------------------------
        # THE FIX (spec §3 "also fix in the same pass"): advance the CANONICAL
        # ledger row, exactly as the emailed magic link does.
        #
        # Before this, an in-app approve wrote ONLY the System-A
        # `auto_submit_approvals` record: the ledger row stayed `ready_for_review`
        # forever, `request_immediate_submit` skipped it (it needs approved/
        # queued_for_execution) and the hourly sweep skipped it (it redrives
        # `approved`) — so the application was NEVER submitted. Same call shape as
        # _perform_approval_action: approve (freeze the snapshot) then fire the
        # submit job immediately.
        # ---------------------------------------------------------------
        # QUOTA ORDER. `_approve_ledger_row` ADVANCES the canonical row, and
        # `apply_scheduler` redrives `approved` rows into `auto_apply_submit` on
        # the next hourly tick — so a quota denial AFTER the advance files a real
        # application while the response says 429. With the reservation ledger ON,
        # `approve()` reserves before its own CAS and that order is already right.
        # The LEGACY metering path (AUTO_APPLY_RESERVE off — the documented
        # rollback lever, so the branch must be correct, not just untested) needs a
        # NON-INCREMENTING pre-check here. The atomic charge stays where it is:
        # charging before the CAS would bill rows that turn out not to be
        # approvable at all.
        reserve_on = application_ledger_service.reserve_enabled()
        if not reserve_on:
            allowed, usage = entitlements_service.check_quota(
                user_email, "auto_submit")
            if not allowed:
                return _quota_exceeded_response(usage)

        ledger_result = _approve_ledger_row(user_email, application_id)
        if ledger_result.get("over_quota"):
            # Defect-G reservation denied inside ledger.approve — the row is NOT
            # approved and NOTHING was charged. 429 (never 401).
            return _quota_exceeded_response(ledger_result.get("usage") or {})
        ledger_advanced = bool(ledger_result.get("approved"))

        # Per-plan auto-submit cap (abuse/safety) — meter BEFORE creating.
        # EXACTLY ONE charge per approval: when the reservation ledger is on,
        # `application_ledger_service.approve` already reserved (and settles) the
        # slot — either for the row it just advanced, or on an EARLIER approval of
        # the same row (the emailed magic link), whose reservation is still frozen
        # on the row while this CAS misses (`approved` is not an approvable state).
        # Keying this branch off `ledger_advanced` ALONE therefore dropped a
        # magic-link-approved row into the route-level charge and reserved the SAME
        # approval a second time under a different key (counter 1 -> 2).
        # Every other path (no canonical row, or reservation gated off) keeps the
        # legacy route-level metering as the single charge.
        if reserve_on and (
                ledger_advanced
                or application_ledger_service.has_auto_submit_reservation(
                    user_email, application_id)):
            usage = ledger_result.get("usage") or {}
        else:
            # G: atomic reserve+complete (no check-then-increment race). Keyed on
            # the application so a duplicate approve (already short-circuited
            # above) can never double-charge even if it slips through.
            allowed, usage = _charge_feature(
                user_email, "auto_submit",
                idempotency_key=f"route-approve:{user_email}:{application_id}")
            if not allowed:
                # The pre-check above passed but the atomic charge lost a
                # concurrent race. NEVER leave an `approved` row behind a 429 —
                # the hourly sweep would submit it.
                if ledger_advanced:
                    _unapprove_ledger_row(user_email, application_id)
                return _quota_exceeded_response(usage)

        record, created = auto_submit_service.create_approval(
            user_email, application_id, answers, source="in_app", url=application_url
        )
        if ledger_advanced:
            # Instant "approve → it applies". Best-effort + idempotent with the
            # sweep; a dispatch failure must never fail the approval response.
            try:
                from services import auto_apply_service as _aas
                _aas.request_immediate_submit(user_email, [application_id])
            except Exception as _e:
                logger.warning("approve: immediate submit enqueue failed for %s: %s",
                               application_id, _e)
        return jsonify({"approval": record, "created": created, "usage": usage,
                        "ledger_approved": ledger_advanced}), 201
    except auto_submit_service.AutoSubmitError as e:
        return _auto_submit_error(e)
    except Exception as e:
        logger.exception("apply/auto-submit approve error: %s", e)
        return jsonify({"error": "Failed to create approval"}), 500


# ------------------------------------------------------------------
# POST /api/apply/auto-submit/cancel — undo within the window
# ------------------------------------------------------------------
@apply_bp.route("/auto-submit/cancel", methods=["POST"])
@jwt_required()
def auto_submit_cancel():
    disabled = _auto_submit_disabled()
    if disabled is not None:
        return disabled
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}
    application_id = InputSanitizer.sanitize_string(
        data.get("application_id") or data.get("job_id") or "", max_length=256
    )
    if not application_id:
        return jsonify({"error": "application_id is required"}), 400
    try:
        record = auto_submit_service.cancel_approval(user_email, application_id)
        # Undo the CANONICAL side too, or the ledger row would still submit while
        # the UI says "cancelled" (the in-app approve now advances it). Only an
        # approved / queued_for_execution row is cancellable; once the executor
        # leased it, this is a logged no-op and the record still reads cancelled.
        ledger_cancelled = auto_submit_service.cancel_ledger(user_email, application_id)
        return jsonify({"approval": record,
                        "ledger_cancelled": ledger_cancelled}), 200
    except auto_submit_service.AutoSubmitError as e:
        # No System-A record (e.g. a pure canonical row): still honour the undo on
        # the ledger side rather than telling the user "not found" while the row
        # marches on to submission.
        if auto_submit_service.cancel_ledger(user_email, application_id):
            return jsonify({"approval": {"application_id": application_id,
                                         "status": "cancelled", "source": "ledger"},
                            "ledger_cancelled": True}), 200
        return _auto_submit_error(e)
    except Exception as e:
        logger.exception("apply/auto-submit cancel error: %s", e)
        return jsonify({"error": "Failed to cancel approval"}), 500


# ------------------------------------------------------------------
# GET /api/apply/auto-submit/pending — the eligible-to-submit queue
# ------------------------------------------------------------------
def _ledger_ready_as_pending(user_email: str) -> list:
    """Bridge System B → the extension: auto-apply LEDGER rows that are APPROVED
    (F: `approved` — a manual go-ahead or a clean `auto` system-approval, snapshot
    frozen) mapped to the extension's pending-record shape. This is what lets the
    extension auto-submit pipeline applications in the USER's own browser — the
    reliable path past reCAPTCHA the headless fleet cannot clear. Best-effort;
    never raises past the caller."""
    try:
        from services import application_ledger_service as ledger
        rows = ledger.list_applications(user_email, status=ledger.STATUS_APPROVED, limit=100)
    except Exception as e:  # pragma: no cover - defensive
        logger.warning("auto-submit pending: ledger bridge failed: %s", e)
        return []
    out = []
    for r in rows:
        url = r.get("apply_url")
        if not url:
            continue
        out.append({
            "application_id": r.get("application_id"),
            "apply_url": url, "url": url,
            "status": "approved",       # `approved` == cleared-to-submit for the extension
            "eligible": True,
            "ats": r.get("ats_family"),
            "title": r.get("title"), "company": r.get("company"),
            "source": "ledger",
        })
    return out


@apply_bp.route("/auto-submit/pending", methods=["GET"])
@jwt_required()
def auto_submit_pending():
    disabled = _auto_submit_disabled()
    if disabled is not None:
        return disabled
    user_email = get_jwt_identity()
    try:
        resp = auto_submit_service.list_pending_eligible(user_email)  # {"pending":[...],"waiting":[...]}
        pending = list(resp.get("pending") or [])
        # Dedupe against BOTH buckets: an in-app approval creates a System-A
        # record that sits in `waiting` for its 60s undo window while the fold
        # bridge already reports the same canonical row — deduping only against
        # `pending` rendered that row TWICE for the whole undo window.
        seen = {p.get("application_id") for p in pending}
        seen |= {w.get("application_id") for w in (resp.get("waiting") or [])}
        # E2 (defect E): when the approval fold is flipped on, surface CANONICAL
        # ledger rows (ready_for_review + approved/queued_for_execution +
        # needs_input/waiting_human/submission_unknown) LABELED with `status` +
        # `already_approved` so H's FE can render approved rows read-only and
        # attention holds in their own section. Dark by default → the legacy
        # `approved`-only bridge below runs unchanged until AUTO_APPLY_APPROVAL_FOLD
        # is on.
        if auto_submit_service.approval_fold_enabled():
            bridge = auto_submit_service.list_canonical_approvals(user_email)
        else:
            bridge = _ledger_ready_as_pending(user_email)
        for row in bridge:
            if row["application_id"] not in seen:
                pending.append(row)
        resp["pending"] = pending
        return jsonify(resp), 200
    except Exception as e:
        logger.exception("apply/auto-submit pending error: %s", e)
        return jsonify({"error": "Failed to load pending approvals"}), 500


# ------------------------------------------------------------------
# POST /api/apply/auto-submit/mark-submitted — extension reports the click
# ------------------------------------------------------------------
@apply_bp.route("/auto-submit/mark-submitted", methods=["POST"])
@jwt_required()
def auto_submit_mark_submitted():
    disabled = _auto_submit_disabled()
    if disabled is not None:
        return disabled
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}
    application_id = InputSanitizer.sanitize_string(
        data.get("application_id") or data.get("job_id") or "", max_length=256
    )
    if not application_id:
        return jsonify({"error": "application_id is required"}), 400
    # Bridge: if this is an auto-apply LEDGER row (the extension submitted a
    # pipeline application in the user's browser), record it on the ledger.
    try:
        from services import application_ledger_service as ledger
        app = ledger.get_application(user_email, application_id)
        # F: the extension submits an APPROVED row in the user's own browser. Walk
        # it through the execution lease (approved → queued_for_execution →
        # running → submitted) so the ledger reflects a real submission.
        _bridge_states = (ledger.STATUS_APPROVED, ledger.STATUS_QUEUED_FOR_EXECUTION,
                          ledger.STATUS_RUNNING)
        if app and app.get("status") in _bridge_states:
            st = app.get("status")
            if st == ledger.STATUS_APPROVED:
                ledger.transition(user_email, application_id,
                                  ledger.STATUS_QUEUED_FOR_EXECUTION)
                st = ledger.STATUS_QUEUED_FOR_EXECUTION
            if st == ledger.STATUS_QUEUED_FOR_EXECUTION:
                ledger.transition(user_email, application_id, ledger.STATUS_RUNNING)
            ledger.mark_submitted(user_email, application_id)
            return jsonify({"approval": {"application_id": application_id,
                                         "status": "submitted", "source": "ledger"}}), 200
    except Exception as e:  # fall through to System A on any ledger miss
        logger.info("auto-submit mark: ledger bridge miss for %s (%s)", application_id, e)
    try:
        record = auto_submit_service.mark_submitted(user_email, application_id)
        return jsonify({"approval": record}), 200
    except auto_submit_service.AutoSubmitError as e:
        return _auto_submit_error(e)
    except Exception as e:
        logger.exception("apply/auto-submit mark-submitted error: %s", e)
        return jsonify({"error": "Failed to mark submitted"}), 500


# ==================================================================
# AUTO-APPLY LEDGER (Tranche 1 §1) — enqueue a job into the applications ledger.
#
# The dedup gate + the unique (user_email, job_identity) index make a duplicate
# application STRUCTURALLY impossible. All business failures are 400/404/409 —
# never 401. Long work (form recon / answer resolution) is NOT done here: this
# only writes the ledger row; the Tranche 2 gather job does the rest.
# ==================================================================
@apply_bp.route("/queue", methods=["POST"])
@jwt_required()
def queue_application():
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}

    # Sanitize every untrusted field BEFORE it reaches the ledger / a Mongo
    # filter (job_identity is derived from company+title+jd_text).
    company = InputSanitizer.sanitize_string(data.get("company", "") or "", max_length=300)
    title = InputSanitizer.sanitize_string(data.get("title", "") or "", max_length=300)
    jd_text = InputSanitizer.sanitize_string(data.get("jd_text", "") or "", max_length=20000)
    if not company or not title:
        return jsonify({"error": "company and title are required"}), 400

    source = InputSanitizer.sanitize_string(data.get("source", "") or "", max_length=40) or "manual"
    apply_url = InputSanitizer.sanitize_string(data.get("apply_url", "") or "", max_length=2000)

    try:
        # Fast pre-enqueue dedup: if a live/handled (or user-skipped) ledger row
        # already covers this (user, posting), do NOT re-offer it.
        identity = application_ledger_service.normalized_job_identity(company, title, jd_text)
        skip, existing = application_ledger_service.dedup_gate(user_email, identity)
        if skip:
            return jsonify({
                "application": existing,
                "skipped": True,
                "reason": "already_handled",
            }), 200

        # create_application re-sanitizes ats_family/tenant/posting_closes_at and
        # resolves the insert-conflict race deterministically (unique index).
        record, outcome = application_ledger_service.create_application(
            user_email,
            company=company,
            title=title,
            jd_text=jd_text,
            source=source,
            apply_url=apply_url,
            ats_family=data.get("ats_family"),
            tenant=data.get("tenant"),
            posting_closes_at=data.get("posting_closes_at"),
            # Pins the canonical inventory row so the posting survives the
            # rolling 7-day retention window (archived to S3, verified before
            # any delete). Absent for postings that did not come from inventory.
            posting_job_id=data.get("posting_job_id") or data.get("job_id"),
        )

        # Enqueue recon/gather for freshly-created (or requeued) rows so the
        # form is reconned → answers resolved → row transitioned without waiting
        # for the hourly sweep. Skipped for already-handled duplicates. The
        # _process_job "auto_apply_gather" branch now exists; failures here are
        # non-fatal (the sweep still picks the row up).
        if outcome in ("created", "requeued"):
            try:
                from services.resume_service import get_resume_service, ResumeService
                aid = record.get("application_id")
                payload = {"application_id": aid, "user_email": user_email}
                job_id = get_resume_service().create_job("auto_apply_gather", payload,
                                                         user_email=user_email)
                ResumeService.invoke_async(job_id, "auto_apply_gather", payload)
            except Exception as _e:
                logger.warning("apply/queue: gather enqueue failed for %s: %s",
                               record.get("application_id"), _e)
        return jsonify({"application": record, "outcome": outcome}), 201
    except application_ledger_service.ApplicationLedgerError as e:
        return jsonify({"error": e.error, "message": e.message}), e.status
    except Exception as e:
        logger.exception("apply/queue error: %s", e)
        return jsonify({"error": "Failed to queue application"}), 500


# ==================================================================
# RESUME-AFTER-ANSWER (AUTOAPPLY_REPAIR_SPEC §3) — the loop that makes
# `needs_input` recoverable instead of a terminal dead end.
#
# The user answers the questions gather could not resolve; we bank each answer in
# the answer library (so it is never asked again), re-resolve what is still open,
# and either return the SHRUNKEN `remaining` list or advance the row to
# ready_for_review — honouring the autonomy mode, so aggressive/autopilot goes
# straight through approve + submit. Thin route: validate + authorize + delegate;
# all of the logic is auto_apply_service.resume_after_answers.
#
# Rides the existing /api/apply/* edge route (jobs Lambda) — no new Terraform
# prefix needed. Business failures are 400/403/404/409/429 — NEVER 401.
# ==================================================================
_MAX_NEEDS_INPUT_ANSWERS_BYTES = 64 * 1024


@apply_bp.route("/needs-input/answer", methods=["POST"])
@jwt_required()
@entitlements_service.require_feature("auto_apply")
def needs_input_answer():
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}

    # Sanitize the identifier BEFORE it can reach a Mongo filter.
    application_id = InputSanitizer.sanitize_string(
        data.get("application_id") or "", max_length=64)
    if not application_id:
        return jsonify({"error": "invalid_request",
                        "message": "application_id is required"}), 400

    answers = data.get("answers")
    if not isinstance(answers, dict):
        return jsonify({
            "error": "invalid_answers",
            "message": "answers (an object of {field_id: value}) is required",
        }), 400
    try:
        import json as _json
        if len(_json.dumps(answers, default=str)) > _MAX_NEEDS_INPUT_ANSWERS_BYTES:
            return jsonify({"error": "invalid_answers",
                            "message": "answers payload too large"}), 400
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_answers",
                        "message": "answers is not serializable"}), 400

    # Imported OUTSIDE the try so the typed-error handlers below always resolve.
    from services import auto_apply_service

    try:
        result = auto_apply_service.resume_after_answers(
            user_email, application_id, answers)
        if result.pop("quota_exceeded", False):
            # The answers ARE saved and the row IS in review — the user is just
            # out of auto-submit slots, so it waits for an approve/upgrade. 429
            # per the §3 contract, with the full state so the FE can still render.
            body, status = _quota_exceeded_response(result.pop("usage", {}) or {})
            payload = body.get_json()
            payload.update(result)
            return jsonify(payload), status
        return jsonify(result), 200
    except auto_apply_service.AutoApplyError as e:
        # 400 invalid_answers / 409 not_in_needs_input — never 401.
        return jsonify({"error": e.error, "message": e.message}), e.status
    except application_ledger_service.ApplicationLedgerError as e:
        return jsonify({"error": e.error, "message": e.message}), e.status
    except Exception as e:
        logger.exception("apply/needs-input answer error: %s", e)
        return jsonify({"error": "resume_failed",
                        "message": "We couldn't save your answers. Please try again."}), 500


@apply_bp.route("/needs-input/wall-cleared", methods=["POST"])
@jwt_required()
@entitlements_service.require_feature("auto_apply")
def needs_input_wall_cleared():
    """The user finished a browser wall on the employer's site — resume now.

    A CAPTCHA / email-verification / candidate-account wall is cleared on the
    EMPLOYER's side, so nothing tells us when it happened. This is that signal:
    the FE calls it when the user comes back from the employer tab. It puts the
    row back on the automated re-check ladder from the top and drives one
    re-check immediately, so a cleared wall resumes in seconds instead of
    waiting out a four-hour backoff step (or, before this, being written off).

    We never SOLVE a wall — this route only re-observes one the human cleared.
    """
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}
    application_id = InputSanitizer.sanitize_string(
        data.get("application_id") or "", max_length=64)
    if not application_id:
        return jsonify({"error": "invalid_request",
                        "message": "application_id is required"}), 400

    from services import auto_apply_service

    try:
        return jsonify(auto_apply_service.resume_after_wall(
            user_email, application_id)), 200
    except auto_apply_service.NoWallToResume as e:
        return jsonify({"error": "no_wall_to_resume", "message": str(e)}), 409
    except application_ledger_service.ApplicationLedgerError as e:
        return jsonify({"error": e.error, "message": e.message}), e.status
    except Exception as e:
        logger.exception("apply/needs-input wall-cleared error: %s", e)
        return jsonify({"error": "resume_failed",
                        "message": "We couldn't re-check that application. "
                                   "Please try again."}), 500


# ==================================================================
# ATS CREDENTIAL VAULT (Tranche 1 §4) — server-managed ATS logins.
#
# The password is ALWAYS server-generated: the client never sends one (a PUT
# carrying a password is rejected). Reveal is a single, audited plaintext egress
# gated by a FRESH step-up re-auth + tight rate limit. Every route is
# @jwt_required and user_email-scoped; typed CredentialError maps to
# 400/403/404/409/429/503 — never 401.
#
# The step-up factor is chosen by the ACCOUNT, not by the client: an OAuth-only
# signup (the primary path) has no password_hash, so demanding one made the
# reveal permanently unreachable. reveal_reauth_service owns the decision and
# GET /credentials/reauth-methods publishes it, so the FE never has to infer
# capability from an error.
# ==================================================================
def _credential_error(e: "ats_credential_service.CredentialError"):
    return jsonify({"error": e.error, "message": e.message}), e.status


def _reauth_error(e: "reveal_reauth_service.ReauthError"):
    return jsonify({"error": e.error, "message": e.message}), e.status


@apply_bp.route("/credentials", methods=["GET"])
@jwt_required()
def list_ats_credentials():
    """Metadata only — the encrypted password_blob NEVER leaves the service."""
    user_email = get_jwt_identity()
    try:
        return jsonify({"credentials": ats_credential_service.list_credentials(user_email)}), 200
    except ats_credential_service.CredentialError as e:
        return _credential_error(e)
    except Exception as e:
        logger.exception("apply/credentials list error: %s", e)
        return jsonify({"error": "Failed to load credentials"}), 500


@apply_bp.route("/credentials", methods=["PUT"])
@jwt_required()
def put_ats_credential():
    """Create or rotate a credential. The vault generates the password — reject
    ANY client-supplied secret so a phished/reused personal password can't land."""
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}

    if any(k in data for k in ("password", "secret", "password_blob")):
        return jsonify({
            "error": "password_not_accepted",
            "message": "The vault generates and manages the password; do not send one.",
        }), 400

    try:
        result = ats_credential_service.store_or_rotate(
            user_email,
            data.get("ats_family"),
            data.get("tenant", ""),
            data.get("username", ""),
        )
        return jsonify(result), 200
    except ats_credential_service.CredentialError as e:
        return _credential_error(e)
    except Exception as e:
        logger.exception("apply/credentials put error: %s", e)
        return jsonify({"error": "Failed to store credential"}), 500


@apply_bp.route("/credentials/reauth-methods", methods=["GET"])
@jwt_required()
def ats_reveal_reauth_methods():
    """Which step-up factors THIS account can complete, so the reveal dialog can
    render the right one instead of guessing from a 403.

    Reads the caller's own account only (JWT identity) — no lookup by a
    client-supplied address, so this can't be used to probe other accounts."""
    user_email = get_jwt_identity()
    try:
        view = reveal_reauth_service.methods_view(user_email)
        view["challenge"] = reveal_reauth_service.peek_challenge(user_email)
        return jsonify(view), 200
    except reveal_reauth_service.ReauthError as e:
        return _reauth_error(e)
    except Exception as e:
        logger.exception("apply/credentials reauth-methods error: %s", e)
        return jsonify({"error": "Failed to load verification options"}), 500


@apply_bp.route("/credentials/reveal/challenge", methods=["POST"])
@jwt_required()
def ats_reveal_challenge():
    """Mail a single-use code to the account's REGISTERED address.

    The destination is the JWT identity — the request body cannot name one. The
    service rate-limits sends across containers, keeps at most one live code per
    user, stores only its bcrypt hash, and refuses (503) rather than let the
    dev/ops console fallback print a working code."""
    user_email = get_jwt_identity()
    try:
        return jsonify(reveal_reauth_service.send_email_code(user_email)), 200
    except reveal_reauth_service.ReauthError as e:
        return _reauth_error(e)
    except Exception as e:
        logger.exception("apply/credentials reveal challenge error: %s", e)
        return jsonify({"error": "Failed to send verification code"}), 500


@apply_bp.route("/credentials/reveal", methods=["POST"])
@jwt_required()
def reveal_ats_credential():
    """Reveal-on-demand: a fresh step-up re-auth (account password OR an emailed
    single-use code), a tight per-user rate limit, and a hard-required audit
    write BEFORE the decrypt inside the service."""
    user_email = get_jwt_identity()

    # Tight rate limit — a reveal is a sensitive plaintext egress. Counted
    # before any factor is examined, so it also bounds code/password guessing.
    limiter = get_rate_limiter()
    if limiter.is_rate_limited(
        f"cred_reveal:{user_email}", max_requests=5, window_seconds=300
    ):
        return jsonify({
            "error": "rate_limited",
            "message": "Too many reveal attempts. Try again in a few minutes.",
        }), 429

    data = request.get_json(silent=True) or {}

    # Fresh re-auth. Neither secret is ever logged; the service picks the method
    # from what was supplied and enforces what the account actually supports.
    try:
        method = reveal_reauth_service.verify(
            user_email, password=data.get("password"), code=data.get("code")
        )
    except reveal_reauth_service.ReauthError as e:
        return _reauth_error(e)
    except Exception as e:
        logger.exception("apply/credentials reveal reauth error: %s", e)
        return jsonify({"error": "Failed to reveal credential"}), 500

    try:
        secret = ats_credential_service.reveal(
            user_email, data.get("ats_family"), data.get("tenant", "")
        )
    except ats_credential_service.CredentialError as e:
        return _credential_error(e)
    except Exception as e:
        logger.exception("apply/credentials reveal error: %s", e)
        return jsonify({"error": "Failed to reveal credential"}), 500

    if method == reveal_reauth_service.METHOD_EMAIL_CODE:
        # The code did its job — drop the consumed row rather than leave it for
        # the TTL sweep.
        reveal_reauth_service.clear_for_user(user_email)
    return jsonify(secret), 200


@apply_bp.route("/credentials/reset", methods=["POST"])
@jwt_required()
def reset_ats_credential():
    """User-initiated reset (Tranche 1 stub): rotates the stored secret NOW and
    flags pending_ats_reset for the Tranche 2 Oracle forgot-password flow."""
    user_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(ats_credential_service.request_reset(
            user_email, data.get("ats_family"), data.get("tenant", "")
        )), 200
    except ats_credential_service.CredentialError as e:
        return _credential_error(e)
    except Exception as e:
        logger.exception("apply/credentials reset error: %s", e)
        return jsonify({"error": "Failed to reset credential"}), 500


# ==================================================================
# EMAIL MAGIC-LINK APPROVAL (Tranche 1 §2) — PUBLIC route.
#
# Authorization is the signed, single-use token (verified via
# approval_token_service.verify_and_claim), NOT a JWT — same trust model as the
# SES/Stripe webhooks. Deliberately NO @jwt_required: a 401 here would wrongly
# trip the FE force-logout. All failures return a self-contained HTML page with
# 403/409/503 — NEVER 401. Every action is idempotent.
# ==================================================================
def _approve_link_page(title: str, message: str, status: int = 200) -> Response:
    """A tiny, self-contained (no external assets) confirmation page. Title and
    message are STATIC strings here — no untrusted input is interpolated."""
    html = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>{title}</title></head>"
        "<body style='font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
        "max-width:480px;margin:64px auto;padding:0 20px;text-align:center;color:#1a1a2e'>"
        f"<h2 style='margin:0 0 12px'>{title}</h2>"
        f"<p style='color:#444;line-height:1.5'>{message}</p>"
        "</body></html>"
    )
    return Response(html, status=status, mimetype="text/html")


_APPROVE_LINK_ERRORS = {
    "invalid_link": ("Link not valid",
                     "This approval link isn't valid. It may have been altered, "
                     "or replaced by a newer email."),
    "link_expired": ("Link expired",
                     "This approval link has expired. Open the app to review your matches."),
    "link_already_used": ("Already done",
                          "You've already used this link — no further action was taken."),
    "approval_links_unavailable": ("Temporarily unavailable",
                                   "Approval links are briefly unavailable. Please try again "
                                   "shortly, or open the app."),
}


def _app_applications_url(token: str = "") -> str:
    """The in-app applications view an approve/review link lands on.

    J (stale deep links): the canonical applications route on the migrated `/next`
    shell is ``/app/apply`` (jobpilot-frontend App.tsx — its index child
    redirects to the `tracker` tab). The legacy bare ``/applications`` no longer
    routes, so email approve/review links must target the `/next` route. Matches
    the mailbox forward convention (``/app/apply/<thread>``).

    P1-APPROVE-GET: for an approve/skip link the (unconsumed) ``token`` is passed
    through as ``?approve=<token>`` so the authenticated confirmation surface can
    submit it back via the CSRF-safe POST — the GET itself never mutates."""
    from utils.config import AppUrlsConfig
    base = f"{AppUrlsConfig.FRONTEND_URL}/app/apply"
    if token:
        return f"{base}?approve={quote(token, safe='')}"
    return base


def _perform_approval_action(action: str, user_email: str,
                             application_ids: list) -> dict:
    """The MUTATION behind an approve/skip magic-link — invoked ONLY from the
    authenticated, CSRF-safe POST (never a bare GET). Returns a JSON-able result.

    Mirrors the pre-P1-APPROVE-GET GET-handler body verbatim (F snapshot freeze +
    instant submit), but now guarded by a real JWT identity + owner-bound token."""
    if action in ("approve_all", "approve_one"):
        # F: approve ONLY rows that reached `ready_for_review`, freezing an
        # immutable snapshot per row (approved_by="user"). A row still gathering /
        # awaiting answers is NOT approvable — `moved` is 0 and the client shows a
        # plain "not ready yet" state (never an error, never 401).
        from services import auto_apply_service as _aas
        moved = application_ledger_service.approve(
            user_email, application_ids, approved_by="user",
            snapshot_provider=lambda aid: _aas.build_approval_snapshot(
                user_email, aid))
        if moved:
            # Fire submission immediately on approval instead of waiting for the
            # hourly sweep (best-effort; gated by AUTO_SUBMIT_ENABLED, idempotent
            # with the sweep). This is what makes "approve → it applies" instant.
            try:
                _aas.request_immediate_submit(user_email, application_ids)
            except Exception as _e:  # never let the response fail on this
                logger.warning("approve-link immediate submit enqueue failed: %s", _e)
        return {"action": action, "approved": moved, "ready": bool(moved)}

    if action == "skip":
        moved = application_ledger_service.user_skip(user_email, application_ids)
        return {"action": action, "skipped": moved}

    # Unreachable: the token action set is whitelisted at verify time.
    return {"action": action, "noop": True}


@apply_bp.route("/approve-link", methods=["GET"])
def approve_link():
    """PUBLIC, NON-MUTATING magic-link landing (P1-APPROVE-GET, control C17).

    A GET must never mutate state (a prefetch, an email-scanner, a shared/leaked
    link, or a CSRF cannot approve anything). This route only VERIFIES the signed
    token (peek — the single use is NOT consumed) and 302-redirects into the app:
      * `review`                      → the applications view;
      * `approve_all|approve_one|skip`→ the applications view carrying the token as
        ``?approve=<token>`` so the authenticated SPA can complete the action via
        the CSRF-safe ``POST /api/apply/approve-link``.
    Invalid/expired links show a self-contained page. NEVER 401."""
    token = request.args.get("token", "")
    try:
        claim = approval_token_service.verify(token)
    except approval_token_service.ApprovalTokenError as e:
        title, message = _APPROVE_LINK_ERRORS.get(
            e.error, ("Link problem", "This link could not be used.")
        )
        return _approve_link_page(title, message, status=e.status)

    action = claim.get("action")
    if action == "review":
        return redirect(_app_applications_url(), code=302)
    # approve_all / approve_one / skip: hand the still-unclaimed token to the
    # authenticated confirmation surface — the GET itself performs NO mutation.
    return redirect(_app_applications_url(token), code=302)


@apply_bp.route("/approve-link", methods=["POST"])
@jwt_required()
def approve_link_confirm():
    """AUTHENTICATED, CSRF-safe completion of a magic-link approval
    (P1-APPROVE-GET). CSRF-safe because authorization is a JWT Bearer in the
    Authorization header — an attacker page cannot forge it cross-site (no
    ambient cookie). The single-use token is consumed HERE (verify_and_claim),
    and the claim's owner MUST match the JWT identity. Business failures are
    400/403/409 — NEVER 401."""
    jwt_email = get_jwt_identity()
    data = request.get_json(silent=True) or {}
    token = data.get("token") or request.args.get("token") or ""
    if not token or not isinstance(token, str):
        return jsonify({"error": "token is required"}), 400

    try:
        claim = approval_token_service.verify_and_claim(token)
    except approval_token_service.TokenAlreadyUsed as e:
        # Idempotent single-use: the link already did its job. `review` is a
        # harmless no-op; other actions report "already done" (409, never 401).
        if (e.payload or {}).get("action") == "review":
            return jsonify({"ok": True, "action": "review", "already_used": True}), 200
        return jsonify({"error": "link_already_used",
                        "message": "You've already used this link, so no further "
                                   "action was taken."}), 409
    except approval_token_service.ApprovalTokenError as e:
        # Signature/shape/expiry failure (403/503) — a broken link, not a bad JWT.
        return jsonify({"error": e.error, "message": e.message}), e.status

    action = claim.get("action")
    token_email = claim.get("user_email")
    application_ids = claim.get("application_ids") or []

    # Owner binding: the token's subject MUST be the authenticated caller. A
    # mismatch (a link claimed by the wrong signed-in account) is a business
    # authorization failure — 403, never 401.
    if not token_email or token_email != jwt_email:
        logger.warning("approve-link POST owner mismatch for jti-scoped action")
        return jsonify({"error": "not_authorized",
                        "message": "This approval link is for a different account."}), 403

    if action == "review":
        return jsonify({"ok": True, "action": "review"}), 200

    try:
        result = _perform_approval_action(action, jwt_email, application_ids)
        return jsonify({"ok": True, **result}), 200
    except application_ledger_service.ApplicationLedgerError as e:
        status = e.status if e.status in (400, 403, 409) else 409
        return jsonify({"error": e.error, "message": e.message}), status
    except Exception as e:
        logger.exception("apply/approve-link POST action error: %s", e)
        return jsonify({"error": "action_failed",
                        "message": "We couldn't complete that action. Please open "
                                   "the app."}), 500


# ==================================================================
# TODAY INBOX — the unified "N items need you today" feed.
#
# Read-only aggregator over four pending-decision surfaces (ledger needs_input,
# auto-submit approvals, Gmail suggestions, batch "did you apply?"). Each source
# is guarded + error-isolated inside the service, so a disabled feature or a
# failing source contributes nothing and never 500s the feed. No entitlement
# spend, no LLM. Scoped to the JWT identity. Rides the existing /api/apply/*
# edge route (jobs Lambda) — no new Terraform route needed.
# ==================================================================
@apply_bp.route("/today-inbox", methods=["GET"])
@jwt_required()
def today_inbox():
    user_email = get_jwt_identity()
    try:
        return jsonify(today_inbox_service.get_today_inbox(user_email)), 200
    except Exception as e:
        logger.exception("apply/today-inbox error: %s", e)
        return jsonify({"error": "Failed to load today inbox"}), 500
