# AditStudio (Katha Studio)

AditStudio is an asynchronous, multi-agent platform for generating multilingual audio dramas and stories in Hindi, Hinglish, and English. Given a premise, the system orchestrates an iterative LangGraph writing room in durable Celery workers, persists episodic lore in a `pgvector` Story Bible, synthesizes multi-character dialogue with parallel cached TTS, and masters broadcast-ready audio tracks with FFmpeg.

---

## Architecture

```mermaid
flowchart TD
    subgraph Client
        UI[React 18 SPA]
        SSE[SSE Event Stream]
    end

    subgraph API [FastAPI Backend]
        Auth[JWT Auth & Ownership]
        GenAPI[Generation & Jobs API]
        AudioAPI[Audio API]
        RAG[Story Bible API]
        EvalAPI[Evaluations & Calibration API]
    end

    subgraph Queue [Broker & Workers]
        RMQ[(RabbitMQ)]
        GenWorker[Celery Generation Worker]
        AudioWorker[Celery Audio Worker]
    end

    subgraph Workflow [LangGraph Pipeline]
        Planner[Planner Agent]
        Writer[Writer Agent]
        Critic[Critic Agent]
        Router{Passed or Max 2 Revisions?}
        Localizer[Localizer Agent]
        VoiceCaster[Voice Caster Agent]
        BibleUpdater[Bible Updater Agent]
    end

    subgraph Storage [Data, Cache & Observability]
        PG[(PostgreSQL + pgvector + Checkpoints)]
        Redis[(Redis Pub/Sub & Cache)]
        Disk[(WAV Disk Cache)]
        FFmpeg[FFmpeg Mastering]
        Langfuse[Langfuse Observability]
    end

    UI --> API
    SSE <--> Redis
    GenAPI -->|Outbox + Task ID| RMQ
    AudioAPI -->|Outbox + Task ID| RMQ
    RMQ -->|generation queue| GenWorker
    RMQ -->|audio queue| AudioWorker

    GenWorker --> Workflow
    GenWorker -->|Publish Events| Redis
    GenWorker -->|Trace Spans| Langfuse
    GenWorker <--> PG

    Planner --> Writer
    Writer --> Critic
    Critic --> Router
    Router -->|Rewrite failing scenes| Writer
    Router -->|Pass| Localizer
    Localizer --> VoiceCaster
    VoiceCaster --> BibleUpdater
    BibleUpdater --> PG

    AudioWorker --> Disk
    AudioWorker --> FFmpeg
    AudioWorker -->|Publish Events| Redis
    AudioWorker <--> PG
```

---

## Key Features

### Multi-Agent Story Generation (LangGraph)
- **Structured Pipeline**: `Planner -> Writer -> Critic -> Localizer -> Voice Caster -> Bible Updater` with strict Pydantic v2 schema enforcement and automated schema-repair retries (`generate_structured_with_guardrail`).
- **Bounded Scene-Targeted Self-Critique**: The Critic evaluates dramatic quality; if checks fail, the Writer rewrites only `failing_scenes`, capped at `MAX_REVISIONS = 2`.
- **Resumable Checkpointing**: Uses `AsyncPostgresSaver` keyed by `job_id` so retries and crash recoveries resume from the last completed node without polluting new episode runs.

### Durable Background Execution & Real-Time SSE
- **Celery + RabbitMQ**: Long-running story generation (`generation` queue) and TTS/FFmpeg mastering (`audio` queue) run asynchronously off the FastAPI event loop (`HTTP 202` + `GET /api/v1/jobs/{job_id}`).
- **Crash & Lease Recovery**: Uses PostgreSQL `BackgroundJob` records as the source of truth with transactional outbox dispatch (`dispatch_pending`), `worker_token` fencing, and heartbeat lease recovery (`recover_abandoned_jobs`).
- **Cross-Process SSE**: Workers publish node and TTS progress to Redis Pub/Sub (`episode:{episode_id}`), streamed to clients via FastAPI `StreamingResponse`.

### Multi-Voice Audio Mastering
- **Parallel Bounded TTS**: `AudioOrchestrationService` synthesizes dialogue lines concurrently (`asyncio.Semaphore(5)`) across Sarvam AI, ElevenLabs, or Mock providers.
- **Deterministic Cache & Format Normalization**: Caches 24kHz mono PCM WAV snippets by SHA-256 of `(text, voice_id, speed, pitch, emotion, provider_id, model_version)`, transcoding MP3 inputs (e.g., ElevenLabs) via FFmpeg and validating WAV headers on cache reads.
- **Broadcast Mastering**: Inserts inter-line (`250ms`) and scene (`800ms`) pauses and normalizes output loudness via FFmpeg (`loudnorm=I=-16:TP=-1.5:LRA=11`).

### Persistent Story Bible (Hybrid RAG)
- **pgvector + PostgreSQL FTS**: Combines HNSW cosine similarity (`Vector(768)`) and multilingual `tsvector` (`english` + `simple` GIN index) fused via Reciprocal Rank Fusion (`k = 60`) and domain continuity multipliers.
- **Production Embedding Guard**: Enforces `GeminiEmbeddingProvider` (`text-embedding-004`) in production/LIVE mode and blocks silent mock embedding fallback.

### Evaluation, Calibration & CI Gates
- **7-Dimension LLM-as-a-Judge (`v2.0.0`)**: Grades scripts across Narrative Coherence, Character Consistency, Dialogue Quality, Plot Continuity, Localization Quality, Instruction Adherence, and Safety with weighted composite scoring and `ESTIMATED` / `MOCK` / `UNKNOWN` cost classification.
- **Human Calibration Workflow**: Supports submitting human-labeled `reference_script` annotations (`POST /api/v1/evaluations/calibration/annotations`) and independent second-reviewer verification (`/verify`) persisted in PostgreSQL (`human_calibration_annotations`), computing Spearman's $\rho$, Quadratic Weighted Cohen's $\kappa$, and MAE. Synthetic fixtures are isolated from empirical calibration.
- **CI Quality & Cost Gate**: `backend/scripts/eval_gate.py` enforces absolute thresholds (pass rate, composite score, safety, max cost, and `UNKNOWN` cost rejection) plus `--baseline-file` / `--write-baseline` regression checks.
- **Langfuse Observability**: Instruments pipeline traces, node spans, latency, and token/cost metadata with `langfuse` v5 SDK and local in-memory fallback when keys are unset.

---

## Tech Stack

| Layer | Technologies |
| :--- | :--- |
| **Backend** | Python 3.11+, FastAPI, SQLAlchemy 2.0 (async), Alembic, Pydantic v2 |
| **Orchestration & Workers** | LangGraph 0.2+, LangChain Core, Celery 5, RabbitMQ 3.13 |
| **Database & Cache** | PostgreSQL 16 (`pgvector`, `AsyncPostgresSaver`), Redis 7 |
| **Audio Processing** | FFmpeg (`loudnorm`), Python `wave` / `asyncio.to_thread` |
| **Observability** | Langfuse v5 SDK, structured `TelemetryTracer` |
| **Frontend** | React 18, Vite, TypeScript, Tailwind CSS, Wavesurfer.js, Lucide Icons |
| **Providers** | Google Gemini, Groq, ElevenLabs, Sarvam AI, Mock providers |
| **DevOps** | Docker Compose (`dev` & `prod`), Nginx, GitHub Actions |

---

## Getting Started

### Prerequisites
- Docker and Docker Compose (recommended), or Python 3.11+ and Node.js 20+
- `ffmpeg` installed locally if running audio synthesis outside Docker

### Option 1: Docker Compose

```bash
cp .env.example .env
docker compose up -d --build
```

- **Frontend Studio:** `http://localhost:5173`
- **API Docs (Swagger):** `http://localhost:8000/docs`
- **Health Check:** `http://localhost:8000/health`

For production deployment with separate `generation-worker` and `audio-worker` containers, use `docker-compose.prod.yml` (see [Production Deployment Guide](docs/deployment.md)).

### Option 2: Local Development

#### Backend & Workers
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt
cp .env.example .env

# Run database migrations
cd backend && alembic upgrade head && cd ..

# Start FastAPI server
PYTHONPATH=backend uvicorn app.main:app --reload --port 8000

# (Optional) Start Celery workers when RabbitMQ & Redis are running
PYTHONPATH=backend celery -A app.workers.celery_app.celery_app worker --queues=generation --concurrency=2
PYTHONPATH=backend celery -A app.workers.celery_app.celery_app worker --queues=audio --concurrency=1
```

#### Frontend
```bash
cd frontend
npm install
npm run dev
```

---

## Testing & Evaluation Gate

```bash
# Run full backend test suite (SQLite in-memory; skips PostgreSQL-only tests unless PG DATABASE_URL is set)
DATABASE_URL=sqlite+aiosqlite:///:memory: PYTHONPATH=backend ./.venv/bin/pytest backend/tests/ -q

# Run evaluation, calibration, and baseline regression tests
DATABASE_URL=sqlite+aiosqlite:///:memory: PYTHONPATH=backend ./.venv/bin/pytest \
  backend/tests/test_evaluation.py backend/tests/test_eval_gate_baseline.py backend/tests/test_eval_regression_suite.py -v

# Run 4-scenario CI gate regression demonstration (mock/fixture mode)
PYTHONPATH=backend ./.venv/bin/python backend/scripts/demo_regression_gate.py

# Run CI evaluation gate
PYTHONPATH=backend ./.venv/bin/python backend/scripts/eval_gate.py --samples 5

# Build frontend (TypeScript check + Vite bundle)
npm --prefix frontend run build
```

---

## Project Structure

```text
.
├── .github/workflows/          # CI (ci.yml) and quality/cost gate (eval_gate.yml)
├── backend/
│   ├── alembic/                # Database migrations (001–011)
│   ├── app/
│   │   ├── agents/             # LangGraph nodes (planner, writer, critic, localizer, voice_caster, bible_updater)
│   │   ├── api/v1/             # FastAPI routers (auth, series, episodes, generation, audio, story_bible, evaluations, jobs)
│   │   ├── core/               # Config, async DB, Redis SSE EventHub, sanitizer, security, Langfuse telemetry
│   │   ├── eval/               # Golden benchmark dataset (35 cases) & calibration utilities
│   │   ├── models/             # SQLAlchemy models (User, Series, Episode, StoryBibleEntry, EvaluationRun, BackgroundJob, HumanCalibrationAnnotation)
│   │   ├── providers/          # LLM (Gemini, Groq, Mock), Embedding (Gemini, Mock), TTS (Sarvam, ElevenLabs, Mock)
│   │   ├── schemas/            # Strict Pydantic v2 schemas
│   │   ├── services/           # Audio orchestrator/cache/assembler, evaluator, experiments, job service, Story Bible
│   │   ├── workers/            # Celery app, generation_tasks, audio_tasks
│   │   └── main.py             # FastAPI application entrypoint
│   ├── scripts/
│   │   ├── eval_gate.py        # CI quality & cost gate with baseline comparison
│   │   └── demo_regression_gate.py # 4-scenario regression demonstration
│   ├── tests/                  # Pytest unit & integration suite
│   ├── Dockerfile
│   ├── pyproject.toml
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── context/            # Auth context
│   │   ├── pages/              # Login, Register, SeriesList, SeriesDetail, CreateSeries, EpisodeStudio, EvaluationDashboard
│   │   ├── services/           # Typed API client
│   │   ├── types/              # TypeScript interfaces
│   │   └── App.tsx
│   ├── Dockerfile
│   └── nginx.conf
├── docs/                       # Technical documentation
├── docker-compose.yml          # Development stack (Postgres/pgvector, Redis, RabbitMQ, API, Workers, Frontend)
├── docker-compose.prod.yml     # Production stack
├── AGENTS.md                   # Engineering standards
├── Makefile                    # Developer shortcuts
└── README.md
```

---

## Documentation

- [System Architecture](docs/architecture.md)
- [API Reference](docs/api-reference.md)
- [Evaluation & Calibration Report](docs/eval-report.md)
- [Engineering Decisions (ADRs)](docs/engineering-decisions.md)
- [Production Deployment Guide](docs/deployment.md)
- [Limitations & Roadmap](docs/limitations.md)
- [Engineering Guidelines](AGENTS.md)

---

## License

This project is licensed under the MIT License.
