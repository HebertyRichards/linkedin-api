# linkedin-api

A small worker that watches job searches on **LinkedIn**, **Gupy**, **Remotar**, **Himalayas** and **Workable**
and alerts you, by **email (Resend)**,
**WhatsApp (Evolution API)** or **Telegram (Bot API)**, when a new job that fits your resume shows up, Easy
Apply or not. Each job line ends with its source (LinkedIn, Gupy, Remotar, Himalayas or Workable), where you
apply. One configured channel
must accept each alert; the others are the fallback.

It does not apply for you and needs no database.

> **Read this first.** LinkedIn has no official API for this (see [ADR 0002](docs/adr/0002-busca-publica-do-linkedin-sem-login.md)).
> The worker reads LinkedIn's public, logged-out job search. LinkedIn's User Agreement (§8.2) forbids
> automated access, so the risk of blocking is yours. The worker keeps it low on purpose: one request per
> search per cycle, no login, no cookies, and it backs off when LinkedIn answers 429. Never point it at a
> logged-in session.
>
> The other sources are read the same way, with no key, no login and no cookies: Gupy's public search page
> (`portal.gupy.io`, the JSON embedded in it), Remotar's and Workable's site JSON (undocumented) and Himalayas'
> public API (documented). Any of them can change without notice, and the terms risk is the same kind. Every
> source is read once per cycle (`POLL_INTERVAL_SECONDS`, 30 min by default), all of them at the same time.

## Tech stack

- **Python 3.13+**, `asyncio` (every source is one task in the same loop)
- **httpx**: every HTTP call (job sources, AI, Resend, Evolution, Telegram), with timeouts and retries
- **Pydantic** and **pydantic-settings**: the job and resume models, and the `.env` validated at boot
- **PyYAML**: reads the resume
- **fpdf2**: the tailored resume PDF and the daily report PDF
- **Jinja2**: the look of the job alert and of the daily report (`app/templates/`)
- **AI**: any OpenAI-compatible chat API with structured JSON output (Gemini with billing first and Groq as
  fallback, or Groq's free tier alone)
- **Tooling**: pytest + pytest-asyncio, mypy (strict), ruff, gitleaks (pre-commit and CI), uv (lockfile)
- **Run**: Docker image (non-root), deployed on Railway by GitHub Actions; or any machine with Python

## How it works

```
at boot (before the first cycle) and every 6 hours: digest
  for each search, on every source: jobs of the last 7 days (LinkedIn: f_TPR=r604800, up to 3 pages)
  score the jobs not seen yet 10 at a time until a round has one scored 50 or more (at most 5 rounds,
  50 scores); send that round's 50+ in one message; none after 5 rounds: no message
  /resumo on Telegram runs the same digest now, without moving the 6-hour clock
  /vagas on Telegram lists 20 jobs of any date with their scores, whatever the score; marks nothing but closed jobs

every ~30 min (±20%), all sources at the same time (one asyncio task each; searches inside a source in turn)
  LinkedIn: for each search (max 3), jobs posted in the last hour (f_TPR=r3600), up to 3 pages
  Gupy, Remotar, Himalayas, Workable: each OR alternative of each search is one request (page 1, 2 s apart),
    jobs published in the last hour; quotes are dropped
  titles with a NOT term are dropped; new = job keys (source:id) not seen before
  first read of a search on a source = baseline: what is already posted is marked as seen, nothing is sent
  score each new job: 50 or more -> send    below 50, on-site or closed -> marked as seen, never sent
  send: primary channel -> fallback channel
  accepted -> remember the ids    both failed -> keep them pending, the next cycle tries again
```

- **One alert per job.** When more than 3 new jobs arrive in one cycle, they go together, up to 10 per
  message. Batching saves the free Resend quota (100 emails a day) and keeps WhatsApp from looking like
  bulk sending.
- **Links are rebuilt from the job id** (`https://www.linkedin.com/jobs/view/<id>/`), never copied from the
  page. A Gupy link is `https://<company>.gupy.io/job/<token>`: the token is built from the id, and only the
  company's career subdomain comes from the page, accepted as a single DNS label under `gupy.io`. Remotar,
  Himalayas and Workable links are built the same way from an id whose shape is checked
  (`remotar.com.br/job/<n>`, `himalayas.app/companies/<company>/jobs/<slug>`, `jobs.workable.com/view/<code>`).
- **"Delivered" means the provider accepted the message** (a 2xx from Resend, Evolution or Telegram). If the primary
  times out after sending and the fallback also succeeds, you get the alert twice. That is the
  at-least-once trade-off.
- **Only a job scored 50 or more goes out, on every channel.** Each new job gets a score (0-100) against
  your resume, with the reason and what is missing, and the best scores go first. The AI (Gemini or Groq, see
  [ADR 0012](docs/adr/0012-gemini-pago-como-principal-e-groq-como-reserva.md)) reads the job page and the resume without the contact block. Below 50, on-site and closed jobs are
  marked as seen and never sent. When the AI or the job page is down, the job is not sent and not marked: a
  later cycle or digest scores it (a job page that fails 3 times without a block is given up).
- **Every job sent gets a resume tailored to it,** attached to the email as a
  PDF, with a preview in the card (summary, top highlights, projects). The AI only picks and orders what
  the resume YAML already has and rewrites the summary; the code checks every pick and drops a summary
  that names a technology or a seniority level the resume does not have. Telegram gets the PDF right after
  the text; WhatsApp gets the text only. A Gupy job gets a text file to paste into Gupy's fields instead of the PDF.
- **A LinkedIn job that applies on Gupy gets that text too,** plus the Gupy link and place. LinkedIn hides the
  destination behind the login, so a job scored 50+ with an external application is looked up on Gupy's public search
  by title and company (one request). Not found, or Gupy down: it goes with the PDF, as before. See
  [ADR 0013](docs/adr/0013-vaga-do-linkedin-procurada-na-gupy.md).
- **A job in another language gets the resume in that language.** The score reads the job's language; when it
  is not the one the resume YAML declares (`idioma`), the tailored resume is translated by the AI as the last
  step, and the code checks every item against its original (no new technology, number, language level or
  seniority). If the translation fails, the resume goes in the YAML's language and the message says so.
- **If a job source fails for 1 hour in a row,** you get one "source failing" alert naming it, at
  `ADMIN_EMAIL_TO` when it is set (LinkedIn, Gupy,
  Remotar, Himalayas or Workable). It is not repeated until that source recovers. A failure is an error, a block, or a page the parser
  no longer recognizes (the markup or the embedded JSON changed, or a challenge page came back); a Gupy,
  Remotar, Himalayas or Workable answer where no job is recognized is a failure, not "0 jobs".
- **A cycle logs one line** (`Cycle done: 2 of 2 search(es) answered, 1 new job(s)`) only when it found new jobs
  or a search failed; a quiet cycle logs at `DEBUG`. The `Digest done` line every 6 hours shows the worker is
  alive. A block (429) stops that source's read at the first search, with one warning. Logs go to stdout.

## Environment variables

You need **one complete channel**. Both are recommended, because without a second channel there is no
fallback, only a retry on the next cycle. A half-configured channel stops the worker at startup. The
error names the missing variables and never prints their values.

| Variable | Required | Default | What it is |
|---|---|---|---|
| `JOB_KEYWORDS` | yes | — | Up to 3 searches, comma separated: `python, typescript`, in LinkedIn's syntax (`(a OR b) NOT senior`). Try each term in LinkedIn's search first: a term LinkedIn does not recognize is dropped, and the search returns jobs from any field. The other sources get the same value: each OR alternative is its own request, quotes are dropped, and NOT terms are applied to the title by the worker |
| `JOB_LOCATION` | yes | — | **English** name as LinkedIn spells it: `Brazil`, `São Paulo`. `Brasil` is ignored by LinkedIn and returns US jobs. Gupy keeps only the jobs whose city, state or country it names (Gupy has jobs abroad too). Remotar, Himalayas and Workable ignore it: they are fixed on Brazil |
| `RESEND_API_KEY` | email | — | Resend API key |
| `EMAIL_TO` | email | — | Who gets the email |
| `EMAIL_FROM` | no | `onboarding@resend.dev` | Sender: `alerts@your-domain.com` or `Alerts <alerts@your-domain.com>` |
| `EVOLUTION_API_URL` | WhatsApp | — | Evolution base URL, `https://` (plain `http` only for `localhost` or `*.railway.internal`) |
| `EVOLUTION_API_KEY` | WhatsApp | — | The **instance** token |
| `EVOLUTION_INSTANCE` | WhatsApp | — | Instance name |
| `WHATSAPP_TO` | WhatsApp | — | Your number with country and area code (`5511999999999`) or a group id (`...@g.us`) |
| `TELEGRAM_BOT_TOKEN` | Telegram | — | Bot token from @BotFather (secret) |
| `TELEGRAM_CHAT_ID` | Telegram | — | Numeric id of your chat with the bot (a group id is negative) |
| `NOTIFY_PRIMARY` | no | `whatsapp` | Channel tried first (`email`, `whatsapp` or `telegram`); then email, WhatsApp, Telegram. Email, when set, always gets a copy of the job alerts |
| `POLL_INTERVAL_SECONDS` | no | `1800` | Seconds between cycles, minimum 60 |
| `LLM_API_KEY` | yes | — | Job scoring: only jobs scored 50 or more go out. Gemini key from a project with billing, or a free Groq key |
| `RESUME_FILE` | yes (or `RESUME_YAML`) | — | Path of the resume YAML (git-ignored). Local runs |
| `RESUME_YAML` | yes (or `RESUME_FILE`) | — | The resume YAML itself, pasted as a multi-line variable. Railway |
| `LLM_API_URL` | no | `https://api.groq.com/openai/v1` | Any OpenAI-compatible API; Gemini: `https://generativelanguage.googleapis.com/v1beta/openai` |
| `LLM_MODEL` | no | `openai/gpt-oss-20b` | Model used for the score |
| `LLM_TAILOR_MODEL` | no | `openai/gpt-oss-120b` | Model that tailors the resume (score 50 or more) |
| `LLM_FALLBACK_API_URL` | no (all three or none) | — | Second OpenAI-compatible provider, asked when the first gives no answer (e.g. Groq, `https://api.groq.com/openai/v1`) |
| `LLM_FALLBACK_API_KEY` | with the fallback | — | Key of that provider |
| `LLM_FALLBACK_MODEL` | with the fallback | — | One model for both the score and the resume; it must support structured outputs (json_schema) |
| `STATE_FILE` | no | memory only | Path of the seen-jobs file, e.g. `/data/seen.json` on a volume |
| `ADMIN_EMAIL_TO` | no | — (no report) | Who runs the worker: gets the [daily report](#daily-report) and the "source failing" alerts. Needs `RESEND_API_KEY` |
| `LOG_LEVEL` | no | `INFO` | |
| `APP_ENV` | no | `development` | `production` switches the logs to JSON |
| `LOG_JSON` | no | `false` | `true` switches the logs to JSON without changing `APP_ENV` |

### How to get each value

**Resend**
1. Create an account at [resend.com](https://resend.com).
2. Go to **API Keys → Create API Key**, choose "Sending access", and set the result as `RESEND_API_KEY`.
3. Set `EMAIL_TO`. Without a verified domain, Resend only sends from `onboarding@resend.dev`, and only to
   **the email of your Resend account**, so `EMAIL_TO` must be that address. Any other address fails at the
   first send, not at boot: the log shows `status 403: You can only send testing emails to ...` and the alert
   goes to the next channel. Fix it with step 4, or set `EMAIL_TO` to the account's email.
4. To send to any address, add a domain under **Domains**, create the DNS records Resend shows, and set
   `EMAIL_FROM` to an address on that domain.

**Evolution (WhatsApp)**
1. Reuse the Evolution server you already run, and set its public URL as `EVOLUTION_API_URL`.
2. Create a **new instance** with a **dedicated number**, not a business or personal number you depend
   on. Messages that the bot starts break WhatsApp's terms, and a Baileys number can be banned.
   ```bash
   curl -X POST "$EVOLUTION_API_URL/instance/create" \
     -H "apikey: $EVOLUTION_GLOBAL_KEY" -H "Content-Type: application/json" \
     -d '{"instanceName": "job-alerts", "integration": "WHATSAPP-BAILEYS", "qrcode": true}'
   ```
3. Scan the QR code from `GET /instance/connect/job-alerts` with the dedicated phone.
4. Set the instance token as `EVOLUTION_API_KEY`, not the global key. The token is shown for the instance
   in the Evolution Manager.
5. From your own phone, send the bot a message once, so the chat exists on both sides.
6. To alert a group instead, add the bot number to the group and read the group id with
   `GET /group/fetchAllGroups/job-alerts?getParticipants=false`.

The worker sends only to `WHATSAPP_TO`. It never reads contacts and never answers messages.

**Telegram** (free, official API; you read the alerts in the Telegram app on your phone)
1. In Telegram, open **@BotFather**, send `/newbot`, pick a name, and set the token it gives as
   `TELEGRAM_BOT_TOKEN`.
2. Open your new bot and send `/start`: a bot can only write to someone who wrote to it first.
3. Find your chat id once: open `https://api.telegram.org/bot<token>/getUpdates` in any browser (the phone's
   works) and copy `message.chat.id` into `TELEGRAM_CHAT_ID`. Only a number is accepted, not a `@name`.
4. Optional: `NOTIFY_PRIMARY=telegram` to try it first.

Commands, typed in the bot's chat:
- `/resumo`: runs the digest now. The jobs arrive through the usual channels; the bot answers with how many
  went out. Once per 30 min (each run spends up to 50 LLM scores), and the 6-hour digest keeps its time.
- `/vagas`: lists 20 jobs of any date (seen or not), each with its score, best first, whatever the score. Only
  a view: no resume is tailored and only a closed job (left out) is marked as seen, so a job from 50 up still
  comes in the digest, which builds its resume. Up to 20 LLM scores (a job scored before in this run costs none); once per 30 min.
- `/status` (or `/start`): when the last cycle ran and when the next automatic digest comes.

The worker reads the bot's messages by long polling (`getUpdates`), so there is no webhook and no port. Only a
message from `TELEGRAM_CHAT_ID` counts; any other chat is ignored. In a group, every member can send
`/resumo`. A command sent while the worker was down is dropped. Two instances reading the same bot (a deploy
overlap) get a 409 for a moment; the worker waits 30 s and reads again. If the token leaks, send `/revoke` to
@BotFather and set the new one.

### Daily report

Set `ADMIN_EMAIL_TO` and, at midnight (Brasília time, UTC-3), that address gets a PDF about the day that ended: the
jobs sent (total, per source, per channel, and a list with title, company, source, score and its reason) and every
kind of warning and error of the log, with how many times it happened, when it last did and one example. The "source
failing" alerts go to it too, at once, and no longer to the channels of the jobs. Leave it empty: no report, and the
alerts go by those channels.

- It is a task inside the worker, not a Railway cron job, and it needs no database nor access to Railway's logs. See
  [ADR 0014](docs/adr/0014-relatorio-diario-dentro-do-worker.md).
- **Set `STATE_FILE` on a volume** (see [Deploying on Railway](#deploying-on-railway)). The counts are kept next to it,
  in `daily-report.json`. Without it, a deploy restarts the count, and the PDF says since when it counted.
- It goes through Resend even when the alerts go by Telegram or WhatsApp only: then set `RESEND_API_KEY` and leave
  `EMAIL_TO` empty. Without a verified domain, Resend delivers only to the email of your Resend account.
- One worker per person (one Railway service each): set it in each service. The subject and the PDF carry the service
  name (`RAILWAY_SERVICE_NAME`, which Railway sets by itself).
- Watching for someone else? The list shows the jobs they got and why each fits their resume: tell them first.
- A day with nothing to tell is reported too, with zeros: no email means the worker or Resend is down.

## The resume

Every score and every tailored PDF comes from one YAML resume. Start from
[`curriculo.example.yaml`](curriculo.example.yaml), made-up data with every field. The `contato` block is
printed on the PDF only and never sent to the AI. `idioma` declares the language the YAML is written in
(ISO 639-1: `pt`, `en`, `es`...); a language without built-in PDF labels (pt, en, es, fr, de, it) needs a
`rotulos` block. The PDF font prints Latin-1 only: a resume with a character outside it stops the boot. A
broken resume stops the boot with the name of the field, never its content.

There are three ways to hand it to the worker. Use exactly one: setting `RESUME_FILE` and `RESUME_YAML`
together stops the boot.

| Way | What to set | Best for |
|---|---|---|
| **File** | `RESUME_FILE=curriculo.yaml`, the file next to `.env` (`curriculo*.yaml` is git-ignored) | Running with Python on your machine |
| **Variable** | `RESUME_YAML` holding the whole YAML, multi-line | Railway or any host with no file of yours: Variables → New Variable, paste the file. To update it, edit the variable and redeploy |
| **File mounted in Docker** | the file mounted read-only, plus `RESUME_FILE` pointing at it | Running the Docker image locally. The image never contains a resume (`.dockerignore`) |

Docker, from the repo folder:

```bash
docker build -t linkedin-api .
docker run --env-file .env -e RESUME_FILE=/app/curriculo.yaml \
  -v "$PWD/curriculo.yaml:/app/curriculo.yaml:ro" linkedin-api
```

`docker run --env-file` does not read multi-line values, so with Docker use the file, not `RESUME_YAML`.
Locally the file is also simpler than `RESUME_YAML` in `.env`, because the YAML's own quotes would need
escaping there.

## Running locally

Railway is optional: the worker runs on any machine with **Python 3.13 or newer** (`python --version`),
for as long as the machine stays on. Every channel works locally: email and Telegram only call their
APIs, and WhatsApp needs an Evolution server you run (Docker on `http://localhost` is accepted).

The minimum `.env`: `JOB_KEYWORDS`, `JOB_LOCATION`, `LLM_API_KEY`, `RESUME_FILE` and **one** complete
channel. Telegram is the quickest to set up (free, no domain). Add `STATE_FILE=seen.json` (git-ignored)
so a restart does not forget the jobs already seen.

1. Create your resume from the example, with your own data (other ways: [The resume](#the-resume)):

   ```bash
   cp curriculo.example.yaml curriculo.yaml
   cp .env.example .env    # fill in the values, with RESUME_FILE=curriculo.yaml
   ```

   On Windows PowerShell use `copy` instead of `cp`.

2. Install and run. You need [uv](https://docs.astral.sh/uv/getting-started/installation/) (Windows:
   `winget install astral-sh.uv`). It creates `.venv` with exactly the versions in `uv.lock`.

   **Linux / macOS** (`make` is usually already there):

   ```bash
   make install    # .venv + dependencies
   make run
   ```

   **Windows with make.** Install GNU Make once (`winget install ezwinports.make` or
   `choco install make`), open a new terminal, then the same `make install` and `make run`.

   **Windows without make** (PowerShell):

   ```powershell
   uv sync --locked
   uv run python -m app.main
   ```

   The other targets run the same way: `uv run pytest -q` for `make test` (see the [Makefile](Makefile) for each
   one). If uv came from pip and the command is not found, use `python -m uv` in its place.

The first cycle takes the baseline, and alerts start with the next job that gets posted and scores 50 or
more. The first digest runs 6 hours after the boot: every deploy restarts that clock. Stop with Ctrl+C.

## Deploying on Railway

1. **New → GitHub Repo**, pick this repo. Railway builds the `Dockerfile`. No port and no healthcheck are
   needed: it is a worker.
2. In **Variables**, set the variables above and `APP_ENV=production`.
3. **Recommended:** keep the seen-jobs list across deploys. Without it, every deploy starts a new
   baseline, and jobs posted during the deploy are never alerted.
   - Right-click the service → **Attach Volume**, mount path `/data`.
   - Set `STATE_FILE=/data/seen.json`.
   - Set `RAILWAY_RUN_UID=0`: the image runs as a non-root user, and that is Railway's documented
     setting for writing to a volume.
   - A service with a volume runs a single replica and has a short pause on redeploy. That is fine
     here.
4. Pick how a new version goes live (below).

### Auto-deploy or deploy by tag

- **Auto-deploy (simplest).** Keep the repo connected in Railway: every push to `main` builds and goes
  live. The CI runs on GitHub at the same time, but Railway does not wait for it, so a broken commit can
  still go live.
- **Deploy by tag (recommended).** Nothing goes live on a push. Pushing a `v*` tag runs
  [`deploy.yml`](.github/workflows/deploy.yml), which deploys only when:
  1. the full CI passes on the tagged commit (lint, types, tests and the gitleaks secret scan), and
  2. the tag points to a commit already on `main`.

  Setup, once:
  1. In Railway, create a **Project Token** for the production environment (Project Settings → Tokens).
  2. In GitHub (Settings → Secrets and variables → Actions), add the secret `RAILWAY_TOKEN` with that
     token and the variable `RAILWAY_SERVICE` with the service name.
  3. In Railway, disconnect the repo from the service (Service → Settings → Source), or every push to
     `main` still deploys on its own.

  Each release:

  ```bash
  git tag v0.2.0
  git push origin v0.2.0
  ```

  A failed check stops the workflow before the deploy, and the version running keeps running. To roll
  back, redeploy the previous build in Railway → Deployments, or open the older tag's run in GitHub →
  Actions and click **Re-run all jobs**.

## Failure handling

| Dependency | Circuit breaker | Retries |
|---|---|---|
| LinkedIn search | Opens after 3 failures, or at once on 429/999. Waits 5 min, doubling up to 60 min, and honors `Retry-After` | None inside a cycle; the next cycle is the retry |
| Gupy, Remotar, Himalayas, Workable search | Same as LinkedIn, opening at once on 403/429; one breaker each | None; the next cycle is the retry |
| Resend | Opens after 5 failures, for 60 s | 3 attempts on network errors, 429 and 5xx. The `Idempotency-Key` makes a repeat safe |
| Evolution | Opens after 5 failures, for 30 s | 3 attempts, only when the request never left (connection error) or on 5xx. A read timeout is never retried, because the message may have gone |
| Telegram | Opens after 5 failures, for 30 s | Same as Evolution, plus a 429 whose `retry_after` is up to 30 s. A longer wait hands the alert to the next channel |

Before sending, the worker checks `GET /instance/connectionState/<instance>`. When the phone is not
connected, it goes straight to email. WhatsApp also has its own cap of 6 messages an hour; over that,
email takes over.

Telegram sends a long digest in several messages (4096 characters each, never cutting a job), then each
tailored resume. If any part fails, the whole alert counts as failed and the next channel sends it
complete: a part repeated on Telegram is better than a job or a resume lost.

## Security

- **No one can call this project:** it opens no port and has no route. Every call goes out (the job sources,
  Groq, Resend, Evolution, Telegram), so the real entry points are the API keys in Railway Variables. See [ADR 0009](docs/adr/0009-sem-porta-de-entrada-e-watchdog-no-lugar-de-health.md).
- **Health:** a watchdog thread exits with code 1 when the loop stops for 2 h (30 min poll), and Railway's
  On Failure restart policy brings it back. No `/health` endpoint: Railway checks it only at deploy time.

- **Secrets come only from the environment.** `.env` is git-ignored, and `.env.example` holds names only.
- **Keys travel only in headers**, never in URLs, except the Telegram token, which the Bot API takes in
  the URL. The httpx logger is set to WARNING, so request URLs are not logged, and errors that echo the
  token have it masked (`<bot-token>`).
- **Logs never contain headers or bodies.** Email addresses and phone numbers are masked
  (`m***@example.com`, `5511*****9999`).
- **Job data is untrusted.** Each job is validated by a schema with bounded lengths, the text is
  HTML-escaped in emails, and links are rebuilt from the id (Gupy: plus the validated career subdomain).
- **Known limits of the extra sources:** the same job posted on two sources arrives twice (no dedupe by title
  and company, on purpose). Remotar's jobs reposted from Gupy are skipped. Himalayas job pages sit behind a
  Cloudflare check, so they open in a browser but not in scripts. Workable sorts by relevance, so only the last
  day's page 1 is read. More sources mean more AI scores per cycle on the AI quota.
- **The state file keeps only job ids and dates.** No titles, companies or recruiters. The daily report's file keeps
  the title, company, score and reason of the jobs sent until the report goes out, and log lines, already masked.
- **Secret scanning:** gitleaks runs in CI (`.github/workflows/ci.yml`) and as a pre-commit hook
  (`pip install pre-commit && pre-commit install`).
- **No inbound HTTP**, so CORS, cookies and Bearer auth do not apply. If an endpoint is ever added,
  [ADR 0009](docs/adr/0009-sem-porta-de-entrada-e-watchdog-no-lugar-de-health.md) lists the pattern to copy for each.

## Commands

| Command | What it does |
|---|---|
| `make install` | Create `.venv` and install exactly what `uv.lock` holds |
| `make run` | Run the worker |
| `make check` | ruff + mypy (strict) + pytest |
| `make format` | ruff format |
| `make audit` | Known vulnerabilities in the locked packages |
| `make lock` | Update `uv.lock` after editing `pyproject.toml` |
| `make upgrade` | Bring every package to its newest accepted version |
