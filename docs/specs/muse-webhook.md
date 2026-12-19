# Muse Workday webhook

The Jobs blueprint receives one authenticated public `job.found` event at `POST /api/jobs/webhooks/muse`. This endpoint has a dedicated machine credential. It never requests the employer page. Only grant this credential to a provider authorized to supply these public postings. Authentication cannot prove that the text is complete or accurate.

## Deployment

1. Deploy the API and scheduler from the same commit. Set `MUSE_WEBHOOK_MODE=dry_run` and configure one authentication method below in the protected server environment used by both containers. Recreate both processes after changes. The default mode is off.
2. Send a single authenticated synthetic fixture with a registered board path. Expect HTTP 200 with `{"status":"dry_run","stored":false}`. No inbox or listing write occurs. Check unauthenticated requests return 403. Discard the fixture outbox before activation.
3. After owner approval, set mode to `on` in both services. Start with a small canary, verify the resulting job ID, requirements, sections and duplicate behavior, then enable 15-minute provider delivery. Restore `off` on both services to pause acceptance and processing. Pending deliveries remain queued. Coordinate key rotation with the sender.
4. Monitor the scheduler's `muse_ingest` result, due events, oldest queued age and terminal failures in `muse_events`. Investigate any `failed` state before replay. A 202 records an event, with publication decided later. Background work runs every minute with a 45-second budget, five-minute leases and six attempts. Completed events retain metadata for 30 days. Failed events retain the validated job for 30 days. Pending rows have no TTL.

## Sender contract

- Target after activation is `POST https://aspirely.me/api/jobs/webhooks/muse` with one UTF-8 JSON object per request, maximum 256 KiB including JSON encoding. No redirects.
- Select ONLY job.found for the Aspirely destination. Include public jobs even if you separately queued them for manual application. Never send job.queued, job.filed, job.skipped, job.rejected or job.closed. Never send fit_score, sponsorship labels, personal status, reasons, forms, credentials, cookies, private links or extra fields. Use a dedicated serializer and outbox destination. Preserve other integrations.
- Every job must have source "workday", company, title, location, public HTTPS job.url, req_id, description and reliable publication evidence. Use the correct registered public posting URL. Remove referral parameters, fragments, application steps and credentials. req_id must equal the exact suffix after the last underscore in the final Workday job URL segment, including any hyphen suffix. Preserve case. If missing or ambiguous, log locally for review.
- Field limits in characters are company 200, title 300, location 300, req_id 80, URL 2,000, description 80–40,000, optional employment_type 40. Queue over-limit records locally for review. Never truncate a JD to get accepted.
- Use posted_at as a YYYY-MM-DD date or timezone-aware ISO timestamp from the employer. If Workday only shows a relative label, use "posted_at": null, "posted_on": "Posted 2 Days Ago", "observed_at": "<UTC ISO time when you read it>" in the job object. Accepted labels include Posted Today, Posted Yesterday and Posted N Days Ago. Do not combine a real posted_at with these other fields. Preserve the original observation time on retries. If no reliable date exists, hold locally. Do not substitute discovery time.
- Omit employment_type and comp if unknown. Only send comp with both numeric positive min and max, uppercase ISO currency, and period year, month, week or hour, based on published evidence.
- Example schema only. Replace all example values with real evidence, generate new identifiers and fresh timestamps. Never submit the example.

```json
{
  "event": "job.found",
  "event_id": "evt_e988ab3952294e54ab56aaa88812540f",
  "idempotency_key": "workday:acme:External:JR1001:job.found",
  "sent_at": "2026-12-18T22:00:00Z",
  "job": {
    "source": "workday",
    "company": "Acme Corp",
    "title": "Software Engineer",
    "location": "Austin, TX",
    "req_id": "JR1001",
    "url": "https://acme.wd5.myworkdayjobs.com/External/job/Austin/Software-Engineer_JR1001",
    "posted_at": "2026-12-17",
    "employment_type": "Full time",
    "description": "Build reliable distributed data pipelines for our engineering team in Austin.\nMinimum qualifications\n3 years of Python experience.\nPreferred qualifications\nSQL and Docker.",
    "comp": {"min": 106900, "max": 229400, "currency": "USD", "period": "year"}
  }
}
```

## Choose one credential

Use a dedicated credential for this endpoint over HTTPS. Never put credentials in logs, chat, URLs, the frontend or a repository. Do not use a user token. Sending both header types is rejected. Invalid settings disable the receiver and the queue worker.

- For Muse's API key vault set `MUSE_WEBHOOK_AUTH=bearer`. Generate 32 random bytes formatted as 64 hex characters. Store this literal API key only in the sender's vault and password manager. Have the vault inject `Authorization: Bearer <key>` for the exact target only. Omit X-Signature. Set `MUSE_WEBHOOK_KEY_SHA256` on the server to the lowercase SHA-256 hex digest of those 64 ASCII characters with no newline. Do not decode the key as hex before hashing. To compute the digest locally with a hidden prompt, run `python -c "import getpass,hashlib; print(hashlib.sha256(getpass.getpass('API key ').encode('ascii')).hexdigest())"`. Anyone holding the API key can submit jobs. Rotate on suspected disclosure.
- For senders with secure signing support use `MUSE_WEBHOOK_AUTH=hmac` (default). Put an independent whitespace-free random secret of at least 32 random bytes in `MUSE_WEBHOOK_SECRET` and the sender's `JOB_WEBHOOK_SECRET`. Omit Authorization. Send X-Signature as "sha256=" followed by lowercase hex HMAC-SHA256 using the literal UTF-8 secret and exact raw body bytes.

## Delivery and duplicate control

In bearer mode, check for a disabled receiver first (503 with `{"status":"webhook_disabled"}`), then the credential (403), event and key agreement (400), timestamp and clock skew (400), job fields (400) and immutable delivery conflicts (409). A duplicate returns `{"status":"duplicate"}` with an additional `"state":"failed"` only for terminal failures. The server setting is the SHA-256 verifier, so there is no plaintext MUSE_WEBHOOK_BEARER_TOKEN setting.

- Create a stable key per board and requisition for job.found. For first discovery the recommended key is "wd:" plus the lowercase SHA-256 hex digest of a compact JSON array [domain, wd_host, tenant, site, req_id, "job.found"]. Normalize board identity consistently. Do not key on tracking URLs, title or location alone. Keep both identifiers within 180 characters using only ASCII letters, digits and : _ . / - . Deduplicate before enqueueing. Do not re-send unchanged jobs each tick. To maintain liveness, at most once each UTC day after an actual new observation of an open posting, send a new job.found event with a new event_id and a date-scoped key (include the UTC observation date in that hash). Never generate sightings from cached data. A fresh observation confirms liveness only. Preserve the original event ID, key, job and date on retries. Keep alternate URLs linked to the same record. Hold revisions for review because this receiver protects existing full descriptions.
- Write each event to the durable outbox before delivery. Persist a unique event_id, idempotency_key and immutable job object. On each attempt set sent_at to the current UTC instant and X-Timestamp to that same instant in Unix seconds. Serialize once and authenticate as above. The timestamp and sent_at must agree within the same second and be within five minutes of server time.
- Both methods require Content-Type: application/json, X-Job-Event: job.found, Idempotency-Key: <same as body> and X-Timestamp: <unix seconds>. Keep throughput below 5 POSTs per second.
- 202 queued means stored for asynchronous processing. 200 duplicate means a previous delivery exists. Alert if its state is failed. 200 dry_run with stored=false is validation only. Keep that event available for later delivery. Never count it as published. On 408, 429, network errors and 5xx retry after 5s, 30s, 2m, 10m and 30m with jitter and respect Retry-After. Authenticate each attempt with a fresh sent_at and timestamp. Keep the event ID, key and job unchanged. Park exhausted retries for manual replay. Stop on persistent 403 or webhook_disabled. Quarantine other 4xx with reason and never cycle keys to avoid 409.


## Inventory safeguards

Use only known Workday board addresses and requisition paths. The registry determines the company name. The URL determines the requisition and canonical link. An existing record under a different crawler ID can be recognized by its canonical URL. Preserve existing full descriptions and respect confirmed closures. Only a complete new or missing description enters the inventory. Workday listing age rules still apply. Muse-supplied listings skip the regular outbound liveness probe. Separate crawlers and other user-initiated features retain their existing behavior. A fresh verified observation from Muse may refresh last-seen data. A missing observation never counts as proof of closure in the webhook.

The deterministic extractor reads the submitted text with section breaks. Existing personalization, eligibility, board snapshots and UI filters still apply. The sender cannot set a fit score. The dedicated endpoint accepts no applicant events and no raw HTML. Do not include personal information in free text.

Run `python -m pytest tests/test_muse_webhook.py -q` from the backend with test dependencies. All database tests use mongomock.


## Workday board progress

After each completed scheduled pass, send one separate authenticated POST to the
same receiver. Use the existing authentication and delivery headers with
`X-Job-Event: workday.coverage` and the matching `Idempotency-Key`. Replace
the example values with the actual state across the entire registry.

```json
{"event":"workday.coverage","event_id":"cov_123","idempotency_key":"cov:123",
 "sent_at":"2026-12-19T22:00:00Z",
 "coverage":{"registered":1958,"completed":400,"partial":300,"failed":80,
 "restricted":2,"unvisited":1176,"measured_at":"2026-12-19T21:59:59Z"}}
```

Every board belongs to exactly one current state. Count a board as completed
only after reaching the end of its applicable window, including empty results.
Partial means more pages remain. Separate temporary failures from restricted
boards. Unvisited means never attempted. Use actual UTC measurement time,
within the previous day and no more than five minutes ahead. Keep the
measurement, counts, key and event ID fixed across retries. Refresh sent_at
and X-Timestamp together. HTTP 200 recorded or duplicate acknowledges receipt.
Use an independent retry queue so reporting never blocks job delivery.

Authenticated GET `/api/jobs/tech-feed/coverage` returns `muse_workday`
alongside existing diagnostics. Visited equals registered minus unvisited.
A report older than 45 minutes is stale. Missing measurements return
`available: false`. The receiver retains reports for 30 days.
