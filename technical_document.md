# Rano technical design and implementation plan

**Status** — Proposed architecture. The repository currently contains a caption crawler and a local corpus. The services, commands, schemas and endpoints below are implementation targets. No retrieval scores or latency measurements are available yet.

## 1. Scope and first release

Rano answers Persian technical questions about vehicles using evidence from automotive reviews. It must distinguish variants, preserve numerical claims and let readers inspect the source of each answer. The first release supports single-vehicle questions, two-vehicle comparisons and explicit responses when evidence is missing or ambiguous.

Build a Python modular monolith with two entry points, a FastAPI application and a background worker. PostgreSQL owns documents and publication state. Qdrant retrieves semantically similar passages. Elasticsearch retrieves lexical matches with BM25. The application combines ranked lists and reranks candidates before passing evidence to a replaceable language model.

**First milestone** — Given a Persian query, return ranked passages with source locations, per-engine ranks and fusion scores. Validate this endpoint before adding answer generation. This makes retrieval failures reproducible without involving an LLM.

## 2. System architecture

```mermaid
flowchart TD
    Files["corpus/ and caption metadata"] --> Ingest["Parse, normalize, segment and tag"]
    Ingest --> PG[("PostgreSQL")]
    PG --> Worker["Outbox worker"]
    Worker --> Embed["BGE-M3 encoder"]
    Embed --> Q[("Qdrant")]
    Worker --> ES[("Elasticsearch")]
    API["FastAPI"] --> Plan["Resolve vehicles and plan subqueries"]
    Plan --> Dense["Encode query and search"]
    Plan --> Lex["Build BM25 query"]
    Dense --> Q
    Lex --> ES
    Q --> Fusion["Weighted RRF per vehicle"]
    ES --> Fusion
    Fusion --> Rank["Rerank and balance evidence"]
    PG --> Rank
    Rank --> Context["Expand source spans and assign citations"]
    Context --> Answer["Generate and validate Persian answer"]
    Answer --> API
```

| Component | Responsibility | Failure behavior |
|---|---|---|
| PostgreSQL | Canonical text, provenance, versions, index jobs and active release | Fail closed if evidence or publication state cannot be verified |
| Qdrant | Dense vectors and filterable chunk metadata | Continue with BM25 and report degraded retrieval |
| Elasticsearch | Persian text, aliases, exact codes and BM25 ranking | Continue with dense search and report degraded retrieval |
| Reranker | Score query and passage pairs | Keep fused order on timeout and record the fallback |
| Generator | Produce cited Persian answers | Keep search available if generation fails |

The two search engines can scale independently. The operational cost is maintaining two projections of each chunk. Keep indexing asynchronous and make publication conditional on both projections being complete.

## 3. Corpus and evidence model

The inspected snapshot contains 1,373 text files. Two are crawler state files, leaving **1,371 candidate transcripts** and approximately **2.83 million whitespace-separated words** before quality checks. The crawler can fall back to English. Detect or record the language of each transcript.

### Source handling

1. Read UTF-8 with BOM support. Exclude `done.txt`, `no_fa_or_en_captions.txt`, legacy `no_captions.txt` and temporary files. Report unreadable, empty, duplicate and suspiciously short inputs separately.
2. Preserve the original text and a mapping from normalized spans to source lines. Use one-based inclusive line ranges in citations.
3. Extend `crawling/farsi_captions.py` to retain a JSON sidecar with video ID, URL, original title, channel, publication date, language and timed caption events when available. Keep the text output for compatibility.
4. For legacy files, use the relative path as the initial source key and persist its assigned ID. Never infer a video ID from the order of entries in `done.txt`. Cite the filename and line range until a verified mapping exists.

### Canonical PostgreSQL records

| Table | Key fields and invariants |
|---|---|
| `sources` | Stable source ID, unique source key, relative path, title, language and nullable video metadata |
| `documents` | Source ID, content hash, raw text, processing revision and ingestion time |
| `parent_chunks` | Document ID, topic, source line range, optional start and end times |
| `child_chunks` | UUID, parent ID, source span, raw excerpt, normalized text, contextual text and token count |
| `vehicles`, `vehicle_aliases` | Canonical make, model, generation, trim, year, market and reviewed aliases |
| `chunk_vehicles` | Chunk ID, vehicle ID, role, confidence and supporting span |
| `index_releases`, `release_chunks` | Release manifest, physical index names, model revision, processing configuration and membership |
| `outbox_events` | Release, chunk, target, operation, status, attempt count, lease expiry and last error |

Use the same child UUID as the Qdrant point ID and Elasticsearch document ID. Derive it with UUIDv5 from the stable source ID, document hash, processing revision and raw span boundaries. Keep embedding revisions in the release manifest so an encoder change can reuse the same evidence IDs.

## 4. Implementation sequence

### Phase 1 — Bootstrap the runtime

- Create a Python 3.12 project with `uv`, a committed lockfile, FastAPI, Pydantic Settings, SQLAlchemy, Alembic, async database clients and pytest. Preserve the crawler's existing dependency on `yt-dlp[default]`.
- Add PostgreSQL, Qdrant and Elasticsearch to `docker-compose.yml`. Pin tested versions, configure persistent volumes, health checks, authentication and local-only host bindings. Keep Kibana optional under a tools profile.
- Add `.env.example` with placeholders for database URLs, credentials, model revisions, request deadlines and generation settings. Keep real secrets out of Git and logs.
- Add migrations for the canonical records and a readiness check for each dependency. Keep model inference behind interfaces so local inference and a remote provider can be benchmarked separately.

**Exit check** — Start from empty volumes, apply migrations, write a test record to each store, restart services and verify persistence. Confirm the crawler still runs independently.

### Phase 2 — Build deterministic ingestion

1. Generate a manifest of eligible files, content hashes, languages and quality flags. Skip unchanged inputs on repeat runs.
2. Normalize Arabic and Persian letter variants, digit forms, whitespace and zero-width separators in a search copy. Preserve decimal points, signs, units and identifiers such as `TU5P`. Keep the original wording for evidence.
3. Reconstruct sentences across caption lines. Split parents at topic or vehicle changes, then split children at sentence boundaries. Start with 700–1,200 tokens per parent, 200–350 per child and 40–60 tokens of overlap within a parent. Count tokens with the selected encoder tokenizer.
4. Maintain reviewed dictionaries for vehicles, engines, transmissions and topics under `resources/`. Record uncertain matches as candidates. A spoken transcription of 27 in a review of the 207 is insufficient evidence for a global replacement.
5. Prefix the embedding input with verified local vehicle and topic context. In a comparison video, associate each claim with its own supporting span. Keep generated prefixes out of quoted evidence.
6. Save the document, chunks, release membership and indexing events in one PostgreSQL transaction.

**Exit check** — Run ingestion twice on a fixture set. Verify stable IDs, no duplicate jobs, exact reconstruction of cited excerpts, exclusion of crawler state and isolation of vehicle-specific claims in a mixed review.

### Phase 3 — Build and publish both indexes

**Qdrant.** Start with [BGE-M3](https://huggingface.co/BAAI/bge-m3) dense embeddings and cosine similarity. Pin the model revision, verify the output dimension at startup and create a matching collection. Use the same encoding configuration for queries and passages. Batch writes and index payload fields used for filtering, including vehicle IDs, language, topics and year.

**Elasticsearch.** Index normalized text, raw text and title separately. Map vehicle IDs, engine codes, transmission codes and language as keywords. Use a Persian analyzer for prose and preserve exact identifiers in dedicated fields. Inspect analyzer output for mixed Persian and Latin text. Apply fuzzy matching only to suitable prose or name fields. Start with boosts of 8 for vehicle IDs, 7 for engine codes, 5 for aliases, 3 for titles and 1 for body text.

**Publication protocol**

1. Create a staged release with separate physical index names. For the current corpus, rebuild a complete snapshot and reuse cached embeddings keyed by input hash and encoder revision.
2. Claim outbox events with expiring leases. Upsert by chunk UUID and acknowledge each target independently. Retry transient failures with bounded backoff. Retain exhausted jobs for inspection and replay.
3. Compare expected IDs with both indexes, check filter parity and run smoke queries after writes become searchable. A count match alone cannot detect swapped IDs.
4. Atomically switch the active release pointer in PostgreSQL. Each request reads it once and uses the recorded index pair throughout the request. Retain the previous pair until in-flight requests finish and the rollback window closes.
5. Exclude removed sources from the next snapshot. For urgent removals, deny access in PostgreSQL immediately and purge affected projections and caches. At larger scale, benchmark incremental updates with explicit delete events and reconciliation.

**Exit check** — Interrupt one backend during indexing. Verify that the active release stays available, replay finishes without duplicates and rollback restores the previous index pair.

### Phase 4 — Implement hybrid search

Expose `POST /v1/search` before integrating the generator.

1. Parse intent, vehicle mentions, variant constraints, topics and exact identifiers. Expand reviewed aliases while retaining the original query. Ask for clarification when a missing variant materially changes the answer.
2. Create a separate retrieval branch for each compared vehicle. Apply equivalent hard filters in both engines only for reliable constraints. Use uncertain metadata as a ranking preference.
3. Run lexical search concurrently with query encoding and dense search. Apply per-engine timeouts and a shared request deadline. Retrieve up to 100 unique candidates per engine per vehicle.
4. Fuse by child UUID using weighted reciprocal rank fusion. Use one-based ranks, zero contribution for absent results, equal initial weights and a starting constant of 60.

```text
score(chunk) = sum(weight[engine] / (60 + rank[engine, chunk]))
```

5. Keep the top 50 fused candidates per branch, remove near-duplicate spans and rerank up to 30 with [BGE-Reranker-v2-M3](https://huggingface.co/BAAI/bge-reranker-v2-m3). Preserve distinct measurements and conflicting claims. Break ties deterministically by chunk ID.
6. Select up to eight passages across branches. Reserve space for each vehicle with relevant evidence. Report missing coverage explicitly. Verify membership and source availability in PostgreSQL before returning excerpts.
7. If both engines fail, return HTTP 503. Distinguish a backend outage from a successful search with no relevant evidence.

**Exit check** — Test exact codes, colloquial questions, mixed digits, comparisons, one-engine outages and deterministic fusion. Verify that a query for TU5P does not treat TU5 as an exact match.

### Phase 5 — Establish the retrieval benchmark

Label 100–200 questions with relevant source spans, vehicle identities, expected constraints and answerability. Use stable source spans so labels survive chunking changes. Include spelling errors, different trims, negative examples, technical codes and multi-vehicle comparisons. Separate development and held-out questions by source or vehicle family where practical.

Run BM25 alone, dense alone, hybrid fusion and hybrid plus reranking against the same snapshot. Record Recall@20, MRR@10, nDCG@10, exact variant accuracy, coverage of both vehicles and p50/p95 latency. Measure before and after reranking at comparable cutoffs, before the eight-passage context limit.

Initial targets are Recall@20 of 0.90 and MRR@10 and nDCG@10 of 0.80 each on answerable questions. Report results by query type. Treat these thresholds as provisional until the first baseline is available.

**Exit check** — Save a reproducible report with corpus release, model revisions, configuration, hardware, latency and representative failures. Tune on the development set only.

### Phase 6 — Generate and validate answers

- Expand selected children into nearby parent sentences within a fixed token budget. Merge overlapping ranges and preserve vehicle boundaries. Assign a short evidence ID to each excerpt.
- Treat transcripts as untrusted data. Instruct the generator to answer in Persian, cite factual claims and distinguish reviewer impressions, manufacturer figures and test measurements.
- Validate citation IDs against the request's evidence set. Check numbers, units, vehicle identity and measurement conditions against cited spans. Remove unsupported claims or return insufficient evidence if validation fails.
- Keep conflicting sources visible. For comparisons, state what is missing for either vehicle. Never infer a winner from one-sided evidence.
- Evaluate citation precision, numerical accuracy, unsupported claims and correct abstention on the held-out set. Use human review for ambiguous or conflicting evidence.

**Exit check** — A reviewer can trace each technical claim to a source excerpt. Legacy citations use line ranges. Verified timestamps enable direct video links.

### Phase 7 — Add structured specifications and scale selectively

Add a `technical_specs` table for numerical filters and aggregation. Store vehicle variant, attribute, original value and unit, normalized value and unit, measurement type, test conditions, evidence span and verification status. Keep factory power, wheel power and modified-engine results separate.

Route threshold queries to validated SQL filters and retrieve source passages for explanation. Report corpus coverage and unknown values. A top-k search cannot establish an exhaustive list of vehicles above a torque threshold.

Add Redis caching, separate inference workers or distributed indexing only after profiling. Include release ID, model revision, normalized query and filters in cache keys. Recheck source availability before serving cached evidence.

**Exit check** — Compare structured results with a manually verified fixture covering missing values, different units, model years and conflicting measurements.

## 5. Proposed API and project layout

| Endpoint | Contract |
|---|---|
| `GET /health/live` | Process liveness |
| `GET /health/ready` | Active release and dependency status, including degraded operation |
| `POST /v1/search` | Query, optional filters and result limit → ranked evidence, release ID and retrieval status |
| `POST /v1/answer` | Query and optional filters → Persian answer, status, citations and release ID |

Example search request with a Persian user query:

```json
{
  "query": "گیربکس تارا اتومات در سربالایی چه عملکردی دارد؟",
  "filters": {"language": "fa"},
  "limit": 8
}
```

Return `answered`, `needs_clarification` or `insufficient_evidence` as the answer status. Track degraded retrieval separately. Each citation includes a chunk UUID, source title, filename, line range and optional verified video URL and time range. Restrict detailed ranking diagnostics to development or authorized requests.

```text
src/rano/
  domain/           # Entities, evidence types and retrieval contracts
  application/      # Ingestion, query planning, fusion and answer generation
  infrastructure/   # Database, encoder, reranker and LLM adapters
  interfaces/       # FastAPI routes, CLI and outbox worker
  core/             # Settings, logging and error handling
resources/          # Reviewed aliases and topic dictionaries
migrations/         # Alembic revisions
evaluation/         # Labeled questions, experiment configs and reports
tests/              # Unit, integration, failure and end-to-end tests
```

## 6. Operational release checklist

- [ ] Pin dependencies, model revisions and index mappings. Record the release manifest.
- [ ] Back up PostgreSQL and original captions. Test restoration and rebuilding both search indexes.
- [ ] Trace each request by release and stage. Monitor queue age, retry counts, index drift, degraded requests, citation failures and latency.
- [ ] Set input limits, concurrency limits and deadlines. Keep database ports private in deployment and protect administrative operations.
- [ ] Review external model data handling before sending excerpts to a provider. Default to redacted logs.
- [ ] Run the held-out benchmark and failure tests before switching releases. Verify rollback with a real query.
