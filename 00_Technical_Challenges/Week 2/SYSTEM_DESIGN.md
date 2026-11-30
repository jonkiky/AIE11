# Think Like a CEO — Course Assistant

## Purpose

The assistant answers questions about the Think Like a CEO course. A LangGraph
agent chooses when to retrieve course passages, and FastAPI returns an answer,
local sources, and a trace of observable model and tool messages.

The five functions in `index.py`, `tools.py`, `graph.py`, and `service.py` are
implemented. The application uses the existing course index created by
`data_pipeline.ingest` and selects the course file explicitly, even while the
original wellness corpus remains in `data/`.

## Architecture

```mermaid
flowchart TD
    Browser[Course assistant frontend] -->|POST /ask| API[FastAPI]
    API --> Service[Question service]
    Service --> Graph[LangGraph agent loop]
    Graph --> Model[Configured chat model]
    Graph --> Search[search_course_knowledge]
    Search --> Retriever[Scored course retriever]
    Retriever -->|Embed question| Embeddings[Embedding API]
    Retriever --> Qdrant[(Local Qdrant collection)]
    Graph -.->|Optional current information| Web[Tavily search]
    Graph -->|Completed messages| Service
    Service -->|Answer, sources, trace| API
    Corpus[think_like_aceo_kb.txt] -->|Separate ingestion command| Pipeline[Data pipeline]
    Pipeline -->|Embed course chunks| Embeddings
    Pipeline --> Qdrant
```

| Component | Responsibility |
| --- | --- |
| `data_pipeline/config.py` | Shared course path, model names, collection name, vector dimensions, and chunk settings. |
| `data_pipeline/chunking.py` | Split each nonblank line independently at literal periods. |
| `data_pipeline/ingest.py` | Embed missing chunks, validate existing data, and persist the course collection. |
| `agent_app/index.py` | Validate and open the saved collection; retrieve passages with real cosine scores. |
| `agent_app/tools.py` | Expose `search_course_knowledge` and optional Tavily search. |
| `agent_app/graph.py` | Bind tools to the model and run the bounded agent loop. |
| `agent_app/service.py` | Assemble the agent and convert messages into the response contract. |
| `agent_app/api.py` | Select the course corpus, manage startup and shutdown, and expose HTTP routes. |
| `agent_app/schemas.py` | Validate request and response fields. |
| `frontend/index.html` | Send questions and display answers, source previews, and retrieval status. |

## Ingestion and persistence

Run ingestion separately:

```sh
uv run python -m data_pipeline.ingest
```

| Setting | Value |
| --- | --- |
| Raw corpus | `data/think_like_aceo_kb.txt` |
| Storage directory | `qdrant_storage/` |
| Collection | `think_like_a_ceo` |
| Character target | 1,000 |
| Overlap | 0, following the detailed no-overlap requirement |
| Embedding model | `text-embedding-3-small` |
| Vector dimensions / distance | 1,536 / cosine |
| Agent model | `gpt-5.6-sol` |

Short lines remain separate. Long lines split after the last literal period that
fits the character target, or after the next period if none fits. A period-free
remainder stays intact even when longer than the target. Chunks are stripped of
surrounding whitespace.

Points store `page_content` and `metadata`, including `chunk_id`, source path,
line number, embedding model, and a fingerprint of the corpus and configuration.
Matching points are reused on repeat ingestion runs. Changed data or settings
require a separate collection name, preventing stale chunks from being mixed in.

The application validates that the index is complete and compatible before
serving questions. It never re-embeds the course at startup. It also disables the
vector-store library's additional dummy-text embedding validation because the
saved vector settings and course metadata have already been checked locally.

## Startup and shutdown

1. `uv run python -m agent_app` loads the project's `.env` and starts FastAPI.
2. Startup selects `data/think_like_aceo_kb.txt` explicitly.
3. `build_retriever` checks the saved course collection and opens its Qdrant client.
4. `build_agent` wraps retrieval as a tool and optionally adds Tavily when
   `TAVILY_API_KEY` is set, then compiles the model/tool loop.
5. The application keeps the graph and retriever for the lifetime of the process.
6. An `ExitStack` closes Qdrant on shutdown. Failed agent construction closes the
   client immediately. Only one process can own the local storage directory.

Missing or incompatible data leaves the application running with
`agent_ready: false`. A question then returns `503` with the startup error.

## Agent loop

```mermaid
flowchart TD
    Start([Question]) --> Agent[Model with course system prompt]
    Agent --> Route{Model requested tools?}
    Route -->|Yes| Tools[Execute requested tools]
    Tools -->|Append results| Agent
    Route -->|No| End([Final answer])
```

`should_continue` examines the last message's tool calls. The graph supports all
supplied tools and has a recursion limit of 12 graph steps. Course-related
questions are prompted to use local retrieval first; greetings and simple
arithmetic can finish directly. The prompt asks for grounded answers, real chunk
citations, honest treatment of missing course information, and a clear distinction
between course material and optional web results. These remain model instructions,
not deterministic guarantees about topic classification or answer accuracy.

The service consumes full state snapshots internally so that reaching the active
recursion limit preserves completed results for that request. It then makes one
standalone model call without tools, using only full passages from successful
course searches, and prefixes the answer with a limited-context notice. It keeps
the source IDs and completed trace and adds a fallback trace step. If no usable
course passages were retrieved, it returns an honest insufficient-information
response without another model call or search. Ordinary successful answers keep
the same response contract and behavior; no conversation state is shared.

## Retrieval, sources, and request limits

`CourseRetriever` searches the saved collection and attaches each result's cosine
similarity score to its metadata. Each request's `k` is passed through run
configuration into the search tool and then into the retriever. It does not
mutate shared state. The allowed range is 1–10 passages per local search call;
multiple searches can produce more than `k` distinct sources across one answer.

The tool emits each passage with this shared header:

```text
[source chunk_id=<integer> score=<similarity rounded to three decimals>]
```

The service parses only successful `search_course_knowledge` results into sources.
It preserves chunk IDs, limits previews to 160 characters, and deduplicates repeated
chunks, keeping the highest observed score. Web output remains in the trace and
cannot become a local course source merely by containing a source-like header.

`used_retrieval` records whether local course search was requested or executed,
including an unsuccessful search. Sources describe retrieved passages; they do
not prove that the model supported every answer claim with those passages.

String and text-block model responses are supported. Private reasoning blocks
are excluded when extracting visible text. The trace records tool names,
arguments, results, and visible model text.

## HTTP contract and errors

| Endpoint | Behavior |
| --- | --- |
| `GET /` | Serve the course assistant frontend. |
| `GET /health` | Return process status and `agent_ready`. |
| `POST /ask` | Accept a question and optional `k`; return answer, retrieval flag, sources, and trace. |
| `GET /docs` | Serve generated API documentation. |

Example request:

```json
{"question": "How can I make decisions with more speed and confidence?", "k": 3}
```

Invalid schema values return `422`. Whitespace-only questions return `400`.
An unavailable agent returns `503`. OpenAI-compatible provider
errors return `502` with guidance to check credits, credentials, and model access.

There is no streaming endpoint or persisted conversation history. Each question
starts with a fresh human message. Authentication, deployment, and distributed
storage remain outside this local application.

## Validation and local use

Offline checks are in `tests/test_course_assistant.py`:

```sh
uv run python -m unittest discover -s tests -v
```

They cover existing-vector reuse, real local similarity scores, per-request `k`,
source parsing and deduplication, exclusion of web sources, tool routing, direct
arithmetic, loop limits, startup failures, API errors, and shutdown lock release.

All 18 offline tests passed. A live course question also returned a sourced
answer through the real graph and configured model; readiness was true and the
saved collection still contained 127 points afterward. This verifies that path,
not every possible question or provider failure.

Start the frontend and API with:

```sh
uv run python -m agent_app
```

Open `http://127.0.0.1:8000/` or the API explorer at
`http://127.0.0.1:8000/docs`.
