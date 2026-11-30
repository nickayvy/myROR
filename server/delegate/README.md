# Delegated tasks (server/delegate/)

When the coach agrees to take a task off your plate, its `delegate_task` action becomes a
row in `delegated_tasks` and a `delegate.run` job. The job asks a cloud model (through
fal's OpenRouter route, using `FAL_KEY`) to do the task with a few tools. Only email is
supported so far, and an email task always ends as a **Gmail draft that you approve on
the phone**. Nothing is sent without that tap.

```
"email Sarah about the invoice"
  → coach: delegate_task {task, kind: email_draft}
  → delegated_tasks row (queued) + job delegate.run
  → model loop: find_contact → search_mail → create_draft → finish
  → row: needs_approval + draft            (phone gets delegate.updated)
  → phone: POST /api/delegate/{id}/send    (or /discard)
  → row: sent; the coach mentions it next time you talk
```

| File | What |
| --- | --- |
| `executor.py` | The tool loop, strict JSON schema per step, recipient check |
| `mail.py` | `GmailProvider` (Gmail + People REST), `FakeMail` |
| `google_auth.py` | One-time sign-in that writes the token |
| `jobs.py` | `delegate.run`: runs the task, records spend, stores the outcome |
| `store.py` | `delegated_tasks` queries |
| `../mirror_api/routers/delegate.py` | `GET/POST /api/delegate`, `POST /{id}/send`, `POST /{id}/discard` |
| `../db/migrations/0006_delegated_tasks.sql` | The table |

## Safety rules (enforced in code, not just the prompt)

- The model has no send tool. `send_draft` is called only by the `/send` route, which
  needs a paired phone's device token (or the Pi itself), and claims the row first so a
  double tap cannot send twice.
- A draft can only be addressed to an email that came from a contact lookup, a mail
  search result, or the task text. An invented address is refused and the model is told so.
- The model sees contact names and addresses, and for mail only sender, subject, date and
  Gmail's ~200-character snippet from the last 90 days. Never full message bodies.
- Every model call goes through fal with `X-Fal-Store-IO: 0`, and its cost (fal's
  `usage.cost`) is written to the spend ledger under purpose `delegate`, so the monthly
  cap applies.
- The model can do at most 6 steps per task. "Booking", "errand", "research" and "other"
  tasks are not supported yet: they come back as "needs you" and stay on your list.

## Turning it on

`.env` on the Pi:

```ini
DELEGATE_LLM=fal
DELEGATE_MODEL=anthropic/claude-haiku-5.5
DELEGATE_USER_NAME=            # your first name, to sign drafts (optional)
```

Then the database migration (`python -m db.migrate`) and the Google sign-in below.

## Connecting your Google account

This uses a **personal** Gmail account (set up 2026-11-29; a school account was ruled
out). You need a small Google Cloud project that identifies this app to Google. It is free
and takes about 10 minutes. Done once already: project `mirror` (ID `mirror-516302`),
client `mirror-desktop`, client file at `~/.config/mirror/google-client.json` on the Mac.

1. Go to <https://console.cloud.google.com/>, create a project (any name, e.g. "mirror").
2. **APIs & Services → Library:** enable **Gmail API** and **People API**.
3. **Google Auth Platform → Branding:** app name "Mirror", your email as support and
   contact email.
4. **Audience:** user type **External**, status **Testing**. Under *Test users*, add your
   Gmail address.
5. **Clients → Create client → Desktop app.** Download the JSON file and move it to
   `~/.config/mirror/google-client.json` (`chmod 600`). **Never leave it in the repo**,
   which is public; `.gitignore` blocks `client_secret*.json` as a backstop.
6. On the Mac, from `server/`:

   ```bash
   uv run python -m delegate.google_auth ~/.config/mirror/google-client.json
   ```

   Sign in with that Gmail account, click through "Google hasn't verified this app"
   (expected for your own app), and allow the requested access: read contacts, read
   mail, and compose drafts. The token is saved to
   `server/data/google/token.json` (git-ignored, mode 0600).
7. Copy it to the Pi:

   ```bash
   scp server/data/google/token.json nick@raspberrypi.local:myROR/server/data/google/token.json
   ```

### Things that may get in the way

- **School accounts may be blocked** by the school's Workspace admin. That's why this
  uses a personal Gmail.
- **Testing-mode tokens expire after 7 days** [from Google's OAuth docs; not yet observed
  here]. The job then reports "I need access to your school email first", and re-running
  step 6 fixes it. To avoid the weekly sign-in, set the app to *In production* under
  Audience. Google will show an "unverified app" warning on the sign-in screen, which is
  expected for a personal app.
- Directory search only applies to Workspace accounts. On a personal Gmail, lookups use
  your contacts and people you've emailed before.
- To revoke access at any time: <https://myaccount.google.com/permissions>.

## Verified so far

- fal's route accepts strict `json_schema` output: one call each to
  `anthropic/claude-haiku-5.5` (3.6 s) and `google/gemini-2.5-flash` (0.95 s), about
  $0.00003 each, on 2026-11-29.
- The executor, job, routes and double-send guard pass tests with a scripted model and a
  fake mailbox.
- **Live against real Gmail (2026-11-29):** "email myself a test note" produced a draft
  to the user's own address in 6.1 s for $0.00045 (two Haiku calls through fal), status
  `needs_approval`, nothing sent. A contact lookup returned results. Not yet run on the
  Pi or end to end from the coach and phone.
