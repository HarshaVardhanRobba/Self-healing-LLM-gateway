# The connected projects

This repo is one of four projects: one retrieves, one researches, one keeps model calls running, and one measures
answer quality.

[← Back to README](../README.md)

```
                       ┌─────────────────────────────────────┐
                       │   Self-Healing LLM Gateway          │
                       │   (this repo)                       │
                       │   NVIDIA NIM · OpenAI · Gemini      │
                       └──────────▲───────────────▲──────────┘
                     model calls  │               │  chat calls
                                  │               │
 ┌────────────────────────────────┴──┐   POST   ┌─┴─────────────────────────────┐
 │ Multi-Agent Research Assistant    │  /ask    │ Graph RAG                     │
 │ live web research, cited reports  ├─────────►│ arXiv papers in Neo4j +       │
 │                                   │ optional │ pgvector, cited answers       │
 └───────────────────────────────────┘          └──────────────┬────────────────┘
                                                               │ exported answers
                                                               ▼
                                                ┌───────────────────────────────┐
                                                │ LLM-as-judge (in progress)    │
                                                │ calls its judge model         │
                                                │ directly, not via the gateway │
                                                └───────────────────────────────┘
```

| Project | Job | State | Repo |
|---|---|---|---|
| **Self-Healing LLM Gateway** | Keeps model calls running through outages and attributes their cost | working | this repo |
| **Graph RAG** | Answers questions about arXiv papers with a knowledge graph plus vector search | working | [Graph-Rag](https://github.com/HarshaVardhanRobba/Graph-Rag) |
| **Multi-Agent Research Assistant** | Researches a question on the live web and returns a cited report | working | [Multi-agent-research-assistance](https://github.com/HarshaVardhanRobba/Multi-agent-research-assistance) |
| **LLM-as-judge** | Scores answers against a rubric, to be calibrated against human labels | in progress | [LLM-as-judge](https://github.com/HarshaVardhanRobba/LLM-as-judge) |

## How the clients use the gateway

| Client | Traffic | Request class | `X-Feature` |
|---|---|---|---|
| Research Assistant: planner, writer | interactive | `smart` | `planner`, `writer` |
| Research Assistant: researcher, supervisor | interactive | `fast` | `researcher`, `supervisor` |
| Graph RAG: entity extraction | deferrable (`/v1/jobs`) | `bulk` | `kg-extraction` |
| Graph RAG: entity-resolution judge | interactive | configurable (`RESOLVE_JUDGE_CLASS`) | `entity-resolution` |
| Graph RAG: query router, chit-chat | interactive | `fast` | `query-router`, `chitchat` |
| Graph RAG: graph query planner | interactive | `fast` | `graph-plan` |
| Graph RAG: answer generation | interactive | `smart` | `answer` |

Each client points its base URL at the gateway (`http://gateway:8000/v1` over the shared `llm-net` Docker network)
and sends its own tenant key. Clients name a request class instead of a model, and send `X-Feature` and `X-Run-Id`,
so spend is attributed per agent and per run.

- **Graph RAG** sends extraction as gateway jobs with one `Idempotency-Key` per chunk. Its embeddings still go to
  OpenAI directly.
- **Research Assistant** reads its run's spend back from `GET /v1/usage/{run_id}` to enforce its dollar budget. It can
  also ask Graph RAG (`POST /ask`) as a second evidence source.

## LLM-as-judge

It scores Graph RAG answers against a written rubric, with a Postgres database for calibrating the judge against
human labels. It chooses its model with `JUDGE_MODEL` and calls the provider through LiteLLM directly, so it does not
go through this gateway today.

## Measured together

Both runs were measured when Groq was the gateway's first-choice provider; details in
[RESULTS.md](RESULTS.md#end-to-end-with-the-real-projects).

| Run | Outcome |
|---|---|
| Research run with the first provider broken mid-run | completed in 48 s, 28 of 29 calls served by OpenAI |
| Graph RAG ingest with every provider broken for 90 s | completed after recovery, 0 duplicate nodes |
