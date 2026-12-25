# invoice-extract-api

> **Upload an invoice or receipt, get back validated JSON — OCR + LLM extraction behind an async FastAPI service.**

[![CI](https://github.com/Sajin-Saj/invoice-extract-api/actions/workflows/ci.yml/badge.svg)](https://github.com/Sajin-Saj/invoice-extract-api/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](Dockerfile)

A production-style document extraction backend: files go to S3-compatible object storage, a Celery worker
OCRs the document with Tesseract, asks an LLM for JSON matching a Pydantic schema, then runs deterministic
checks (totals add up, dates parse, line amounts match, OCR and field confidence). Anything suspicious is
marked `needs_review` with the exact fields flagged — the model never gets the last word.

![Swagger UI](docs/swagger.png)

![Architecture](docs/architecture.svg)

---

## What it does

1. **`POST /api/v1/invoices`** validates the file by magic bytes + size, stores it in S3, creates a queued job and
   returns `202 Accepted` with a job ID. Uploads are rate-limited per user in Redis.
2. A **Celery worker** downloads the file, renders PDF pages (PDFium) or opens the image, preprocesses it
   (grayscale, autocontrast, upscale, adaptive threshold) and runs **Tesseract** (`eng+kor`) for text plus
   word-level confidence.
3. The OCR text goes to an **OpenAI-compatible LLM** in JSON mode; the response is validated against the
   `ExtractedInvoice` Pydantic model (a repair turn is attempted once if validation fails).
4. **Deterministic checks** run on the structured result. Failures flag specific fields and set the status to
   `needs_review`.
5. A human can correct fields via **`POST /api/v1/invoices/{id}/review`**. Every invoice is scoped to its owner
   (`404` for other users). `LLM_PROVIDER=mock` swaps the LLM for a deterministic regex extractor for tests/CI.

### Validation checks

| Check | What fails it | Flagged field |
|---|---|---|
| required fields | missing vendor, date or total | `vendor_name`, `invoice_date`, `total` |
| date parse | date not in ~15 supported formats | `invoice_date` |
| line-item presence | empty `line_items` | `line_items` |
| line-item math | `quantity × unit_price ≠ amount` (±0.05) | `line_items[i].amount` |
| subtotal | sum of line amounts ≠ subtotal | `subtotal` |
| total adds up | `subtotal + tax − discount ≠ total` (or items sum when subtotal absent) | `total` |
| OCR confidence | mean word confidence < `OCR_MIN_CONFIDENCE` (65) | `ocr` |
| field confidence | model's own confidence for a field < 0.70 | that field |

---

## Tech stack and why

| Layer | Technology | Why it is here |
|---|---|---|
| API | **FastAPI**, Uvicorn, **Pydantic v2** | Async multipart upload, dependency injection, automatic OpenAPI docs at `/docs`; Pydantic models both validate the LLM output and document the contract |
| Auth | **PyJWT** (HS256), **pwdlib[argon2]** | Stateless bearer tokens; Argon2id is the current password-hashing recommendation (not plain bcrypt) |
| Queue | **Celery 5** + Redis broker/backend | OCR + LLM calls take seconds; an HTTP request should not hold a connection. `acks_late` + retries with backoff |
| Cache / limits | **Redis 7** | Celery broker/result backend and fixed-window rate limiting (`INCR` + `EXPIRE`) |
| Database | **PostgreSQL 16**, **SQLAlchemy 2**, **Alembic**, psycopg 3 | Relational job state; explicit migrations instead of `create_all` in production |
| Object storage | **boto3** + **Amazon S3** (s3mock locally) | Uploaded documents are blobs, not database rows; presigned URLs for downloads; IAM task role on AWS |
| OCR | **Tesseract** via pytesseract, **Pillow**, **NumPy**, **pypdfium2** | Free, offline OCR with word confidence; PDFium renders PDFs without system Poppler |
| Extraction | Any **OpenAI-compatible chat API** (Groq, OpenAI, vLLM, Ollama) over httpx | JSON mode + Pydantic validation + one repair retry |
| Tests | **pytest**, FastAPI TestClient, fake Redis | 39 fast, self-contained tests (SQLite + local storage + eager Celery + mock LLM) |
| Delivery | **Docker** multi-stage, **Docker Compose**, GitHub Actions, **Terraform** (AWS) | One command local stack; CI on every push; budget-first AWS deployment |

---

## Quickstart — one command

Requirements: Docker Desktop with Compose, and an LLM API key (defaults target **Groq**; see `.env.example` for OpenAI).

```bash
cp .env.example .env          # PowerShell: Copy-Item .env.example .env
# edit .env: set LLM_API_KEY (and JWT_SECRET). Everything else has sensible local defaults.

docker compose up --build -d  # API :8010, Postgres :5433, Redis :6381, S3 mock :9000
curl http://localhost:8010/healthz
```

- Swagger UI: <http://localhost:8010/docs>
- Health: <http://localhost:8010/healthz> → `{"status":"ok","database":true,"redis":true,"storage":true,...}`
- Optional offline mode (no API key): set `LLM_PROVIDER=mock` in `.env` → deterministic regex extractor.

> **Windows note:** running the evaluation scripts outside Docker needs Tesseract installed
> (`winget install UB-Mannheim.TesseractOCR`) plus Korean trained data (`kor.traineddata` in the folder set by
> `TESSDATA_PREFIX`). Inside Docker all of this is installed in the image.

### Try the API

```bash
# 1. Register + log in (OAuth2 password form)
curl -X POST http://localhost:8010/api/v1/auth/register -H "Content-Type: application/json" \
  -d '{"email":"me@example.com","password":"supersecret123"}'
TOKEN=$(curl -s -X POST http://localhost:8010/api/v1/auth/token \
  -d 'username=me@example.com&password=supersecret123' | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

# 2. Upload a receipt -> 202 Accepted {id, status:"queued", status_url}
curl -X POST http://localhost:8010/api/v1/invoices -H "Authorization: Bearer $TOKEN" \
  -F "file=@data/synthetic/invoice_0000.pdf"

# 3. Poll the job
curl http://localhost:8010/api/v1/invoices/<id> -H "Authorization: Bearer $TOKEN"

# 4. Correct fields after human review
curl -X POST http://localhost:8010/api/v1/invoices/<id>/review -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"extraction":{...corrected JSON...},"note":"fixed vendor name"}'

# 5. Download the original (redirects to a short-lived presigned S3 URL)
curl -L http://localhost:8010/api/v1/invoices/<id>/file -H "Authorization: Bearer $TOKEN" -o original.pdf
```

Generated sample PDFs for a quick upload: `python -m scripts.make_synthetic --count 5 --out data/synthetic`.

---

## Results (measured 2026-12-25)

Raw per-receipt results are in [`docs/results/`](docs/results). Everything below was produced by `scripts/evaluate.py`
using the same `process_document` pipeline as the worker.

| Benchmark | Receipts | Extractor | Schema valid | Field accuracy | Total acc. | Item count | Price F1 | Desc. F1 | Flagged for review | Latency (mean) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Synthetic clean invoices (PDF) | 100 | offline regex (mock) | 100% | **98.9%** | 100% | 94.0% | 0.968 | 0.966 | 8% | 1.04 s |
| CORD real receipts (JPEG, photos, EN+KO) | 100 | offline regex (mock) | 100% | **6.8%** | 12.2% | 13.0% | 0.073 | 0.004 | 100% | 6.75 s |
| CORD real receipts (JPEG, photos, EN+KO) | 25 | LLM `openai/gpt-oss-20b` | 84% (21/25) | **26.6%**\* | 19.0% | 28.6% | 0.188 | 0.283 | 100% | 11.1 s |

\* Field accuracy on the 21 receipts that completed; 4 calls failed with Groq free-tier token-per-minute `429`s
(no retry budget left in that run). End-to-end completion was 84%. A first run with `qwen/qwen3.8-27b` hit the
same free-tier TPM ceiling (21/25 completed, 35.6% field accuracy on completed receipts).

**What this honestly means**

- On clean, printed, digital-born invoices the pipeline is effectively solved (98.9% field accuracy offline; a
  3-invoice LLM spot check was 100%).
- CORD is a hard benchmark: tilted smartphone photos of Korean receipts, small print, and a Tesseract `eng+kor`
  model that reads only part of the text. OCR confidence averaged **38.6/100** on CORD vs **93.2/100** on the
  synthetic PDFs.
- The safety net works: **100%** of CORD receipts were flagged `needs_review` (vs 8% on clean invoices), so a
  bad photo never silently becomes trusted data. Validation also caught the real error on CORD receipt 0: the
  extracted total (45,500 KRW) matched ground truth, but one line item was missing, so the total failed the
  arithmetic check and was flagged.
- Next improvements, in order: a stronger OCR model for Korean receipts (PaddleOCR/EasyOCR or a vision LLM), then
  an image-quality gate before spending an LLM call, then a paid API tier for concurrency. The LLM alone is not
  the bottleneck — OCR is.

Test suite: **39 passed** (`pytest -q`, ~6-8 s, no network, no Docker required).

---

## Tests and CI

```bash
pip install -r requirements-dev.txt
pytest -q
```

Tests run against SQLite + local storage + fake Redis + eager Celery + `LLM_PROVIDER=mock`, so they need no
external services (Tesseract is the only system binary). `.github/workflows/ci.yml` installs Tesseract with
Korean data, runs pytest, then runs an offline 20-invoice smoke evaluation. If a repository secret
`LLM_API_KEY` is configured it also runs a 30-invoice online evaluation.

---

## Project structure

```text
invoice-extract-api/
├── app/
│   ├── main.py            # FastAPI routes: auth, upload, status, file, review, health
│   ├── config.py          # pydantic-settings (.env)
│   ├── database.py        # SQLAlchemy engine/session
│   ├── models.py          # User, Invoice
│   ├── schemas.py         # Pydantic API + extraction schemas (coercion, currency normalisation)
│   ├── security.py        # Argon2 password hashing, JWT
│   ├── rate_limit.py      # Redis fixed-window limiter (fail-open)
│   ├── storage.py         # S3 / local storage abstraction
│   ├── ocr.py             # preprocessing + Tesseract + PDF rendering
│   ├── llm.py             # OpenAI-compatible JSON client with retries/Retry-After
│   ├── extraction.py      # prompt, LLM repair loop, deterministic mock extractor
│   ├── validation.py      # arithmetic/date/confidence checks
│   ├── service.py         # shared pipeline (worker, eval script)
│   └── celery_app.py      # Celery app + task with retries
├── alembic/               # migration 0001_initial (+ env.py)
├── scripts/
│   ├── fetch_cord.py      # download CORD validation receipts (HF datasets-server)
│   ├── make_synthetic.py  # generate synthetic invoice PDFs + manifest
│   └── evaluate.py        # scoring harness (CORD / synthetic, LLM or offline)
├── tests/                 # 39 unit + API integration tests
├── docs/                  # architecture.svg, swagger.png, results/*.json
├── infra/terraform/       # AWS: budget alert, VPC, S3, ECR, RDS, ElastiCache, ECS Fargate, ALB
├── Dockerfile             # multi-stage, non-root, Tesseract eng+kor
├── docker-compose.yml     # postgres, redis, s3mock, api, worker
└── .github/workflows/ci.yml
```

### API summary

| Method | Path | Description |
|---|---|---|
| GET | `/healthz` | DB, Redis, storage readiness |
| POST | `/api/v1/auth/register` | Create account (email + password ≥ 8 chars) |
| POST | `/api/v1/auth/token` | OAuth2 password form → JWT |
| GET | `/api/v1/auth/me` | Current user |
| POST | `/api/v1/invoices` | Multipart upload → `202` + job ID (rate-limited) |
| GET | `/api/v1/invoices` | Own invoices (`limit`, `offset`, `status`) |
| GET | `/api/v1/invoices/{id}` | Status + OCR confidence + extraction + validation |
| GET | `/api/v1/invoices/{id}/file` | Original file (presigned redirect or local stream) |
| POST | `/api/v1/invoices/{id}/review` | Store corrected extraction, mark `reviewed` |

Invoice states: `queued → processing → completed | needs_review | failed`, and `reviewed` after human review.

---

## AWS deployment (Terraform)

`infra/terraform/` contains a complete, **`terraform validate`-passing** stack: AWS Budget alert first
(80% actual / 100% forecasted), VPC with public+private subnets, private encrypted S3 bucket, ECR, RDS
PostgreSQL 16, ElastiCache Redis, ECS Fargate API service behind an ALB, and a Celery worker service with
CloudWatch logs. See [`infra/terraform/README.md`](infra/terraform/README.md).

```bash
cd infra/terraform
terraform init
terraform apply -target=aws_budgets_budget.monthly   # budget alert first
terraform apply -var="alert_email=you@example.com" -var="llm_api_key=..."
terraform output -raw docker_push_commands | bash
terraform apply -var="image_tag=<sha>"
```

No AWS account was available during this build, so `apply` was not run — the config is validated, not
deployed. For production add HTTPS, Secrets Manager, Multi-AZ RDS and remote state (noted in the README).

---

## Design choices, trade-offs and limits

- **Async job instead of synchronous extraction:** an OCR + LLM request takes ~2–10 s; a queue gives
  retries, backpressure and a stable API. Trade-off: clients poll (webhooks would be the next step).
- **Two-layer extraction (LLM + deterministic checks):** the LLM handles layout variety; arithmetic can be
  checked exactly in code. Flagging beats auto-correcting because silent fixes are harder to audit.
- **Retry budgets:** transient LLM/storage errors retry with exponential backoff (3 Celery retries) and the
  OpenAI client honours `Retry-After`. Non-retryable errors (bad file, schema failure after repair) fail fast.
- **Ownership checks return 404, not 403**, so invoice IDs cannot be probed across accounts.
- **Upload validation trusts bytes, not extensions:** MIME sniffing (PDF/PNG/JPEG/TIFF/WebP) plus a mismatch check.
- **Rate limiting fails open:** if Redis is down, requests are allowed (availability over strictness); the limiter is
  not a billing control.
- **Known limits:** synchronous SQLAlchemy in the API (fine at this scale, threadpool-bound); no dedupe on
  `sha256` yet (column is stored for it); no antivirus scanning; no refresh tokens/revocation; free-tier LLM
  rate limits make large evaluations slow; OCR preprocessing is tuned for receipts, not dense tables.

---

## Data attribution and licence

- **CORD** (Consolidated Receipt Dataset) by Park et al., Clova AI Research, NAVER Corp. —
  <https://github.com/clovaai/cord> — licensed **CC BY 4.0**. Only downloaded by `scripts/fetch_cord.py`; images
  are not committed. Downloaded from <https://huggingface.co/datasets/naver-clova-ix/cord-v2> (validation split, 100 receipts).
- Synthetic invoices are generated by `scripts/make_synthetic.py`; no real customer data is used.

Code licensed under the **MIT License** — see [LICENSE](LICENSE).
