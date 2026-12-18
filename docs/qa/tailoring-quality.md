# Tailoring quality rollout

The backend switch `TAILOR_QUALITY_ENABLED` defaults to false. The new writer and presentation pass apply to newly generated drafts when enabled. The independent evidence-v1 pipeline retains its own policy. No existing résumé is rewritten. This change does not migrate the database or revise ATS weights.

## Offline evaluation

Run the following commands from the backend root with Python 3.12, development dependencies, in-memory mongomock and live evals disabled.

```sh
python -m pytest -q -s evals/test_tailoring_evidence_matrix.py tests/test_tailor_prompt_quality.py tests/test_tailor_presentation.py tests/test_tailor_telemetry.py
python scripts/verify.py --full
```

The 60 synthetic cases split by profile. Eight development profiles and four held-out profiles each cover a direct match, adjacent work, career change, a thin posting and hostile input. Twelve cases have insufficient requirements for a score. Compare score components, term recall, first-bullet relevance, immutable fields and PDF and DOCX text order. Run the scorer locally. Keep external model calls stubbed. Scores from an existing draft measure the presentation pass only.

## Expected behavior

- Static instructions precede redacted variable data. Defensible adjacent skills must fit the applicant’s work and level. Keep qualifications, numbers, outcomes and employers intact. No filler projects or automatic metric injection.
- The summary targets two sentences and 30–45 words. Existing summary locks and explicit omissions take precedence. A failed optional pass can retain a longer source summary.
- Only on new drafts, after page selection, rank an opening contribution within each entry and try compacting crowded skill groups. Preserve required and preferred matches, credentials and category labels. Keep the original inventory in the manifest. Retain the previous view on a scoring or export regression. Verify the final ordering. Regeneration skips automatic presentation edits.
- The standard ATS score, screener and quality selection run without model scoring. Draft generation and the existing advisory fact verifier remain separate provider operations. Personalized responses do not enter a shared application cache. Only server-resolved guest postings are eligible for shared JD caching during rollout.
- The opt-in pass may require two more in-memory PDF renders. Pasted job descriptions can miss the cache more often. Measure both effects before expanding rollout.

## Review and rollback

Use at least 20 unseen synthetic pairs. Randomize order across at least three HR and three technical readers. Show each reviewer only one variant per profile for six seconds and counterbalance across reviewers. Ask for the role family and strongest contribution, then the method and result when available. Record correct responses against the source key. Follow with a full read for coherence, factual accuracy and attribution. Do not share user documents.

Compare a 10 percentage point recall improvement and a 50% relative reduction in list-like bullets against baseline. Treat them as goals. Investigate any loss of required evidence, unsupported changes to protected facts, incorrect quota handling, clipping, extra timeouts or score regressions. Use the same scorer and job analysis for each pair. A term in the first bullet does not establish recruiter recall or employer acceptance.

After review and authorization for a live trial, set the flag only on the selected test stack and restart its workers using the standard deployment process. The flag is process-wide. Keep it off on other stacks. Compare the same job type and model under each revision. Run `python scripts/tailor_latency.py` with the worker logs on stdin to summarize p50 and p95 completion times, failed jobs, retries, fallback attempts and uncached input per success. Inspect the existing daily usage report grouped by revision for model and token counts. Never log prompt text for this analysis.

To roll back, set the flag to false and redeploy the affected workers. Existing completed versions remain unchanged.
