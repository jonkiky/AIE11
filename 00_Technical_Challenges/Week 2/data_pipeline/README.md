# Think Like a CEO data pipeline

This standalone pipeline reads `data/think_like_aceo_kb.txt`, embeds its chunks,
and stores a local Qdrant collection in `qdrant_storage/` at the project root.
It uses the dependencies already declared in `pyproject.toml`.

## Files

- `config.py`: paths, collection name, model names, and batch and chunk settings.
- `chunking.py`: text loading and independent line splitting.
- `ingest.py`: embedding, persistence, and reuse of previously stored chunks.

## Chunking rules

The initial request mentions overlap of 100 characters, but the more detailed rule
says **without overlap**. This implementation follows that detailed rule and sets
`CHUNK_OVERLAP = 0` explicitly.

1. Read the UTF-8 file one line at a time and skip blank lines.
2. Strip surrounding whitespace from every line and emitted chunk.
3. Keep each line independent. Short lines are never merged.
4. For a remainder longer than 1,000 characters, split just after the last literal
   period that fits within those 1,000 characters.
5. If no period fits, split just after the next literal period beyond the limit.
6. Keep a remainder with no periods intact, even when it exceeds 1,000 characters.
7. Begin the next chunk after that period, with no repeated text.

The size is a character target, not a hard maximum. Periods in abbreviations or
decimal numbers count as boundaries too; other punctuation does not.

## Run manually

With dependencies installed and `OPENAI_API_KEY` set in the project's `.env` file
or environment, run from the project root:

```sh
uv run python -m data_pipeline.ingest
```

Running this command sends chunk text to the embedding API. It creates
`qdrant_storage/` and the `think_like_a_ceo` collection when needed. No Qdrant
server is required: the client writes its local database files to that directory.
Only one process can open the local storage directory at a time.

The embedding model is `text-embedding-3-small`, with 1,536 dimensions and cosine
distance. The course assistant shares `AGENT_MODEL = "gpt-5.6-sol"` from this
configuration; ingestion does not call an agent model.

Each point stores the chunk text under `page_content` and its source path,
one-based line number, zero-based chunk IDs, embedding model, and pipeline
fingerprint under `metadata`. This matches LangChain's default Qdrant payload keys.

Repeated runs skip matching chunks and resume missing chunks after an interrupted
run. If the corpus, paths, or chunk/embedding settings change, the pipeline refuses
to mix them into the existing collection. Set a new `COLLECTION_NAME` in
`config.py` to create a separate index. It never deletes existing collections.

Long period-free text is sent intact. If a chunk exceeds the embedding API's input
limit, the request will fail rather than silently change the chunk boundaries.
An API request that succeeds before a local write fails may be billed again on a
later retry.

The course assistant loads this saved collection at startup and validates its
metadata against the same configuration. Startup does not re-embed the corpus.
If configuration or source text changes, ingest a new collection before starting
the assistant.

## References

- [Qdrant Python client](https://github.com/qdrant/qdrant-client)
- [Qdrant local storage and LangChain integration](https://qdrant.tech/documentation/frameworks/langchain/)
- [LangChain OpenAIEmbeddings](https://reference.langchain.com/python/langchain-openai/embeddings/base/OpenAIEmbeddings)
