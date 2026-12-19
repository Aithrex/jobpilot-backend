# Gmail tracking and Google OAuth

## Published client

On 2026-12-19 the owner session showed project `500194612429` in Google Auth
Platform as **External, In production**. The console counted **5 of 100
OAuth users** at that check. Branding was verified and Data Access listed
no declared scopes. This was a read-only inspection. No Google settings
changed. Recheck the console for current counts.

This client does not use the Testing allowlist. Users choose Connect Gmail
and consent at Google. Do not export registrations to Google or promise a
seven-day expiry. Keep existing approvals dormant. Reconnect only when a
token actually fails or a required permission is missing.

**Restricted-scope verification remains outstanding.** The backend requests
`openid`, `email` and `https://www.googleapis.com/auth/gmail.readonly`.
Google classifies [gmail.readonly as restricted](https://developers.google.com/workspace/gmail/api/auth/scopes).
Review Data Access and the Verification Center with the owner before broader
rollout, including Google's scope justification, demo and server-side data
security assessment requirements. Branding approval alone does not verify
the Gmail scope. [Google Auth Platform audience settings](https://support.google.com/cloud/answer/15549945?hl=en)
explain the production user limit and Testing rules.

For access blocks, check the Gmail client's user limit, scope verification,
Workspace policy, redirect URI and the independent feature switch. Ask for
the error name only. Do not collect a callback URL, tokens or email content.
The production Gmail access panel shows aggregate connections and scan health.

## Deployment checks

Compose loads `/etc/jobpilot/stack.env` for the API and worker. If an old
runtime override says `GOOGLE_OAUTH_CONSENT_MODE=testing`, the owner must
change it to `production` or unset it and recreate the services during the
next rollout. `GMAIL_ACCESS_GATE` is ignored in production. This change does
not enable the feature switch or modify any live settings.

On the box (read-only, prints setting names and three non-secret values):

```bash
sudo grep -E '^(GMAIL_OAUTH_ENABLED|GOOGLE_OAUTH_REDIRECT_URI|GOOGLE_OAUTH_CONSENT_MODE)=' /etc/jobpilot/stack.env
sudo grep -oE '^(GMAIL_TOKEN_ENCRYPTION_KEY|GOOGLE_OAUTH_CLIENT_ID|GOOGLE_OAUTH_CLIENT_SECRET)=' /etc/jobpilot/stack.env
```

Expected:

| Setting | Must be |
|---|---|
| `GMAIL_OAUTH_ENABLED` | `true`. Unset means OFF in production, and the tracker says Gmail is unavailable. |
| `GOOGLE_OAUTH_REDIRECT_URI` | `https://aspirely.me/oauth/gmail/callback`, and the same string under **Authorized redirect URIs** on the OAuth client in Google Cloud. A mismatch fails on Google's screen with `redirect_uri_mismatch`. |
| `GMAIL_TOKEN_ENCRYPTION_KEY` | Present, and **the same value AWS used**. Stored tokens were encrypted with it. Missing: Connect is hidden. Different: every existing connection fails to sync with "a problem on Aspirely's side" until the old value is restored (connections are deliberately not marked dead for this). |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | Present. These are the Gmail client, not the Google sign-in client. |
| `GOOGLE_OAUTH_CONSENT_MODE` | Use `production` or leave unset. Explicit `testing` reactivates tester gates. |

The worker also reports aggregate connection health without credentials.

```bash
docker compose --env-file /etc/jobpilot/compose.env exec worker python -c \
  "from services.gmail_service import print_health; print_health()"
```

## Separate projects explicitly in Testing only

Use these steps only for a separate Google client configured for Testing
with `GOOGLE_OAUTH_CONSENT_MODE=testing`. These tools are disabled for
the published Aspirely client.

#### After registrations or during a periodic check

1. In **Admin portal > Gmail access > Compare registered users**, paste the
   current Google tester addresses and enter the quota already consumed. Use
   an empty list and 0 only for a new, unused project.
2. Select **Preview additions**. Review the proposed addresses, copy the batch
   and add it in Google Cloud. Check which addresses Google accepted.
3. Select **Clear** and clear your clipboard. For previously requested
   addresses, **Mark as added** sends the requester an email. Do that only
   after confirming the exact address in Google Cloud. The default `try` gate
   lets a pre-added user connect without an Aspirely approval record.
4. Recheck using a fresh Google snapshot next time. A preview never enrolls
   testers, records approvals, sends email or grants mailbox access. Each user
   still consents through Google.

The preview uses active, verified Gmail registrations and verified Google
sign-in identities matching the registered email. It prioritizes requests
before older registrations, groups personal Gmail aliases, and skips known
testers and connected accounts. Other domains and requests for a different
address need review. The batch fits the remaining quota, using the larger of
Google's consumed count and the combined number of known testers. Aspirely
has no live view of Google's list. Keep the snapshot private and current.

For an owner running from the backend checkout with configured DB access,
the same comparison is available in the CLI. The first command only prints
counts. The second creates a **new** comma-separated file in an existing
private directory outside the workspace. Replace `12` with Google's current
consumed count. Use one address per line or commas for the input.

```bash
python scripts/gmail_test_users.py
python scripts/gmail_test_users.py --existing /private/current.txt --used 12 --output /private/additions.txt
```

Use `--include-custom-domains` only for manual review of additional verified
addresses whose Google account status is unknown. Remove both private files
after use. The local backend environment can target production. This planner
performs reads only.

#### Individual access requests

Since 2026-11-16 everyone sees **Connect Gmail** (`GMAIL_ACCESS_GATE` unset
means `try`). A person Google stops comes back to the tracker and is offered
**Ask for access**:

1. They give the Google address they will connect. The request is emailed to
   `GMAIL_ACCESS_NOTIFY_EMAIL` (default harshith@aithrex.tech, `off` silences it).
2. **Admin portal > Gmail access** lists who is waiting. Copy the address, add
   it under **Test users** in Google Cloud, then press **Mark as added**.
3. The person is emailed, and Google's screen opens on the account you added
   the next time they press Connect. Marking is optional under `try` (they can
   connect as soon as Google lists them) but it sends that email.

The panel shows the number of recorded or connected addresses. Use
**Record an address you already added** for anyone on Google's list
who has not asked in the app. Anyone already connected is let through without
a record. `GMAIL_ACCESS_GATE=invite` restores ask-first; `open` switches the
asking off.
