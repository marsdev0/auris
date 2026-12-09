# auris

**English** | [简体中文](README.zh-CN.md)

**auris** (Latin for "ear") is an open-source speech-to-text workbench that turns audio into searchable, shareable text — and goes one step further: **turning foreign-language videos into Chinese-dubbed ones**. From multi-source ingestion — file uploads, direct links, Bilibili videos, Xiaoyuzhou podcasts — through pluggable ASR engines, LLM batch translation, TTS synthesis, and audio-visual duration alignment, all the way to in-app notification delivery, it provides end-to-end pipelines.

## Key Features

- 🎙️ **Pluggable ASR engines** — Built-in Whisper, Qwen3-ASR, and streaming audio providers, with intelligent VAD segmentation, sentence-level timestamps, for both short and long audio
- 🌐 **Video Chinese dubbing (P12)** — Paste a Bilibili video link: automatic download → transcription → LLM batch translation → TTS synthesis → **audio-visual duration alignment** (three-tier escalation: length-constrained translation / re-splitting / chunk-level time-stretching) → muxing, producing a Chinese-dubbed mp4 + srt subtitles; **stage-level checkpoints with crash-safe resume (verified with kill -9)**
- 🔗 **Multi-source ingestion** — Synchronous transcription for file uploads; asynchronous tasks for URLs, with automatic fetching of Bilibili videos, Xiaoyuzhou podcasts, and direct audio/video links
- ⚡ **Streaming transcription** — Real-time recognition over WebSocket, results as you speak
- 🧠 **Engine-side LLM client** — Batch translation (grouping + numbered alignment + graceful degradation chain), call-level retries with deterministic-error discrimination, json_mode compatibility fallback
- 🧱 **Microservice backend** — Spring Boot 3: gateway (routing), user (JWT auth), ai (transcription & dubbing orchestration, idempotency, presigned-url artifact delivery), push (notification delivery)
- 📦 **Object storage + presigned urls (P12-D8)** — Dubbing artifacts live on RustFS (S3-compatible); the backend issues short-lived signed urls and the browser streams directly with native Range — playback survives engine restarts, bandwidth drops from three hops to one
- 📨 **Event-driven notifications** — Two-level Kafka topic architecture, delivered via in-app / email / Feishu channels, with two-level idempotency, DB-driven retries, and a DLQ
- 🖥️ **Modern web frontend** — Vue 3 + TypeScript + Tailwind CSS for transcription, dubbing task board (dual-form progress / playback / subtitle download), history, notifications, and profile

## Architecture at a Glance

| Module | Stack | Responsibility |
|---|---|---|
| `engine/` | Python · FastAPI | AI engine: ASR (sync / async / streaming), VAD segmentation, long-audio segmented pipeline, multi-source fetching, LLM client, TTS (edge-tts), dubbing pipeline (6/8 stages, checkpoint resume, duration alignment, ffmpeg muxing) |
| `server/` | Java · Spring Boot 3 | Business microservices: gateway routing (Nacos dynamic config), user auth, ai transcription/dubbing orchestration (task table, idempotency, two-level polling, asset proxy), push notifications, shared common library |
| `frontend/` | Vue 3 · TypeScript · Tailwind CSS | Web app: transcription workbench, dubbing task board (audio/video dual-form), real-time recognition, history, in-app notifications, model config (BYOK) |
| Infrastructure | MySQL · Redis · Kafka · Nacos · RustFS | Persistence (authoritative task state), caching/rate-limiting, event streaming, service registry & config, S3-compatible artifact storage |

## Milestones

| Phase | Scope | Status |
|---|---|---|
| P1 | Transcription proxy (engine ↔ server) | ✅ |
| P2 | User authentication (register / login / JWT) | ✅ |
| P3 | Record persistence and history | ✅ |
| P4 | URL transcription entry (Bilibili / Xiaoyuzhou / direct links) | ✅ |
| P5 | Notifications (Kafka event-driven, multi-channel delivery) | ✅ |
| P6 | Observability & intelligent diagnostics | 🚧 |
| P8 | Scheduling gate (PriorityGate: priority/reserve/aging, empirically calibrated) | ✅ |
| P10 | Load testing & capacity validation (ASR concurrency calibration) | ✅ |
| P12 | Video Chinese dubbing domain (TTS → narration → translation → video alignment & muxing → Java thin layer + frontend, six-station delivery) | ✅ |
| P12-D8 | Object storage + presigned-url artifact delivery (RustFS; browser direct-streaming, artifacts survive engine restarts) | ✅ |

Roadmap: P7 summarization domain, P9 quotas & multi-tenancy, P11 cloud productionization, bilingual subtitles, completion-event push. Design docs in [docs/design](docs/design/README.md).

## Quick Start

Prerequisites: Docker (OrbStack / Docker Desktop), JDK 21, Node.js 18+, Python 3.12+ with [uv](https://docs.astral.sh/uv/).

```bash
# 1. Env: copy the template and fill in your LLM key
#    (the only paid dependency — dubbing translation; ASR/TTS run locally and free)
cp .env.example .env       # then edit LLM_BASE_URL / LLM_API_KEY / LLM_MODEL

# 2. Infrastructure: MySQL / Redis / Kafka / Nacos / RustFS (S3-compatible object storage)
make infra-up

# 3. Services
make run-engine                                            # :18000 AI engine
make run-gateway & make run-ai & make run-user             # :8080/:8081/:8082
make run-frontend                                          # :5173 web

# 4. Open http://localhost:5173 — register, paste a Bilibili video link, submit a dubbing task
```

> **Tracing**: the engine reports one Langfuse trace per dubbing task (stage timeline, LLM token usage, per-segment ASR, alignment scores), keyed by `task_id`. Set `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` / `LANGFUSE_BASE_URL` (self-hosted) in `.env` — see `.env.example`. Only text and metadata leave the process (no API keys, media bytes or source URLs). Engine tests: `make test-engine`.

> Using an AI coding agent (pi / Claude Code / etc.)? The repo ships an `.agents/skills/auris-dev` orchestration skill — just tell your agent "start auris" to bring up the full stack (with health checks and failure handling).

## Multi-instance Dubbing Engine

The dubbing engine is a stateless worker; `ai-service` is the control plane (MySQL tables `dubbing_task` / `engine_instance`). An engine registers itself at startup (`CONTROL_BASE_URL`) and sends an instance heartbeat every 30 s. Tasks go to the control plane only: it claims the row, dispatches to the engine with the most free slots, and tracks the task with a 90 s lease that the engine renews with a task heartbeat. If an engine dies, the lease lapses and the task is re-dispatched to another instance, which resumes from the append-only progress records in S3 (unit-level for the synthesis step).

```bash
# .env must point the engine at the control plane (ai-service)
CONTROL_BASE_URL=http://127.0.0.1:8081

# A second local instance: different port + scratch dir, nothing else changes
PORT=18010 DUB_DIR=data/dubbing-b make run-engine

# Who is alive, and how many slots are free
docker exec auris-mysql mysql -uroot -proot auris -e "SELECT id, slots_free, status, heartbeat_at FROM engine_instance"
```

Kill an engine mid-task and the task completes on another instance within ~100 s (`lease-ttl-s` + scan interval). Heartbeats prove the *process* is alive, not that a task is progressing, so every external call in the pipeline has a timeout (e.g. `DUB_TTS_TIMEOUT_S`).

## License

[MIT](LICENSE) © 2026 marsdev0
