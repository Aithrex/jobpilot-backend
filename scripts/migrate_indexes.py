"""Production-readiness MongoDB index migration for JobPilot (`aspirely_db`).

The codebase defines almost no indexes in-repo, so virtually every recurring
filter/sort is a COLLSCAN — the #1 latent perf risk flagged by the audit. This
ONE idempotent script creates an index for every confirmed hot access pattern
(plus the new connect-OAuth / per-provider collections added this session, incl.
a TTL on the short-lived CSRF-state collection).

Each spec below was derived by READING the query that uses it; the call site is
cited in the comment next to the spec. We only index fields actually used in
find/sort, only set `unique=True` where the calling code guarantees uniqueness
(UUID keys or upsert-on-key), and only set a TTL where a doc carries a real
expiry timestamp it should be reaped at.

Safety / idempotency:
  * `create_index` is idempotent BY NAME — re-running with the same name + keys +
    options is a no-op. Every spec passes an explicit `name=` and `background=True`.
  * Each creation is wrapped in try/except and logged as created / exists / FAILED;
    one failure never aborts the rest.
  * `--dry-run` logs exactly what it WOULD ensure, touching nothing.
  * Some indexes are ALSO created opportunistically by app code at runtime
    (`scripts/migrate_users_v2.py`, `services/job_service.py:241-243`). We re-assert
    them here with matching keys/options so a fresh DB is fully covered up front;
    a matching re-assert is a no-op, a conflicting one is caught and logged.

Requires a LIVE MongoDB connection (singleton `utils.db_connect.DBConnect`).

Usage:
    python scripts/migrate_indexes.py            # apply (idempotent, safe to re-run)
    python scripts/migrate_indexes.py --dry-run  # preview only, no writes
"""
import sys
from collections import defaultdict
from pathlib import Path

# Mirror local.py path wiring so `utils.*` resolve from the shared layer.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shared" / "python"))
sys.path.insert(0, str(ROOT))

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

from pymongo import ASCENDING, DESCENDING  # noqa: E402
from pymongo.errors import OperationFailure, PyMongoError  # noqa: E402
from utils.db_connect import DBConnect  # noqa: E402


# ---------------------------------------------------------------------------
# Index specs: (collection, keys, options)
#   options always carries `name`; `background` is injected below.
#   The trailing comment cites the query that justifies the index.
# ---------------------------------------------------------------------------
INDEX_SPECS = [
    # === users (identity = email; OAuth subject lookups) ===================
    # oauth_service.upsert_user: users.find_one({"email": email}); usage_service,
    # overview_service, tech_chronicle all key on email. (also in migrate_users_v2)
    ("users", [("email", ASCENDING)], {"unique": True, "name": "email_unique"}),
    # oauth_service.upsert_user:329-338 find_one({f"oauth_identities.{p}.subject"}).
    # Sparse: only users with that provider linked carry the field.
    # UNIQUE since 2026-11-15: one provider identity, one account. A database
    # that still has the older non-unique `oauth_<provider>_subject` index
    # reports a conflict here; `scripts/migrate_auth_indexes.py --apply`
    # checks for duplicates and swaps them.
    ("users", [("oauth_identities.google.subject", ASCENDING)],
     {"sparse": True, "unique": True, "name": "oauth_google_subject_unique"}),
    ("users", [("oauth_identities.github.subject", ASCENDING)],
     {"sparse": True, "unique": True, "name": "oauth_github_subject_unique"}),
    ("users", [("oauth_identities.linkedin.subject", ASCENDING)],
     {"sparse": True, "unique": True, "name": "oauth_linkedin_subject_unique"}),
    ("users", [("oauth_identities.microsoft.subject", ASCENDING)],
     {"sparse": True, "unique": True, "name": "oauth_microsoft_subject_unique"}),
    ("users", [("oauth_identities.apple.subject", ASCENDING)],
     {"sparse": True, "unique": True, "name": "oauth_apple_subject_unique"}),

    # === resume_assets (Resume Platform v3 §1.1 — canonical resume store) ==
    # One doc per uploaded file; resume_id is the immutable uuid4-hex key
    # (resume_access.get_asset / save_parsed_fields filter {resume_id}).
    ("resume_assets", [("resume_id", ASCENDING)],
     {"unique": True, "name": "resume_id_unique"}),
    # resume_access.get_active_structured fallback + /versions listing:
    # find({user_email, ...}) sort created_at/parsed_at desc.
    ("resume_assets", [("user_email", ASCENDING), ("created_at", DESCENDING)],
     {"name": "user_email_created_at"}),
    # Account erasure walks the {user_id}-owned assets.
    ("resume_assets", [("user_id", ASCENDING)],
     {"sparse": True, "name": "user_id_sparse"}),
    # Guest-owned assets (attach_parsed_resume / retention).
    ("resume_assets", [("guest_id", ASCENDING)],
     {"sparse": True, "name": "guest_id_sparse"}),
    # Upload dedup: resume.py upload route find({user_email, content_hash,
    # parse_status:'parsed'}).
    ("resume_assets", [("content_hash", ASCENDING), ("user_email", ASCENDING)],
     {"name": "content_hash_user_email"}),
    # Guest retention TTL: only guest-owned assets carry a real purge_after;
    # partialFilterExpression keeps user assets exempt (spec 1.1).
    ("resume_assets", [("purge_after", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_purge_after",
      "partialFilterExpression": {"owner_type": "guest"}}),

    # === user_resumes (LEGACY reader seam) ================================
    # v3 moved canonical storage to resume_assets; a handful of Phase B
    # matching readers (daily_pipeline_service, jd_match_scorer, job_service)
    # still query {user_email, structured:exists} sort parsed_at — keep this
    # index until those readers move to resume_access.
    ("user_resumes", [("user_email", ASCENDING), ("parsed_at", DESCENDING)],
     {"name": "user_email_parsed_at"}),

    # === resume_jobs (async-job polling backbone) =========================
    # resume_service: insert/find/update_one({job_id}); get_job adds user_email scope.
    # job_id is a uuid4 → unique is safe and protects polling correctness.
    ("resume_jobs", [("job_id", ASCENDING)], {"unique": True, "name": "job_id_unique"}),
    ("resume_jobs", [("user_email", ASCENDING)], {"name": "user_email_idx"}),
    # v3 §1.3: settled jobs (complete_job/fail_job) stamp expire_at = now+7d;
    # TTL reaps them. In-flight jobs carry no expire_at and are untouched.
    ("resume_jobs", [("expire_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expire_at"}),
    # v3 §1.3: optional caller-supplied dedup key (create_job) — unique sparse
    # so client retries can't double-dispatch.
    ("resume_jobs", [("idempotency_key", ASCENDING)],
     {"unique": True, "sparse": True, "name": "idempotency_key_unique"}),

    # === resume_assessments (assessment-v2 authoritative store) ============
    # assessment_service.ensure_indexes — unique assessment_id; owner-scoped
    # idempotency; retrieval by record/version/format; dependency reuse.
    # No TTL: assessments referenced by saved versions must remain retrievable.
    ("resume_assessments", [("assessment_id", ASCENDING)],
     {"unique": True, "name": "assessment_id_unique"}),
    ("resume_assessments", [("owner_scope", ASCENDING), ("idempotency_key", ASCENDING)],
     {"unique": True, "name": "owner_idempotency_unique",
      "partialFilterExpression": {"idempotency_key": {"$type": "string"}}}),
    ("resume_assessments",
     [("owner_scope", ASCENDING), ("record_id", ASCENDING), ("version_id", ASCENDING),
      ("format", ASCENDING), ("created_at", DESCENDING)],
     {"name": "owner_record_version_format_created"}),
    ("resume_assessments", [("dependency_fingerprint", ASCENDING)],
     {"sparse": True, "name": "dependency_fingerprint_idx"}),
    ("resume_assessments",
     [("owner_scope", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)],
     {"name": "owner_status_created"}),

    # === usage counters (atomic $inc upserts) =============================
    # usage_service:65 tailor_usage.find_one({email, date}); :90 $inc upsert on it.
    ("tailor_usage", [("email", ASCENDING), ("date", ASCENDING)],
     {"unique": True, "name": "email_date_unique"}),
    # === quota ledger (Resume Platform v3 §1.6 — atomic tailor quota) ======
    # quota_counters needs NO extra index: its key is the implicit unique _id
    # ("tailor:{pool_key}:{date}") that reserve's find_one_and_update targets.
    # quota_ledger: entry_id is the settle key (complete_entry/refund_entry
    # find_one_and_update {entry_id, state}); uuid4 → unique.
    ("quota_ledger", [("entry_id", ASCENDING)],
     {"unique": True, "name": "entry_id_unique"}),
    # Caller-supplied dedup key (reserve / reserve_tailor idempotency).
    #
    # SCOPED, not global. The old `idempotency_key_unique` made the key namespace
    # CROSS-TENANT and PERPETUAL, which is exactly how the match sweep's daily cap
    # stopped binding: `normalized_job_identity` is derived from the SHARED
    # job_postings row, so every user matching one posting produces the same key,
    # and the global unique index meant the second user's insert collided with the
    # first user's entry (while the owner-less lookup in quota_ledger_service
    # happily returned that foreign reservation). The namespace that matches the
    # lookup filter (`quota_ledger_service._idem_filter`) is
    # (user_email, feature, date, idempotency_key): idempotent for ONE owner
    # within ONE feature period, and expiring with that period.
    #
    # partialFilterExpression (NOT sparse): a compound sparse index still indexes
    # every doc that has ANY of the keys, and every entry carries user_email —
    # so the entries WITHOUT an idempotency_key would collide with each other.
    ("quota_ledger", [("user_email", ASCENDING), ("feature", ASCENDING),
                      ("date", ASCENDING), ("idempotency_key", ASCENDING)],
     {"unique": True, "name": "user_feature_date_idempotency_unique",
      "partialFilterExpression": {"idempotency_key": {"$exists": True}}}),
    # Per-actor daily reads: entries_count_for_users filters
    # {user_email $in, date, state $in}.
    ("quota_ledger", [("user_email", ASCENDING), ("date", ASCENDING)],
     {"name": "user_email_date"}),
    # TTL: a ledger entry is only meaningful inside its own quota period (the
    # longest is monthly), and the counter it settles is keyed by that period.
    # Without a TTL the collection grows forever AND stale idempotency keys keep
    # answering lookups from long-closed periods. 60 days outlives the longest
    # period plus audit slack; `reserved_at` is stamped on every entry.
    ("quota_ledger", [("reserved_at", ASCENDING)],
     {"expireAfterSeconds": 60 * 24 * 3600, "name": "ttl_reserved_at"}),
    # feature_usage real doc shape is {user_email, date, feature} — confirmed at
    # entitlements_service.py:241 (find_one) and :273 ($inc upsert). Matches the
    # existing migrate_users_v2 index name so this is a clean no-op re-assert.
    ("feature_usage", [("user_email", ASCENDING), ("date", ASCENDING), ("feature", ASCENDING)],
     {"unique": True, "name": "user_date_feature_unique"}),

    # === saved_jobs =======================================================
    # DEFECT L FIX: dedup is PER-USER, not global. A source-prefixed job_id
    # ("{source}:{id}", job_service:1588) is a per-posting canonical id SHARED
    # across users; the OLD global unique on job_id alone (job_id_1) blocked user
    # B from saving a posting user A already saved (upsert filter {job_id,
    # user_email} matched nothing -> insert -> DuplicateKeyError on the global
    # unique). The correct dedup key is (user_email, job_id): idempotent per user,
    # collision-free across users. This compound ALSO serves the HOT {user_email}
    # read prefix (overview_service:57/98, recommendations:63/128, beta_features:232,
    # daily_pipeline:146), so the standalone user_email_idx below is now a redundant
    # prefix — kept conservatively (harmless read-path duplicate; safe to drop later).
    #
    # SAFE REINDEX ORDER: run() (create pass) builds this compound unique BEFORE
    # run_drops(POST_CREATE_DROP_INDEXES) drops the old job_id_1 — so there is never
    # a window without per-user dedup protection. The compound build CANNOT fail on
    # existing data: today at most one row exists per job_id (the global unique held),
    # so no (user_email, job_id) pair can collide.
    ("saved_jobs", [("user_email", ASCENDING)], {"name": "user_email_idx"}),
    ("saved_jobs", [("user_email", ASCENDING), ("job_id", ASCENDING)],
     {"unique": True, "name": "user_email_job_id_unique"}),

    # === tailoring_records (application history) ===========================
    # record_id is a uuid4, queried as {record_id}/{record_id,user_email}
    # (resume.py:1611, admin.py:292, job_service:2100); list path is
    # {user_email} sort updated_at/created_at desc (overview:37, admin:210/308).
    ("tailoring_records", [("record_id", ASCENDING)], {"unique": True, "name": "record_id_unique"}),
    ("tailoring_records", [("user_email", ASCENDING), ("updated_at", DESCENDING)],
     {"name": "user_email_updated_at"}),
    ("tailoring_records", [("user_email", ASCENDING), ("created_at", DESCENDING), ("record_id", DESCENDING)],
     {"name": "user_email_history_created_record"}),

    # === learning ==========================================================
    # learning_service.count_active_paths:164 / overview:63,72 find({user_email,status}).
    ("learning_paths", [("user_email", ASCENDING), ("status", ASCENDING)],
     {"name": "user_email_status"}),
    # learning_service.get_path:186 find_one({user_email, path_id}).
    ("learning_paths", [("user_email", ASCENDING), ("path_id", ASCENDING)],
     {"name": "user_email_path_id"}),
    # learning_service:139 update_one({user_email, path_id}, upsert) — one doc per
    # (user, path) → unique is safe and dedups progress rows.
    ("learning_progress", [("user_email", ASCENDING), ("path_id", ASCENDING)],
     {"unique": True, "name": "user_email_path_id_unique"}),

    # === interview_attempts ===============================================
    # interview_coach_service:87/137/188 find({user_email}) sort answered_at desc.
    ("interview_attempts", [("user_email", ASCENDING), ("answered_at", DESCENDING)],
     {"name": "user_email_answered_at"}),

    # === events + per-user relations ======================================
    # event_scraper:227 update_one({dedup_key}, upsert) — dedup key is unique.
    ("events", [("dedup_key", ASCENDING)], {"unique": True, "name": "dedup_key_unique"}),
    # event_scraper.get_event:291 / set_relation guard:308 find_one({event_id}).
    ("events", [("event_id", ASCENDING)], {"name": "event_id_idx"}),
    # event_scraper.list_events:273-278 find({status, legitimacy_band}) sort
    # legitimacy_score desc; recommendations:153 same shape. equality->equality->sort.
    ("events", [("status", ASCENDING), ("legitimacy_band", ASCENDING),
                ("legitimacy_score", DESCENDING)],
     {"name": "status_band_score"}),
    # event_scraper:225 sets expires_at (~120d out). TTL reaps stale events.
    ("events", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0, "name": "ttl_expires"}),
    # event_scraper.set_relation:310 update_one({user_email, event_id}, upsert);
    # get_relations:280 find({user_email}); :295 find_one({user_email, event_id}).
    ("user_events", [("user_email", ASCENDING), ("event_id", ASCENDING)],
     {"unique": True, "name": "user_email_event_id_unique"}),

    # === apply (extension) =================================================
    # apply.py:92/128 application_profiles find_one/update_one({user_email}) — one per user.
    ("application_profiles", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),
    # apply.py:200 insert {user_email,...}; :231-243 find({user_email}[+company]) sort created_at desc.
    ("application_answers", [("user_email", ASCENDING), ("created_at", DESCENDING)],
     {"name": "user_email_created_at"}),

    # === opt-in auto-submit (guardrailed apply) ============================
    # auto_submit_service: settings upsert/find {user_email} — one doc per user.
    ("auto_submit_settings", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),
    # approval_id is a uuid4, queried on transitions; unique protects single-use.
    ("auto_submit_approvals", [("approval_id", ASCENDING)],
     {"unique": True, "name": "approval_id_unique"}),
    # get_active_approval / cancel / mark_submitted / list_pending_eligible all
    # filter {user_email, application_id, status} (equality->equality->equality).
    ("auto_submit_approvals",
     [("user_email", ASCENDING), ("application_id", ASCENDING), ("status", ASCENDING)],
     {"name": "user_app_status"}),
    # Partial-unique DEDUP guard: at most ONE live (approved/pending) approval per
    # (user, application) — the real backstop for idempotent re-approve under
    # concurrent Lambdas (the service also check-then-inserts). Partial filter so
    # terminal records (submitted/cancelled/expired) don't collide.
    ("auto_submit_approvals",
     [("user_email", ASCENDING), ("application_id", ASCENDING)],
     {"unique": True, "name": "active_approval_unique",
      "partialFilterExpression": {"status": {"$in": ["approved", "pending"]}}}),
    # Audit log: per-user history sorted by time; plus per-application scan.
    ("auto_submit_audit", [("user_email", ASCENDING), ("at", DESCENDING)],
     {"name": "user_email_at"}),
    ("auto_submit_audit", [("application_id", ASCENDING), ("at", DESCENDING)],
     {"name": "application_id_at"}),

    # === auto-apply Tranche 1 ==============================================
    # applications ledger (Tranche 1 §1)
    ("applications", [("user_email", ASCENDING), ("job_identity", ASCENDING)], {"unique": True, "name": "user_email_job_identity_unique"}),
    ("applications", [("user_email", ASCENDING), ("status", ASCENDING)], {"name": "user_email_status"}),
    ("applications", [("posting_closes_at", ASCENDING)], {"sparse": True, "name": "posting_closes_at_sparse"}),
    ("applications", [("application_id", ASCENDING)], {"unique": True, "name": "application_id_unique"}),
    # E1/E2 upsert race guard (defect E): set_outcome find-or-creates the
    # canonical row on (user_email, tailoring_record_id). Unique PARTIAL (NOT
    # plain sparse): a compound sparse index still indexes every doc carrying ANY
    # keyed field (all rows have user_email), so a null tailoring_record_id would
    # collide — the partial filter limits uniqueness to rows that actually link a
    # tailored résumé, the set two concurrent mail/gmail/manual signals could
    # duplicate. Mirrors application_ledger_service.ensure_indexes().
    ("applications", [("user_email", ASCENDING), ("tailoring_record_id", ASCENDING)],
     {"unique": True, "name": "user_email_tailoring_record_id_unique",
      "partialFilterExpression": {"tailoring_record_id": {"$type": "string"}}}),
    # approval tokens (Tranche 1 §2)
    ("approval_tokens", [("jti", ASCENDING)], {"unique": True, "name": "jti_unique"}),
    ("approval_tokens", [("exp", ASCENDING)], {"expireAfterSeconds": 0, "name": "ttl_exp"}),
    # ATS credential vault (Tranche 1 §4)
    ("ats_credentials", [("user_email", ASCENDING), ("ats_family", ASCENDING), ("tenant", ASCENDING)], {"unique": True, "name": "user_family_tenant_unique"}),
    ("ats_credential_audit", [("user_email", ASCENDING), ("at", DESCENDING)], {"name": "user_email_at"}),
    # Reveal step-up challenges (reveal_reauth_service). ONE live code per user,
    # server-reaped so a forgotten challenge can't outlive its window.
    ("credential_reveal_challenges", [("user_email", ASCENDING)], {"unique": True, "name": "user_email_unique"}),
    ("credential_reveal_challenges", [("expires_at", ASCENDING)], {"expireAfterSeconds": 0, "name": "ttl_expires_at"}),

    # === auto-apply Tranche 2/3 ============================================
    # cross-user trend signal
    ("skill_market_stats", [("role", ASCENDING), ("window", ASCENDING)], {"name": "role_window"}),
    ("skill_market_stats", [("role", ASCENDING), ("skill", ASCENDING), ("window", ASCENDING)], {"unique": True, "name": "role_skill_window_unique"}),
    # auto-apply engine
    ("auto_apply_answers", [("user_email", ASCENDING), ("application_id", ASCENDING)], {"unique": True, "name": "user_application_unique"}),
    ("auto_apply_freezes", [("user_email", ASCENDING), ("application_id", ASCENDING)], {"unique": True, "name": "user_application_unique"}),
    ("auto_apply_freezes", [("status", ASCENDING), ("next_check_at", ASCENDING)], {"name": "status_next_check"}),
    # Managed-mailbox OTP grants (application_otp_service.ensure_indexes)
    ("application_otp_grants", [("user_email", ASCENDING), ("message_id", ASCENDING)],
     {"unique": True, "name": "user_message_unique"}),
    ("application_otp_grants", [("user_email", ASCENDING), ("application_id", ASCENDING), ("status", ASCENDING)],
     {"name": "user_app_status"}),
    ("application_otp_grants", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expires_at"}),
    # self-growing answer library
    ("application_answer_library", [("user_email", ASCENDING), ("norm_key", ASCENDING)], {"unique": True, "name": "user_email_norm_key_unique"}),

    # === feedback ==========================================================
    # feedback.py:81 my_feedback find({email}) sort created_at desc (user field is `email`).
    ("feedback", [("email", ASCENDING), ("created_at", DESCENDING)],
     {"name": "email_created_at"}),
    # admin.py:229 find(query incl. status) sort created_at desc.
    ("feedback", [("status", ASCENDING), ("created_at", DESCENDING)],
     {"name": "status_created_at"}),

    # === gmail_connections ================================================
    # gmail_service:259 update_one({user_email}, upsert); :267 find_one({user_email}).
    ("gmail_connections", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),
    # gmail_service.build_auth_url inserts a one-time state with expires_at;
    # consume_state find_one_and_delete({state}). An abandoned consent attempt
    # was never removed. gmail_service also asserts these two at runtime.
    ("gmail_oauth_states", [("state", ASCENDING)], {"unique": True, "name": "state_unique"}),
    ("gmail_oauth_states", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expires"}),
    # gmail_service.list_activity: the automatic moves of the last 30 days.
    ("gmail_suggestions", [("user_email", ASCENDING), ("auto_applied", ASCENDING),
                           ("applied_at", DESCENDING)], {"name": "user_auto_applied_at"}),
    # gmail_service.list_suggestions: the emails still waiting for the user,
    # newest first. Read on every tracker open.
    ("gmail_suggestions", [("user_email", ASCENDING), ("applied", ASCENDING),
                           ("dismissed", ASCENDING), ("created_at", DESCENDING)],
     {"name": "user_pending_created_at"}),
    # gmail_access_service: who may connect Gmail while Google limits the app
    # to listed test accounts. Read by user on every status call.
    ("gmail_access", [("user_email", ASCENDING)], {"name": "user_email"}),
    ("gmail_access", [("google_email", ASCENDING)], {"name": "google_email"}),
    ("gmail_access", [("state", ASCENDING), ("requested_at", ASCENDING)],
     {"name": "state_requested_at"}),

    # === password reset / login state (time-bounded) ======================
    # auth.py:412 find_one({token_hash}); :377 insert with expires_at.
    # (also asserted in migrate_users_v2 — re-assert with matching names.)
    ("password_reset_tokens", [("token_hash", ASCENDING)],
     {"unique": True, "name": "token_hash_unique"}),
    ("password_reset_tokens", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expires"}),
    # oauth_service:202 find_one_and_delete({state}); state docs carry expires_at.
    # email_code_service: newest live code per address; rows reaped at expiry.
    ("auth_email_codes", [("email", ASCENDING), ("created_at", DESCENDING)],
     {"name": "email_created"}),
    ("auth_email_codes", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expires"}),
    ("oauth_login_states", [("state", ASCENDING)], {"unique": True, "name": "state_unique"}),
    ("oauth_login_states", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expires"}),

    # === tech_chronicle_cache =============================================
    # tech_chronicle.py:78 find_one({kind}); :93 update_one({kind}, upsert). Freshness
    # is enforced in-app via generated_at, so NO TTL here — just unique on kind.
    ("tech_chronicle_cache", [("kind", ASCENDING)], {"unique": True, "name": "kind_unique"}),

    # === NEW THIS SESSION: connect-OAuth + per-provider snapshots ==========
    # github/linkedin connect:116 insert {state, provider, expires_at};
    # :137 find_one_and_delete({state, provider}). TTL reaps un-consumed states.
    ("connect_oauth_states", [("state", ASCENDING), ("provider", ASCENDING)],
     {"name": "state_provider"}),
    ("connect_oauth_states", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expires"}),
    # *_connect_service.handle_callback:197 update_one({user_email}, upsert);
    # get_status:212 find_one({user_email}) — one connection per user.
    ("github_connections", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),
    ("linkedin_connections", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),
    # github_profile_service:166 update_one({user_email}, upsert); :175/187 find_one({user_email}).
    ("github_profiles", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),

    # === Voice Graph (addendum §6.12) =====================================
    # writing_samples: samples.list find({user_email}) sort updated_at desc;
    # get/save/delete filter {sample_id, user_email}. sample_id is a uuid4.
    ("writing_samples", [("user_email", ASCENDING), ("updated_at", DESCENDING)],
     {"name": "user_email_updated_at"}),
    ("writing_samples", [("sample_id", ASCENDING)], {"unique": True, "name": "sample_id_unique"}),
    # consents: per-scope ledger, upsert/find {user_email, scope} — one row per pair.
    ("consents", [("user_email", ASCENDING), ("scope", ASCENDING)],
     {"unique": True, "name": "user_email_scope_unique"}),
    # graph_nodes / graph_edges / graph_evidence (populated in VG Step 2) — index
    # now so per-user traversal never COLLSCANs.
    ("graph_nodes", [("user_email", ASCENDING)], {"name": "user_email_idx"}),
    ("graph_nodes", [("node_id", ASCENDING)], {"unique": True, "name": "node_id_unique"}),
    ("graph_edges", [("user_email", ASCENDING)], {"name": "user_email_idx"}),
    ("graph_edges", [("edge_id", ASCENDING)], {"unique": True, "name": "edge_id_unique"}),
    ("graph_evidence", [("user_email", ASCENDING)], {"name": "user_email_idx"}),
    ("graph_evidence", [("target_type", ASCENDING), ("target_id", ASCENDING)],
     {"name": "target_idx"}),
    # style_profiles: one active profile per user (versioned in-doc).
    ("style_profiles", [("user_email", ASCENDING)], {"unique": True, "name": "user_email_unique"}),
    # authored_resumes: raw/authored resume versions with provenance.
    ("authored_resumes", [("user_email", ASCENDING), ("created_at", DESCENDING)],
     {"name": "user_email_created_at"}),
    ("authored_resumes", [("resume_id", ASCENDING)], {"unique": True, "name": "resume_id_unique"}),
    # merge_candidates: entity-resolution suggestions awaiting user confirmation.
    ("merge_candidates", [("user_email", ASCENDING), ("status", ASCENDING)],
     {"name": "user_email_status"}),
    ("merge_candidates", [("candidate_id", ASCENDING)], {"unique": True, "name": "candidate_id_unique"}),

    # === Recruiter's Six Seconds cache (§6.11.2) ==========================
    # recruiter_gaze_service caches one read per user, keyed to the active
    # resume version. _store_six_seconds: update_one({user_email}, upsert);
    # get_cached_six_seconds: find_one({user_email, fingerprint}). One doc per
    # user, so unique on user_email both enforces that and serves the read
    # (equality on the unique prefix locates the single doc).
    ("six_seconds_reads", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),

    # === Sponsorship intel (§6.3) — upsert/lookup key is the normalized employer.
    ("sponsorship_signals", [("employer_norm", ASCENDING)],
     {"unique": True, "name": "employer_norm_unique"}),

    # === LinkedIn archive importer (§2.1) — one archive doc per user.
    ("linkedin_archives", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),

    # === Enrichment confirmations — one decisions doc per user.
    # profile_facts.record_decisions: update_one({user_email}, upsert);
    # _confirmed_enrichment_facts / list_candidate_facts: find_one({user_email}).
    ("enrichment_confirmations", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),

    # === Pipeline intel (§6.8) — ghosts() filters {user_email, application.status}.
    ("tailoring_records", [("user_email", ASCENDING), ("application.status", ASCENDING)],
     {"name": "user_email_app_status"}),

    # === Tracker applied-date filter — application.applied_date is a frozen
    # "YYYY-MM-DD" civil day, so a range query is a plain string range. The
    # tracker filters client-side today; this is the index a server-side
    # applied_from/applied_to filter would use once record counts grow.
    ("tailoring_records", [("user_email", ASCENDING), ("application.applied_date", ASCENDING)],
     {"name": "user_email_app_applied_date"}),

    # === Signal loop (§6.7) — bandit arms + post performance metrics.
    ("bandit_arms", [("arm_id", ASCENDING)], {"unique": True, "name": "arm_id_unique"}),
    ("post_metrics", [("post_id", ASCENDING), ("recorded_at", DESCENDING)],
     {"name": "post_id_recorded_at"}),

    # === Notifications (§2.5) — prefs, per-day cap log (unique is REQUIRED for the
    # atomic proactive-cap reserve), and the channel consent ledger.
    ("notification_prefs", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),
    ("notification_log", [("user_email", ASCENDING), ("day", ASCENDING)],
     {"unique": True, "name": "user_email_day_unique"}),
    ("notification_consents", [("user_email", ASCENDING), ("scope", ASCENDING)],
     {"unique": True, "name": "user_email_scope_unique"}),

    # === Email suppression (bounces, complaints, erased accounts) =========
    # email_service.send_email runs BOTH lookups on every send:
    # email_suppression.is_suppressed -> find_one({"email"}) and
    # privacy_service.is_hash_suppressed -> find_one({"email_hash"}). Hashed
    # rows carry no `email`, raw rows no `email_hash`, hence sparse.
    ("email_suppressions", [("email", ASCENDING)],
     {"name": "email_idx", "sparse": True}),
    ("email_suppressions", [("email_hash", ASCENDING), ("reason", ASCENDING)],
     {"name": "email_hash_reason", "sparse": True}),

    # === Mail-ingress Track A (§2.4) — unique addresses, dedup + 30d TTL purge.
    ("mail_ingress_addresses", [("user_email", ASCENDING)], {"unique": True, "name": "user_email_unique"}),
    ("mail_ingress_addresses", [("ingress_local", ASCENDING)], {"unique": True, "name": "ingress_local_unique"}),
    ("email_ingress", [("message_id", ASCENDING)], {"unique": True, "name": "message_id_unique"}),
    ("email_ingress", [("user_email", ASCENDING)], {"name": "by_user"}),
    ("email_ingress", [("purge_after", ASCENDING)], {"expireAfterSeconds": 0, "name": "ttl_purge_after"}),
    ("mail_ingress_suggestions", [("suggestion_id", ASCENDING)], {"unique": True, "name": "suggestion_id_unique"}),
    ("mail_ingress_suggestions", [("user_email", ASCENDING)], {"name": "by_user"}),

    # === Managed Application Mailbox (managed-mailbox-v1 §2) ================
    # Mirrors managed_mailbox_service.ensure_indexes() (names/keys/options MUST
    # match so a runtime ensure_indexes call is a clean no-op re-assert). One
    # mailbox per user; the mail_aliases.local_part unique index spans ALL
    # states (active/paused/retired) — it is BOTH the collision race backstop
    # for provision/rotate AND the §1.3 tombstone anti-recycle guard.
    ("managed_mailboxes", [("user_email", ASCENDING)], {"unique": True, "name": "uniq_user_email"}),
    ("managed_mailboxes", [("mailbox_id", ASCENDING)], {"unique": True, "name": "uniq_mailbox_id"}),
    ("mail_aliases", [("local_part", ASCENDING)], {"unique": True, "name": "uniq_local_part"}),
    ("mail_aliases", [("alias_id", ASCENDING)], {"unique": True, "name": "uniq_alias_id"}),
    ("mail_aliases", [("mailbox_id", ASCENDING)], {"name": "by_mailbox_id"}),
    ("mail_aliases", [("user_email", ASCENDING)], {"name": "by_user_email"}),

    # === Managed Mailbox forwarding (managed-mailbox-v1 §1.2 / §8.1) ========
    # mail_forward_verifications: mirrors managed_mailbox_service.ensure_indexes()
    # (names/keys/options MUST match so a runtime ensure_indexes call is a clean
    # no-op re-assert). token is the single-use claim key
    # (confirm_forward_verification find_one({token})); user_email scopes the
    # IDOR check; TTL (~24h) reaps un-clicked verification tokens.
    ("mail_forward_verifications", [("token", ASCENDING)],
     {"unique": True, "name": "uniq_fv_token"}),
    ("mail_forward_verifications", [("user_email", ASCENDING)],
     {"name": "fv_by_user_email"}),
    ("mail_forward_verifications", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "fv_ttl_expires_at"}),
    # mail_forward_counters: mail_forward_service._within_daily_cap does an atomic
    # find_one_and_update(upsert) on {user_email, day} — the unique index is a
    # CORRECTNESS requirement so concurrent Lambdas can't spawn twin counters and
    # under-count the per-user daily forward cap.
    ("mail_forward_counters", [("user_email", ASCENDING), ("day", ASCENDING)],
     {"unique": True, "name": "user_email_day_unique"}),

    # === Managed Mailbox inbound storage (managed-mailbox-v1 §2/§4) =========
    # Mirrors mail_store_service.ensure_indexes() (names/keys MUST match so a
    # runtime ensure_indexes call is a clean no-op re-assert).
    # mail_threads: thread_id (uuid) unique; inbox list find({user_email})
    # sort last_message_at desc; per-application thread lookup.
    ("mail_threads", [("thread_id", ASCENDING)], {"unique": True, "name": "uniq_thread_id"}),
    ("mail_threads", [("user_email", ASCENDING), ("last_message_at", DESCENDING)],
     {"name": "user_last_message_at"}),
    ("mail_threads", [("user_email", ASCENDING), ("application_id", ASCENDING)],
     {"name": "user_application_id"}),
    # mail_messages: the (alias_id, provider_message_id) unique index is the
    # idempotency backstop (D8 — a re-delivered message can't double-store);
    # message_id (uuid) unique; thread + unread reads.
    ("mail_messages", [("alias_id", ASCENDING), ("provider_message_id", ASCENDING)],
     {"unique": True, "name": "uniq_alias_provider_message_id"}),
    ("mail_messages", [("message_id", ASCENDING)], {"unique": True, "name": "uniq_message_id"}),
    ("mail_messages", [("thread_id", ASCENDING)], {"name": "by_thread_id"}),
    ("mail_messages", [("user_email", ASCENDING), ("read", ASCENDING)], {"name": "user_read"}),
    # mail_attachments: attachment_id (uuid) unique; per-message listing.
    ("mail_attachments", [("attachment_id", ASCENDING)],
     {"unique": True, "name": "uniq_attachment_id"}),
    ("mail_attachments", [("message_id", ASCENDING)], {"name": "by_message_id"}),
    # mail_commit_tokens: one-use two-phase-commit capability; TTL (~15 min)
    # reaps expired/unused tokens. commit_token is the atomic claim key.
    ("mail_commit_tokens", [("commit_token", ASCENDING)],
     {"unique": True, "name": "uniq_commit_token"}),
    ("mail_commit_tokens", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expires_at"}),

    # === Admin cockpit + Stripe billing bones (§6.9/§6.10).
    # stripe_events unique is a CORRECTNESS requirement (webhook idempotency).
    ("stripe_events", [("event_id", ASCENDING)], {"unique": True, "name": "event_id_unique"}),
    ("entitlement_overrides", [("user_email", ASCENDING)], {"unique": True, "name": "user_email_unique"}),
    ("audit_log", [("at", DESCENDING)], {"name": "at_desc"}),
    ("audit_log", [("target", ASCENDING), ("at", DESCENDING)], {"name": "target_at"}),
    ("eval_ratings", [("kind", ASCENDING), ("sample_id", ASCENDING)], {"name": "kind_sample"}),

    # === Workday Jobs / Career Pages live-search caches ====================
    # Both services ALSO create these lazily at runtime (workday_jobs_service
    # ._get_cache_collection / career_pages_service._get_cache_collection) —
    # re-asserted here with MATCHING names/options so a fresh DB is covered
    # up front and the runtime call is a no-op.
    # workday_jobs_service._read_cache/_write_cache: find_one/update_one on
    # {cache_key} (upsert key → unique). Runtime create_index("cache_key",
    # unique=True) yields PyMongo's default name "cache_key_1" — match it.
    ("workday_jobs_cache", [("cache_key", ASCENDING)],
     {"unique": True, "name": "cache_key_1"}),
    # TTL reaper on cached_at (CACHE_TTL_SECONDS = 6h); freshness horizon is
    # enforced in-app at 3h via the $gte cutoff in _read_cache.
    ("workday_jobs_cache", [("cached_at", ASCENDING)],
     {"expireAfterSeconds": 6 * 3600, "name": "workday_jobs_cache_ttl"}),
    # career_pages_service._read_cache: find_one({cache_key}); upsert on it.
    # Runtime creates it unnamed → default "cache_key_1"; not unique in the
    # legacy service, kept identical here.
    ("career_pages_cache", [("cache_key", ASCENDING)], {"name": "cache_key_1"}),
    ("career_pages_cache", [("cached_at", ASCENDING)],
     {"expireAfterSeconds": 6 * 3600, "name": "career_pages_cache_ttl"}),
    # mnc_jobs_service._get_cache_collection creates these at runtime with the
    # same names; re-asserted here for fresh DBs (6h TTL / 3h in-app freshness).
    ("mnc_pages_cache", [("cache_key", ASCENDING)], {"name": "cache_key_1"}),
    ("mnc_pages_cache", [("cached_at", ASCENDING)],
     {"expireAfterSeconds": 6 * 3600, "name": "mnc_pages_cache_ttl"}),

    # === Learning §6.6 — cached differentiation analysis (reload without re-spend).
    ("differentiation_analyses", [("user_email", ASCENDING)],
     {"unique": True, "name": "user_email_unique"}),
    # scheduled_posts: the auto-post 30-min hold; the scheduler scans due ones.
    ("scheduled_posts", [("status", ASCENDING), ("scheduled_for", ASCENDING)],
     {"name": "status_scheduled_for"}),
    ("scheduled_posts", [("user_email", ASCENDING)], {"name": "by_user"}),

    # === Guest Onboarding v2 (docs/specs/guest-onboarding.md) ===============
    # guest_sessions: guest_id is the uuid4 capability token — every route
    # filters {guest_id}. Unique protects capability-token integrity.
    ("guest_sessions", [("guest_id", ASCENDING)], {"unique": True, "name": "guest_id_unique"}),
    # v2 identity-resolution lookups (guest_identity_service._match_counts):
    # exact-match / $in on the versioned keyed-HMAC signal fields. The v1
    # plaintext indexes (identity.emails/phones/resume_hashes,
    # identity.name_normalized) are DROPPED below (DROP_INDEXES).
    ("guest_sessions", [("identity.email_hmacs", ASCENDING)], {"name": "identity_email_hmacs"}),
    ("guest_sessions", [("identity.phone_hmacs", ASCENDING)], {"name": "identity_phone_hmacs"}),
    ("guest_sessions", [("identity.resume_sig_hmacs", ASCENDING)],
     {"name": "identity_resume_sig_hmacs"}),
    ("guest_sessions", [("fingerprint_hash", ASCENDING)],
     {"sparse": True, "name": "fingerprint_hash_sparse"}),
    # Server-issued device token (sha256 stored) — session recognition +
    # identity "device" signal lookup.
    ("guest_sessions", [("device_token_hash", ASCENDING)],
     {"sparse": True, "name": "device_token_hash_sparse"}),
    # Quota-subject membership (unify_subjects re-points by subject id).
    ("guest_sessions", [("quota_subject_id", ASCENDING)], {"name": "quota_subject_id_idx"}),
    # cluster membership scan (guest_identity_service.cluster_ids) filters
    # {merged_into: canonical_id}; sparse — only merged members carry it.
    ("guest_sessions", [("merged_into", ASCENDING)],
     {"sparse": True, "name": "merged_into_sparse"}),
    # claim lookups / admin "who claimed what" (guest_service.claim_session).
    ("guest_sessions", [("claimed_by", ASCENDING)],
     {"sparse": True, "name": "claimed_by_sparse"}),
    # Retention sweep: {claimed_by: null, last_seen_at: {$lt: cutoff}}. A
    # partial index can't express equality-to-null (unsupported in
    # partialFilterExpression), so this is a plain compound index serving the
    # same claim-aware scan. NO Mongo TTL — retention is a claim-aware job.
    ("guest_sessions", [("claimed_by", ASCENDING), ("last_seen_at", ASCENDING)],
     {"name": "retention_scan"}),
    # guest_quota_subjects: the server-only quota/abuse identity. subject_id
    # is the atomic-reservation key (find_one_and_update) — unique required.
    ("guest_quota_subjects", [("subject_id", ASCENDING)],
     {"unique": True, "name": "subject_id_unique"}),
    # usage_service._linked_pool_emails: find({linked_accounts: email}).
    ("guest_quota_subjects", [("linked_accounts", ASCENDING)],
     {"name": "linked_accounts_idx"}),
    # guest_claim_carryins: once-per-(subject, UTC day) day-1 usage seed
    # marker — unique is a CORRECTNESS requirement (claim idempotency).
    ("guest_claim_carryins", [("subject_id", ASCENDING), ("date", ASCENDING)],
     {"unique": True, "name": "subject_date_unique"}),
    # Guest job polling: get_guest_job filters {job_id, guest_id} — job_id is
    # already unique above; add guest_id so the ownership check stays indexed.
    ("resume_jobs", [("guest_id", ASCENDING)], {"sparse": True, "name": "guest_id_sparse"}),
    # Guest tailoring records: claim_session.update_many filters
    # {guest_id: {$in: cluster}, user_email: None}; download mint filters
    # {record_id, guest_id, user_email: None}.
    ("tailoring_records", [("guest_id", ASCENDING)],
     {"sparse": True, "name": "guest_id_sparse"}),
    # platform_config is keyed on _id (default index) — nothing extra needed;
    # guest_global_counters + guest_challenge_velocity ($inc counters) ride _id.

    # === Distributed rate limiting + challenge lifecycle ====================
    # DistributedRateLimiter (utils/security.py) replaced the per-container
    # in-memory dict, which on 4 independently-scaled Lambdas meant the real
    # limit was (containers x limit). Buckets are keyed on _id
    # ("<scope>:<subject>:<window>") so the counter $inc rides the default
    # index; this TTL is purely reclamation of expired windows.
    # NOTE: prod already carries this exact TTL index under Mongo's DEFAULT name
    # `expires_at_1` (created lazily without an explicit name). Re-asserting it
    # under a different name fails with IndexOptionsConflict (code 85, "already
    # exists with a different name") — same key + same expireAfterSeconds, only
    # the name differs. Pin to the existing name so this is an idempotent no-op.
    ("rate_limit_buckets", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "expires_at_1"}),
    # guest_challenges: issue -> verify -> redeem. Verification looks up by
    # challenge_id, so that must be unique; expiry drives both the one-time
    # semantics and reclamation. Without the TTL these accumulate forever,
    # since a challenge that is never solved is never redeemed or deleted.
    ("guest_challenges", [("challenge_id", ASCENDING)],
     {"unique": True, "name": "challenge_id_unique"}),
    ("guest_challenges", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expires_at"}),

    # === job_match_snapshots (Resume Platform v3 §1.4) ======================
    # Guest matches live HERE (moved out of guest_sessions/guest_quota_subjects
    # embedded matched_jobs — those embedded paths are gone; the fresh DB
    # carries no legacy index for them). snapshot_id is the session's ref key.
    ("job_match_snapshots", [("snapshot_id", ASCENDING)],
     {"unique": True, "name": "snapshot_id_unique"}),
    # One snapshot per (quota_subject_id, date): guest_service._store_matches
    # upserts on this pair; _cache_doc_for_guest reads it.
    ("job_match_snapshots", [("quota_subject_id", ASCENDING), ("date", ASCENDING)],
     {"unique": True, "name": "subject_date_unique"}),
    # Retention sweep / claim purge-extension / erasure all filter {guest_id}.
    ("job_match_snapshots", [("guest_id", ASCENDING)], {"name": "guest_id_idx"}),
    # Unclaimed snapshots carry purge_after = now + 7d; claim sets it null
    # (TTL ignores non-date values, so claimed snapshots are retained).
    ("job_match_snapshots", [("purge_after", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_purge_after"}),
    # ADR-003 inventory bridge: job_inventory_service.link_snapshot_jobs pushes
    # canonical job_ids onto the snapshot. Reverse lookup "which snapshots
    # referenced this posting" (invalidate on closure) filters {job_ids: <id>}.
    # Multikey; sparse because snapshots written before the bridge lack it.
    ("job_match_snapshots", [("job_ids", ASCENDING)],
     {"sparse": True, "name": "job_ids_idx"}),

    # === job_postings (ADR-003 canonical inventory) =======================
    # Every spec below is derived from a real query in
    # shared/python/services/job_inventory_service.py (one exception, named in
    # its own comment: `active_cost_first_seen_at` serves
    # services/apply_match_sweep.py, the only reader that scans by
    # first_seen_at rather than posted_at).
    # The function is named in
    # the comment. Compound key order is equality -> sort -> range throughout.
    # Each one is verified with explain("executionStats") by
    # scripts/explain_job_inventory.py — run it after applying this migration.
    #
    # Write cost note: 7 indexes on the highest-write collection in the system.
    # Ingestion is scheduled and batched (EventBridge, not per-request), so the
    # write amplification lands on a background path, while the read paths it
    # serves are on the guest request path where a COLLSCAN across the whole
    # posting corpus would be fatal.
    #
    # upsert_posting / get_posting / touch_seen / mark_requirements_parsed /
    # close_posting all filter {source, source_job_id}. This is THE identity of
    # a posting: unique enforces at-least-once idempotency at the storage layer
    # (ADR-003 has no queue dedup), so a concurrent double-delivery raises
    # DuplicateKeyError instead of creating a twin doc.
    ("job_postings", [("source", ASCENDING), ("source_job_id", ASCENDING)],
     {"unique": True, "name": "source_job_id_unique"}),
    # get_by_job_id / resolve_jd filter {job_id} — the opaque canonical id
    # handed to snapshots, tailoring and the FE. uuid4 hex, so unique is safe.
    ("job_postings", [("job_id", ASCENDING)],
     {"unique": True, "name": "job_id_unique"}),
    # job_inventory_service.find_owed_details: open postings still owed a body,
    #   {status:"active", body_state:"teaser", source:<eq>, tenant:{$in},
    #    $or:[detail_next_at null | <= now]}  sort {first_seen_at: 1}
    # Partial, so it holds the few thousand owed rows and not the inventory; the
    # query names both filter fields by equality, which the planner can prove.
    # Also ensured at runtime by `ensure_owed_detail_index`, with the same spec.
    ("job_postings", [("source", ASCENDING), ("tenant", ASCENDING), ("first_seen_at", ASCENDING)],
     {"name": "owed_detail_backlog",
      "partialFilterExpression": {"status": "active", "body_state": "teaser"}}),
    # THE retrieval path. find_active_fresh(role_family=...) issues
    #   {status:"active", role_family:<eq>, cost_class:<eq|$in>,
    #    posted_at:{$gte:cutoff}}  sort {posted_at:-1}
    # Equality (status, role_family, cost_class) -> sort/range (posted_at desc).
    # cost_class sits LAST among the equalities because the authenticated feed
    # passes {$in:[free,paid]} while guests pass "free" (ADR-004): as the final
    # equality field, an $in becomes a SORT_MERGE over index bounds rather than
    # a blocking in-memory sort. posted_at is descending in the key to match the
    # sort direction exactly (a reversed scan also works, but matching avoids
    # any question about it).
    ("job_postings", [("status", ASCENDING), ("role_family", ASCENDING),
                      ("cost_class", ASCENDING), ("posted_at", DESCENDING)],
     {"name": "active_role_cost_posted_at"}),
    ("job_postings", [("requirements.duty_families", ASCENDING),
                      ("source", ASCENDING), ("posted_at", DESCENDING)],
     {"name": "active_duty_source_date",
      "partialFilterExpression": {"status": "active", "requirements.duty_families": {"$exists": True}}}),
    # Same path with NO role filter (browse all fresh postings for a cost
    # class). role_family sits between status and posted_at in the index above,
    # so omitting it would leave a gap and force a blocking sort — hence this
    # deliberate second, shorter index rather than reusing the first.
    ("job_postings", [("status", ASCENDING), ("cost_class", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_cost_posted_at"}),
    # NEW-SINCE-WATERMARK retrieval: apply_match_sweep._new_postings issues
    #   {status:"active", cost_class:"free", first_seen_at:{$gt:watermark},
    #    posted_at_confidence:{$ne:"unknown"}, role_family:{$in:[...]}}
    #   sort {first_seen_at: 1}   limit CANDIDATE_LIMIT
    # Equality (status, cost_class) -> sort+range (first_seen_at asc). This is a
    # DIFFERENT axis from every index above: those are all keyed on `posted_at`
    # (when the EMPLOYER published), while the sweep needs "what did WE first
    # see since I last looked" — the only marker that is monotonic per crawl and
    # therefore safe as a resumable cursor (`$setOnInsert` in
    # job_inventory_service.upsert_posting). No existing index can serve it: the
    # compound ones lead with status but then diverge on posted_at, so a
    # first_seen_at range degrades to a filtered scan of the whole active set.
    # Measured need: 18.6k live docs and growing, swept every 15 minutes (96
    # COLLSCANs/day without this).
    # role_family stays a RESIDUAL filter rather than a key field: it arrives as
    # an $in of 1-4 families and putting it between the equalities and the sort
    # key would force a blocking in-memory sort on the watermark cursor, which
    # is the one thing the sweep cannot afford (it must read in first_seen_at
    # order to advance the watermark without skipping rows).
    # first_seen_at is ASCENDING in the key to match the sort direction exactly.
    ("job_postings", [("status", ASCENDING), ("cost_class", ASCENDING),
                      ("first_seen_at", ASCENDING)],
     {"name": "active_cost_first_seen_at"}),
    # Location-scoped retrieval: find_active_fresh(location_key=...) adds
    # {"locations.key": <eq>}. `locations` is an array, so this index is
    # MULTIKEY. MEASURED (scripts/explain_job_inventory.py, 1000-doc scratch
    # corpus with multi-location docs): IXSCAN on active_location_posted_at,
    # nReturned=60 keys=60 docs=60, NO blocking SORT — the multikey field
    # carries an EQUALITY bound and the sort field (posted_at) is not multikey,
    # which is exactly the case where Mongo can still use the index for the
    # sort. locations is bounded to 12 entries per doc (normalize_locations),
    # so the multikey fan-out stays bounded.
    ("job_postings", [("status", ASCENDING), ("locations.key", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_location_posted_at"}),
    # Maintenance path: find_stale_for_verification issues
    #   {status:"active", source:<eq>, last_verified_at:{$lt:cutoff}}
    #   sort {last_verified_at: 1}
    # Equality (status, source) -> sort+range (last_verified_at asc), so the
    # sweep is a bounded index range with no in-memory sort. close_unseen's
    # {source, status, last_seen_at:{$lt}} uses the same (status, source)
    # prefix and finishes with a short filtered scan.
    ("job_postings", [("status", ASCENDING), ("source", ASCENDING),
                      ("last_verified_at", ASCENDING)],
     {"name": "status_source_last_verified"}),
    # Parse-once lookup: find_by_content_hash / find_parsed_requirements filter
    # {content_hash} and {content_hash, normalization_version,
    # requirements.extractor_version}. content_hash is the prefix, so ONE index
    # serves both the bare lookup and the versioned one. This is what makes a
    # JD fetched by two different sources get extracted exactly once.
    ("job_postings", [("content_hash", ASCENDING),
                      ("normalization_version", ASCENDING)],
     {"name": "content_hash_norm_version"}),
    # Retention: purge_expired filters {purge_at:{$lte:now}, status:{$in:closed}}.
    # DELIBERATELY NOT A TTL INDEX. purge_at is only ever stamped by
    # close_posting/set_purge_at, and set_purge_at refuses to stamp a live doc —
    # but if that invariant were ever broken, a TTL index would silently delete
    # real, live inventory with no audit trail. A plain index + the explicit
    # bounded sweeper re-checks the closed status at delete time and logs the
    # count into job_ingestion_runs. partialFilterExpression keeps the index to
    # the closed minority instead of every active posting.
    ("job_postings", [("purge_at", ASCENDING)],
     {"name": "purge_at_retention",
      "partialFilterExpression": {"purge_at": {"$exists": True}}}),
    # Employer roll-ups (per-company boards, diversity capping in ranking):
    # {employer_id, status} filters.
    ("job_postings", [("employer_id", ASCENDING), ("status", ASCENDING)],
     {"name": "employer_id_status"}),
    # expire_aged_postings: {status: active, posted_at: {$lt: cutoff}} — the
    # rolling 7-day window sweep. Without this the daily maintenance job
    # COLLSCANs the whole live inventory to find the tail that aged out.
    ("job_postings", [("status", ASCENDING), ("posted_at", ASCENDING)],
     {"name": "status_posted_at_expiry"}),
    # (job_id lookups for pin_posting / resolve_jd reuse `job_id_unique` above.)
    # purge_expired reads {purge_at, status} then splits on `pinned`; a pinned
    # posting must be archive-verified before deletion. Sparse because pinning
    # is rare by construction (only postings a user actually acted on).
    ("job_postings", [("pinned", ASCENDING), ("purge_at", ASCENDING)],
     {"name": "pinned_purge_guard",
      "partialFilterExpression": {"pinned": {"$exists": True}}}),

    # === job_source_state (leases / watermarks — the SQS replacement) ======
    # _state_key: every lease/watermark/backoff op filters {source, shard}.
    # Unique enforces one state doc per shard, which is what makes
    # acquire_lease's guarded find_one_and_update a real mutual exclusion.
    ("job_source_state", [("source", ASCENDING), ("shard", ASCENDING)],
     {"unique": True, "name": "source_shard_unique"}),
    # due_shards(source=...) — the scheduler's pick list: leases free/expired
    # AND out of backoff. Equality on source, range on next_attempt_at.
    ("job_source_state", [("source", ASCENDING), ("next_attempt_at", ASCENDING)],
     {"name": "source_next_attempt_at"}),
    # Cross-source expired-lease sweep (a crashed worker's shard): range scan on
    # lease_expiry alone, no source equality.
    ("job_source_state", [("lease_expiry", ASCENDING)],
     {"name": "lease_expiry_idx"}),

    # === job_ingestion_runs (observability — we have no DLQ, ADR-003) ======
    # bump_run_counts / record_run_failure / finish_run all filter {run_id}
    # (uuid4 hex → unique is safe and protects counter attribution).
    ("job_ingestion_runs", [("run_id", ASCENDING)],
     {"unique": True, "name": "run_id_unique"}),
    # recent_runs(source) — {source} equality, sort started_at desc.
    ("job_ingestion_runs", [("source", ASCENDING), ("started_at", DESCENDING)],
     {"name": "source_started_at"}),
    # Correlating a run back to the invocation that produced it.
    ("job_ingestion_runs", [("trace_id", ASCENDING)],
     {"sparse": True, "name": "trace_id_idx"}),
    # Runs are logs: start_run stamps expire_at = now + 30d. TTL is correct HERE
    # (unlike job_postings) because losing an old run record costs an audit
    # trail, not inventory.
    ("job_ingestion_runs", [("expire_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expire_at"}),

    # === ADR-004 employer graph ===========================================
    # Mirrors company_registry_service.ensure_indexes() (names/keys/options
    # MUST match so a runtime ensure_indexes call is a clean no-op re-assert).
    # companies: lookup by id, the priority sweep that feeds discovery_queue,
    # and the name+state join used to merge state-registry + federal sources.
    ("companies", [("company_id", ASCENDING)],
     {"unique": True, "name": "company_id_uniq"}),
    ("companies", [("discovery_status", ASCENDING), ("priority", DESCENDING)],
     {"name": "discovery_priority"}),
    ("companies", [("name_normalized", ASCENDING), ("state", ASCENDING)],
     {"name": "name_state"}),
    ("companies", [("state", ASCENDING)], {"name": "state"}),
    # `domain_idx` further down is the SAME key. Two specs for one index means
    # one of them fails with IndexOptionsConflict on every migration run, which
    # trains a reader to ignore the failure count. One spec, one index.
    # company_ats_endpoints: member_key is the crawl identity (ADR-003 prefix);
    # (vendor, status) is how job_ingest_worker._mongo_members pages;
    # revalidation walks status + last_checked_at.
    ("company_ats_endpoints", [("member_key", ASCENDING)],
     {"unique": True, "name": "member_key_uniq"}),
    ("company_ats_endpoints", [("vendor", ASCENDING), ("status", ASCENDING)],
     {"name": "vendor_status"}),
    ("company_ats_endpoints", [("company_id", ASCENDING)],
     {"name": "company", "sparse": True}),
    ("company_ats_endpoints", [("status", ASCENDING),
                               ("last_checked_at", ASCENDING)],
     {"name": "revalidation"}),
    # discovery_queue: unique per company so two shards cannot enqueue the
    # same employer twice; claim_order is the lease-claim scan.
    ("discovery_queue", [("company_id", ASCENDING)],
     {"unique": True, "name": "company_uniq"}),
    ("discovery_queue", [("state", ASCENDING), ("priority", DESCENDING),
                         ("created_at", ASCENDING)],
     {"name": "claim_order"}),
    ("discovery_queue", [("lease_expiry", ASCENDING)],
     {"name": "lease", "sparse": True}),

    # ------------------------------------------------------------------
    # ADR-005 - tech feed, employer coverage, and the discovery pipeline.
    #
    # `companies` had exactly ONE index (`company_id`) and
    # `company_ats_endpoints` had NONE. Measured 2026-09-01: the discovery
    # due-set query COLLSCANned all 82,815 company documents on every tick,
    # and `registry_members()` COLLSCANned all 2,590 endpoint rows on every
    # crawl. After: IXSCAN, 200 documents examined, 1 ms.
    #
    # That is very likely a material part of the throughput collapse recorded
    # in TASK-company-discovery-throughput.md, independent of everything else
    # in ADR-005.
    # ------------------------------------------------------------------
    ("companies", [("discovery_status", ASCENDING), ("priority", DESCENDING),
                   ("last_discovered_at", ASCENDING)],
     {"name": "discovery_status_priority"}),
    ("companies", [("domain", ASCENDING)], {"name": "domain_idx", "sparse": True}),
    ("companies", [("name_normalized", ASCENDING)], {"name": "name_normalized_idx"}),
    ("companies", [("signals.software", ASCENDING), ("priority", DESCENDING)],
     {"name": "software_signal_priority", "sparse": True}),

    ("company_ats_endpoints", [("company_id", ASCENDING)],
     {"name": "company_id_idx"}),
    ("company_ats_endpoints", [("status", ASCENDING), ("vendor", ASCENDING)],
     {"name": "status_vendor_idx"}),
    ("company_ats_endpoints", [("vendor", ASCENDING), ("tenant", ASCENDING)],
     {"name": "vendor_tenant_idx"}),
    ("company_ats_endpoints", [("member_key", ASCENDING)],
     {"name": "member_key_idx"}),

    ("discovery_queue", [("company_id", ASCENDING)], {"name": "company_id_idx"}),

    # The tech-feed read paths. Equality on status + the taxonomy field, then
    # the sort key - the shape `find_active_fresh` documents.
    ("job_postings", [("status", ASCENDING), ("tech.tech_scope", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_tech_scope_posted_at"}),
    ("job_postings", [("status", ASCENDING), ("tech.role_families", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_tech_family_posted_at"}),
    ("job_postings", [("status", ASCENDING), ("tech.role_specialties", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_tech_specialty_posted_at"}),
    # Sparse: only rows the backfill has reached carry these, and a non-sparse
    # index over 228k nulls buys nothing.
    ("job_postings", [("status", ASCENDING), ("dedupe_group_id", ASCENDING)],
     {"name": "active_dedupe_group", "sparse": True}),
    ("job_postings", [("status", ASCENDING), ("variant_group_id", ASCENDING)],
     {"name": "active_variant_group", "sparse": True}),
    ("job_postings", [("status", ASCENDING), ("tenant", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_tenant_posted_at"}),

    # Search sessions. The TTL is what makes a cursor expire cleanly (410)
    # instead of accumulating ordered-id lists forever.
    ("tech_feed_searches", [("search_id", ASCENDING)],
     {"name": "search_id_unique", "unique": True}),
    ("tech_feed_searches", [("expire_at", ASCENDING)],
     {"name": "session_ttl", "expireAfterSeconds": 0}),

    ("tech_feed_metrics", [("captured_at", DESCENDING)],
     {"name": "captured_at_desc"}),
    ("tech_feed_metrics", [("expire_at", ASCENDING)],
     {"name": "metrics_ttl", "expireAfterSeconds": 0}),

    # Tech feed feedback. tech_feed_feedback.record() upserts on
    # (user_email, job_id), so UNIQUE is the idempotency guarantee in the
    # schema rather than only in the code; suppressed_for() reads
    # user_email + newest-first; expire_at carries the 180-day TTL.
    ("tech_feed_feedback", [("user_email", ASCENDING), ("job_id", ASCENDING)],
     {"name": "user_job_unique", "unique": True}),
    ("tech_feed_feedback", [("user_email", ASCENDING), ("updated_at", DESCENDING)],
     {"name": "user_updated_desc"}),
    ("tech_feed_feedback", [("expire_at", ASCENDING)],
     {"name": "feedback_ttl", "expireAfterSeconds": 0}),

    # === keyset pagination + the country filter ===========================
    # `_serve_keyset_page` sorts `(posted_at DESC, job_id ASC)` and resumes
    # from a recorded position. Without `job_id` as a second key the sort is
    # not TOTAL — 28,025 live postings share one day — and a keyset cursor
    # cannot resume from a tie. This is the index that makes traversal past
    # the ranked window an IXSCAN instead of a blocking sort.
    ("job_postings", [("status", ASCENDING), ("posted_at", DESCENDING),
                      ("job_id", ASCENDING)],
     {"name": "active_keyset_posted_job"}),
    # The country filter. `{"locations.country": {"$in": ["usa"]}}` compared a
    # lowercased request against a stored "USA" and matched zero of 217,019
    # located postings; the filter now reads the normalised ISO code, and this
    # is what keeps it off a COLLSCAN.
    ("job_postings", [("status", ASCENDING), ("locations.country_code", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_country_posted_at"}),
    # The raw spelling is still needed: `country_code` only exists on rows the
    # normalisation backfill reached, so the filter ORs the two. Without this
    # index the OR degraded the whole clause - measured on live Atlas, 148,907
    # keys examined to return 1,874 rows, 1,446 ms.
    ("job_postings", [("status", ASCENDING), ("locations.country", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_country_raw_posted_at"}),
    # The region filter had no index at all - it was inert until the `$and`
    # clobbering was fixed, so nothing had ever measured it. 71,018 keys
    # examined for 2,000 rows, 838 ms.
    ("job_postings", [("status", ASCENDING), ("locations.region", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_region_posted_at"}),
    # The scope/family/specialty indexes end at `posted_at`, so a retrieval
    # sorted `(posted_at DESC, job_id ASC)` - which it must be, or the keyset
    # order is not total - fell back to a BLOCKING SORT over the whole matched
    # set before the limit. Measured on the explain harness: `+SORT(blocking)`
    # on both the family and the specialty path. Carrying `job_id` as the
    # trailing key covers the sort.
    ("job_postings", [("status", ASCENDING), ("tech.tech_scope", ASCENDING),
                      ("posted_at", DESCENDING), ("job_id", ASCENDING)],
     {"name": "active_tech_scope_keyset"}),
    ("job_postings", [("status", ASCENDING), ("tech.role_families", ASCENDING),
                      ("posted_at", DESCENDING), ("job_id", ASCENDING)],
     {"name": "active_tech_family_keyset"}),
    ("job_postings", [("status", ASCENDING), ("tech.role_specialties", ASCENDING),
                      ("posted_at", DESCENDING), ("job_id", ASCENDING)],
     {"name": "active_tech_specialty_keyset"}),

    # === canonical employer registry ======================================
    # `employer_registry.resolve_employer` reads domain first, then a join
    # reference, then a name; `coverage_by_employer` reads a cohort in one
    # query. Mirrors `employer_registry.ensure_indexes` so a deploy and a
    # migration cannot disagree.
    ("employers", [("employer_id", ASCENDING)],
     {"unique": True, "name": "employer_id_unique"}),
    ("employers", [("canonical_domain", ASCENDING)],
     {"sparse": True, "name": "canonical_domain_idx"}),
    ("employers", [("verified_domains", ASCENDING)], {"name": "verified_domains_idx"}),
    ("employers", [("name_key", ASCENDING)], {"name": "name_key_idx"}),
    ("employers", [("operating_status", ASCENDING), ("cohorts", ASCENDING)],
     {"name": "status_cohort_idx"}),
    ("employers", [("employer_categories", ASCENDING),
                   ("identity_confidence", DESCENDING)],
     {"name": "category_confidence_idx"}),
    ("employers", [("next_verification_at", ASCENDING)],
     {"name": "next_verification_idx"}),
    ("employers", [("parent_employer_id", ASCENDING)],
     {"sparse": True, "name": "parent_idx"}),
    ("employers", [("registry_refs.company_ids", ASCENDING)], {"name": "ref_company_idx"}),
    ("employers", [("registry_refs.tenant_keys", ASCENDING)], {"name": "ref_tenant_idx"}),
    # BOTH spellings of each join key are written and read. Indexing only the
    # canonical one leaves the query that actually runs on a COLLSCAN.
    ("employers", [("registry_refs.company", ASCENDING)],
     {"name": "ref_company_legacy_idx"}),
    ("employers", [("registry_refs.tenant", ASCENDING)],
     {"name": "ref_tenant_legacy_idx"}),
    # `employer_directory.search` — company autocomplete — matches on
    # `name_key` (indexed above) and on `aliases`.
    ("employers", [("aliases", ASCENDING)], {"name": "aliases_idx"}),
    ("employer_merge_reviews", [("review_key", ASCENDING)],
     {"unique": True, "name": "review_key_unique"}),
    ("employer_merge_reviews", [("resolved", ASCENDING), ("created_at", DESCENDING)],
     {"name": "open_reviews_idx"}),

    # === career sources (ownership) =======================================
    # `due_for_check` is the scheduler's query; `coverage_by_employer` is the
    # report's. Both must be indexed or the coverage number costs a COLLSCAN
    # every time anybody asks for it.
    ("career_sources", [("source_id", ASCENDING)],
     {"unique": True, "name": "source_id_unique"}),
    ("career_sources", [("employer_id", ASCENDING), ("state", ASCENDING)],
     {"name": "employer_state_idx"}),
    ("career_sources", [("state", ASCENDING), ("next_check_at", ASCENDING)],
     {"name": "due_check_idx"}),
    ("career_sources", [("ats_vendor", ASCENDING), ("tenant", ASCENDING)],
     {"name": "vendor_tenant_idx"}),
    ("career_sources", [("member_key", ASCENDING)],
     {"sparse": True, "name": "member_key_idx"}),
    ("career_sources", [("state", ASCENDING), ("ats_vendor", ASCENDING)],
     {"name": "state_vendor_idx"}),
    ("career_sources", [("verified_domain", ASCENDING)],
     {"sparse": True, "name": "verified_domain_idx"}),
    # `canonical_employer.build_board_ownership` reads every owner-verified
    # source on every ingest-cache refresh and on every backfill pass.
    ("career_sources", [("ownership_verified", ASCENDING),
                        ("ats_vendor", ASCENDING), ("tenant", ASCENDING)],
     {"name": "ownership_board_idx"}),

    # === canonical employer attribution on postings =======================
    # Same two-index shape `tenant` already has, because the canonical filter
    # runs the same two queries: a ranked first page (`posted_at DESC`) and a
    # keyset continuation (`posted_at DESC, job_id ASC`). PARTIAL on the field
    # existing — most postings do not carry one and never will, and a partial
    # index over the attributed third is a third of the size.
    #
    # `$exists`, NOT `$type: "string"`. A partial index is eligible only for a
    # query the planner can prove is a subset of its filter, and an equality on
    # a string does not prove `$type: "string"` — the subset check does not
    # reason about types. Declared that way, both of these indexed the right
    # rows and were never CHOSEN: 1,544 ms on a fallback plan vs 17 ms here,
    # measured on live inventory.
    ("job_postings", [("status", ASCENDING), ("canonical_employer_id", ASCENDING),
                      ("posted_at", DESCENDING)],
     {"name": "active_canonical_employer_posted_at",
      "partialFilterExpression": {"canonical_employer_id": {"$exists": True}}}),
    ("job_postings", [("status", ASCENDING), ("canonical_employer_id", ASCENDING),
                      ("posted_at", DESCENDING), ("job_id", ASCENDING)],
     {"name": "active_canonical_employer_keyset",
      "partialFilterExpression": {"canonical_employer_id": {"$exists": True}}}),
    # The canonical twin of `employer_id_status`. A company filter carrying
    # BOTH spellings (an old saved search plus a fresh autocomplete pick) is a
    # `$or`, Mongo subplans only ONE rooted `$or` and the freshness window is
    # already it — so every branch of the company `$or` must be independently
    # indexable, and neither `status`-prefixed index above can serve a branch
    # that does not carry `status`. Measured live: 8,033 ms / 36,964 docs
    # examined without this index, 467 ms / 678 with it.
    ("job_postings", [("canonical_employer_id", ASCENDING), ("status", ASCENDING)],
     {"name": "canonical_employer_status",
      "partialFilterExpression": {"canonical_employer_id": {"$exists": True}}}),
    ("employer_board_conflicts", [("review_key", ASCENDING)],
     {"unique": True, "name": "board_conflict_key_unique"}),
    ("employer_board_conflicts", [("resolved", ASCENDING),
                                  ("active_postings", DESCENDING)],
     {"name": "board_conflict_queue"}),

    # === tech-feed saved searches =========================================
    # Mirrors `tech_feed_saved_searches.ensure_indexes()`. The unique key is
    # `(user_email, client_id)`, which is what makes a retried save one row.
    ("tech_feed_saved_searches", [("user_email", ASCENDING),
                                  ("client_id", ASCENDING)],
     {"unique": True, "name": "user_client_search_unique"}),
    ("tech_feed_saved_searches", [("user_email", ASCENDING),
                                  ("updated_at", DESCENDING)],
     {"name": "user_recent_searches"}),

    # === tech-feed telemetry ==============================================
    # Non-PII event stream, TTL 90 days. Mirrors
    # `tech_feed_telemetry.ensure_indexes()`.
    ("tech_feed_events", [("at", DESCENDING)], {"name": "event_recent"}),
    ("tech_feed_events", [("event", ASCENDING), ("at", DESCENDING)],
     {"name": "event_type_recent"}),
    ("tech_feed_events", [("expires_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "event_ttl"}),

    # === coverage snapshots ===============================================
    ("coverage_snapshots", [("measured_at", DESCENDING)],
     {"name": "coverage_snapshot_recent"}),

    ("tech_feed_company_requests", [("request_id", ASCENDING)],
     {"unique": True, "name": "company_request_id_unique"}),
    ("tech_feed_company_requests", [("user_email", ASCENDING),
                                    ("created_at", DESCENDING)],
     {"name": "company_request_user_recent"}),
    ("company_discovery_candidates", [("intake_key", ASCENDING)],
     {"unique": True, "name": "intake_key_unique"}),
    ("tech_feed_alert_deliveries", [("idempotency_key", ASCENDING)],
     {"unique": True, "name": "alert_delivery_idempotency"}),
    ("tech_feed_saved_searches", [("alerts.enabled", ASCENDING),
                                  ("alerts.last_evaluated_at", ASCENDING)],
     {"name": "saved_search_alerts_due"}),

    # === official career-URL verification events ==========================
    ("official_career_url_checks", [("domain", ASCENDING)],
     {"unique": True, "name": "url_check_domain_unique"}),
    ("official_career_url_checks", [("outcome", ASCENDING),
                                    ("checked_at", DESCENDING)],
     {"name": "url_check_outcome_idx"}),

    # === Browser Radar (docs/specs/browser-radar.md) ======================
    # Mirrors `browser_radar_service.INDEX_SPECS` (a test holds the two
    # equal). TTL on the batch rows, the per-account counters, the fleet's
    # hourly counters and the coverage snapshots.
    ("browser_radar_batches", [("expire_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expire_at"}),
    ("browser_radar_usage", [("expire_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expire_at"}),
    # The claim (`radar-2`): boards in the registry that are due, oldest
    # first, `rank` ordering boards equally due, `parked_until` read from the
    # key. One guarded find_one_and_update per board walks this from the top.
    ("browser_radar_board_leases", [("in_registry", ASCENDING), ("due_at", ASCENDING),
                                    ("rank", ASCENDING), ("parked_until", ASCENDING)],
     {"name": "radar_board_due"}),
    # A release finds its board by the lease id. Sparse: a free board has none.
    ("browser_radar_board_leases", [("lease.id", ASCENDING)],
     {"name": "radar_board_lease_id", "sparse": True}),
    ("browser_radar_coverage_snapshots", [("measured_at", DESCENDING)],
     {"name": "radar_coverage_recent"}),
    ("browser_radar_coverage_snapshots", [("expire_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expire_at"}),
    ("browser_radar_fleet", [("expire_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expire_at"}),
    # Single postings the registry cannot place (`radar-3`): kept 30 days past
    # the last sighting. Admin counts read `state` and group by `host`.
    ("browser_radar_reports", [("expire_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expire_at"}),
    ("browser_radar_staged_postings", [("expire_at", ASCENDING)],
     {"expireAfterSeconds": 0, "name": "ttl_expire_at"}),
    ("browser_radar_staged_postings", [("state", ASCENDING)],
     {"name": "radar_staged_state"}),
    ("browser_radar_staged_postings", [("host", ASCENDING)],
     {"name": "radar_staged_host"}),
    ("browser_radar_staged_postings", [("kind", ASCENDING), ("check_after", ASCENDING)],
     {"name": "radar_share_due"}),

]

# Indexes DROPPED by this migration (Guest Onboarding v2: plaintext identity
# lookup fields are removed — no raw email/phone/resume-signature index may
# remain). Dropping a non-existent index is logged and skipped.
DROP_INDEXES = [
    ("guest_sessions", "identity_name_normalized"),
    ("guest_sessions", "identity_emails"),
    ("guest_sessions", "identity_phones"),
    ("guest_sessions", "identity_resume_hashes"),
]

# Indexes dropped AFTER the create pass (safe-reindex ordering). A superseded
# UNIQUE index may be dropped only once its replacement exists, else there is a
# window with no uniqueness enforcement. run_drops(POST_CREATE_DROP_INDEXES) is
# therefore called in main() AFTER run() (create pass), never before.
POST_CREATE_DROP_INDEXES = [
    # DEFECT L: the global unique job_id_1 is superseded by the per-user compound
    # unique user_email_job_id_unique (created above in run()). Dropping the global
    # unique is what actually lets user B save a posting user A already saved.
    ("saved_jobs", "job_id_1"),
    # Same class of bug on the quota ledger: the GLOBAL unique on idempotency_key
    # is superseded by the (user_email, feature, date, idempotency_key) partial
    # unique created above. It must go, or user B reserving under a key user A
    # already used still collides — a cross-tenant denial instead of B's own
    # reservation.
    ("quota_ledger", "idempotency_key_unique"),
]


def _fmt(keys, opts):
    key_str = ", ".join(f"{k}:{'desc' if d == DESCENDING else 'asc'}" for k, d in keys)
    flags = []
    if opts.get("unique"):
        flags.append("unique")
    if opts.get("sparse"):
        flags.append("sparse")
    if "expireAfterSeconds" in opts:
        flags.append(f"TTL={opts['expireAfterSeconds']}s")
    suffix = f" [{', '.join(flags)}]" if flags else ""
    return f"{{{key_str}}}{suffix}"


def run_drops(db, dry_run: bool, drops=DROP_INDEXES):
    """Drop superseded indexes (v1 → v2 migrations). Missing indexes skip."""
    for coll, name in drops:
        label = f"{coll}.{name}"
        if dry_run:
            print(f"  [would-drop]   {label}")
            continue
        try:
            if name in db[coll].index_information():
                db[coll].drop_index(name)
                print(f"  [dropped]  {label}")
            else:
                print(f"  [absent]   {label}")
        except (OperationFailure, PyMongoError) as e:
            print(f"  [DROP-FAILED] {label}: {e}")


def run(db, dry_run: bool):
    created = defaultdict(int)
    existed = defaultdict(int)
    failed = defaultdict(int)

    for coll, keys, opts in INDEX_SPECS:
        opts = {**opts, "background": True}
        name = opts["name"]
        label = f"{coll}.{name} -> {_fmt(keys, opts)}"

        if dry_run:
            print(f"  [would-ensure] {label}")
            created[coll] += 0  # register collection in summary
            continue

        try:
            existing = set(db[coll].index_information().keys())
            db[coll].create_index(keys, **opts)
            if name in existing:
                existed[coll] += 1
                print(f"  [exists]   {label}")
            else:
                created[coll] += 1
                print(f"  [created]  {label}")
        except (OperationFailure, PyMongoError) as e:
            failed[coll] += 1
            print(f"  [FAILED]   {label}: {e}")

    return created, existed, failed


def main():
    dry_run = "--dry-run" in sys.argv
    db = DBConnect().get_db()
    mode = "DRY RUN" if dry_run else "APPLY"
    print(f"== migrate_indexes ({mode}) on db '{db.name}' (LIVE Mongo connection) ==")
    print(f"   {len(INDEX_SPECS)} index spec(s) across "
          f"{len({c for c, _, _ in INDEX_SPECS})} collection(s)\n")

    run_drops(db, dry_run)
    created, existed, failed = run(db, dry_run)
    # Safe-reindex ordering: drop superseded UNIQUE indexes ONLY after their
    # replacements were built by the create pass above (DEFECT L: job_id_1).
    run_drops(db, dry_run, POST_CREATE_DROP_INDEXES)

    print("\n== Summary by collection ==")
    all_colls = sorted({c for c, _, _ in INDEX_SPECS})
    total_specs = total_created = total_existed = total_failed = 0
    for coll in all_colls:
        n_specs = sum(1 for c, _, _ in INDEX_SPECS if c == coll)
        c, e, f = created[coll], existed[coll], failed[coll]
        total_specs += n_specs
        total_created += c
        total_existed += e
        total_failed += f
        if dry_run:
            print(f"  {coll:<24} would ensure {n_specs}")
        else:
            print(f"  {coll:<24} specs={n_specs} created={c} exists={e} failed={f}")

    print(f"\n  TOTAL specs={total_specs}", end="")
    if not dry_run:
        print(f" created={total_created} exists={total_existed} failed={total_failed}")
    else:
        print(" (dry run — nothing written)")

    print("\nDone." + ("  (dry run — no indexes created)" if dry_run else ""))
    if not dry_run and total_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
