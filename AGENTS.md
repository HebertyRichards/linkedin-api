# AGENTS.md — `linkedin-api`

Guide for AI agents (and humans) working in this repository. **These rules take precedence over any
default behavior.** Goal: small changes in the style of the existing code, without overengineering.

A single-process asyncio **worker**: it polls the public job searches of LinkedIn, Gupy, Remotar, Himalayas,
Workable, Sólides and InfoJobs (all at once, every cycle), scores the new jobs
(any kind of application; it never applies) and alerts by email (Resend), WhatsApp (Evolution API) or Telegram
(Bot API). No HTTP server and no database. What is in and out of scope: [SCOPE.md](SCOPE.md). Business rules,
each with its reason and the file that enforces it: [CONTEXT.md](CONTEXT.md). Hard-to-reverse decisions and
their trade-offs: [docs/adr/](docs/adr/).

## Non-negotiable principles

1. **No `Any`.** `mypy` runs in `strict` mode. If a type is hard, model it.
2. **Everything async.** Network calls go through the shared `httpx.AsyncClient`; file writes go through
   `asyncio.to_thread`. No `requests`, no `time.sleep`.
3. **Single event loop, no locks.** Breakers, the seen-set and the WhatsApp hourly cap live in memory. There
   is no `await` between reading and writing that state. One replica only.
4. **Never log secrets or personal data.** No headers, bodies or URLs with keys. Mask email and phone with
   `app/utils/mask.py`; pass any provider error text through `redact()`. The resume's `contato` block never
   goes to an LLM, and test fixtures use made-up people only.
5. **Keys only in headers**, never in a URL or query string.
6. **Source data is untrusted.** It crosses `schemas/job.py` before anything else. Links are rebuilt from the
   id, never copied. The one exception is Gupy's career subdomain, taken from the page only after it is
   validated as a single DNS label under `gupy.io`.
7. **Never log in to LinkedIn and never send cookies.** No browser automation, no applying for jobs. The shared client
   comes from `build_http_client()` (`app/utils/http_client.py`), which keeps no cookie: never create another one.
8. **WhatsApp sends only to `WHATSAPP_TO`, Telegram only to `TELEGRAM_CHAT_ID`.** Nothing reads contacts,
   bot updates or replies to messages. The Telegram token sits in the request URL: never log a URL or `str()`
   of an httpx error.
9. **No dead code, no duplication.** Look for an existing helper before writing a new one.
10. **No overengineering.** Implement what was asked.

## Layout

```
app/
  main.py                  # boot, signal handling, wiring: only calls the builders below, no rule lives here
  config/                  # settings (env validation), logging
  errors.py                # the error catalogue (ADR 0018): one class, AppError, and the ids (`service.kind`) each
                           # channel, source, the AI (`llm`) and IBGE (`ibge`) may raise
  schemas/job.py           # Job, JobDetails, Assessment: the boundary for source and LLM data
  schemas/resume.py        # resume YAML without the contact block (the only part an LLM sees); Profile = resume + contact
  sources/                 # JobSource protocol + DetailsCache + linkedin_guest (public search page) +
                           # gupy_portal (__NEXT_DATA__ JSON of portal.gupy.io) + remotar, himalayas,
                           # workable (public JSON) + solides (its public MCP server, plain JSON-RPC) +
                           # infojobs (public search page and job page); the enabled ones read
                           # on every cycle, at the same time; factory (build_sources)
  channels/                # Notifier protocol + email (Resend) + whatsapp (Evolution) + telegram (Bot API) +
                           # factory (build_channels)
  services/                # watcher (the cycle), dispatcher (primary -> fallback), messages (text),
                           # workplace (which places go out, BR-001), cities (its cities checked with IBGE at boot),
                           # profile (reads and checks the resume at boot), ai (builds assessor + tailor),
                           # llm (chat client, one breaker per model), assessor (job score),
                           # tailor (resume for jobs scored 50+), resume_pdf (fpdf2 render),
                           # form_text (the same resume as text for the typed fields of Gupy, Sólides and InfoJobs, one
                           # `FORMS` entry each; also for a LinkedIn job that applies on Gupy, found by
                           # GupyPortalSource.find_same),
                           # daily_report (optional, ADMIN_EMAIL_TO: its own task) + report_pdf
  state/seen_store.py      # seen job keys + baselines; memory or STATE_FILE
  state/daily_stats.py     # counts of each day for the daily report, and the log handler that counts failures
  templates/               # the look, one file each (ADR 0015): job_alert.html (email, Telegram, text) and
                           # daily_report_pdf.html; services hand them the texts ready, never HTML
  utils/                   # templates (render), http_client (the shared client, no cookies), circuit_breaker, retry,
                           # mask, watchdog (exit 1 on a stalled loop),
                           # search_query (NOT terms and OR alternatives of a search), html_text,
                           # place (JOB_LOCATION against a job's city and state), local_time (Brasilia time)
tests/
```

**Rules per layer:**
- **A source** returns `list[Job]` or raises an `AppError` of its own, from `CATALOG` (`errors.py`), made with the
  helpers of `sources/base.py`. It owns its own breaker. `AppError.blocked` stops its read.
- **A channel** returns when the provider accepted the message. Otherwise it raises an `AppError` of its own,
  from `CATALOG` (`errors.py`); a status becomes a kind only in `from_status`. It owns its own breaker and
  retries.
- **Who catches an `AppError`** handles only the services and kinds it knows and passes the others on.
- **The AI** (`llm.py`) gives None when no model could answer now, with the cause in `failure`, and raises only
  `llm.unusable_reply`: a model answered, but not with the JSON asked.
- **The dispatcher** only orders the channels.
- **The watcher** only decides what is new and what is marked as seen. A job is marked **only after**
  a channel accepted it.
- **New source:** a class with the `JobSource` shape (`name`, `pages_need_requests`, `requests`, `fetch_recent`,
  `fetch_details`), added to `build_sources` (`sources/factory.py`); its name and id shape go in `Source`,
  `SOURCE_LABELS` and `_ID_SHAPES` (`schemas/job.py`), its errors in `CATALOG` (`errors.py`), and its on/off variable
  in `Settings` (`source_<name>` and `sources`, BR-025). A search that already brings the description (no OR/NOT)
  subclasses `TermSearchSource` (`sources/base.py`) and writes only `_fetch_term` and `_read`.
- **New channel:** a class with the `Notifier` shape, added to `build_channels`
  (`channels/factory.py`), and its errors in `CATALOG` (`errors.py`). Nothing else changes.
- **Any other new service:** its name in `Service` and its errors in `CATALOG` (`errors.py`), never an exception class
  of its own. A new kind says in `AppError.remedy` if the call is worth repeating.

## Docs

- A change to a business rule updates `CONTEXT.md` in the same change; a change of scope updates `SCOPE.md`.
- Read `docs/adr/` before changing something a record covers. A new hard-to-reverse decision with real
  alternatives gets a new ADR; an accepted one is never edited, only superseded.
- No dates, no change history and no names of people in these files: the repo is public and Git keeps the history.

## Mandatory validation

Before finishing any change, run `make check` (ruff, ruff format --check, mypy strict, pytest) and report
the real result.

## Conventions

- Comments in English, short, only where the code does not explain itself.
- User-facing message text (`services/messages.py`, `templates/`) is in Portuguese.
- Never read or commit `.env`. Use `.env.example` as the reference.
- Dependencies: edit `pyproject.toml`, then `make lock`, and commit `uv.lock` with it. Never edit the lock by hand.
