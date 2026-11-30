"""Embed the course text and persist vectors in local Qdrant.

Run manually from the project root:
    uv run python -m data_pipeline.ingest

Importing this module does not load credentials, call an API, or open Qdrant.
"""

import hashlib
import json
import os

from dotenv import load_dotenv
from langchain_core.documents import Document
from langchain_openai import OpenAIEmbeddings
from qdrant_client import QdrantClient, models

from .chunking import load_chunks
from .config import (
    BATCH_SIZE,
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    COLLECTION_NAME,
    EMBED_DIMENSIONS,
    EMBED_MODEL,
    PROJECT_ROOT,
    QDRANT_PATH,
    RAW_DATA_PATH,
)


def prepare_documents() -> list[Document]:
    """Attach a fingerprint so another corpus or configuration cannot be mixed in."""
    if CHUNK_OVERLAP != 0:
        raise ValueError("This period-based, independent-line splitter requires zero overlap.")

    documents = load_chunks()
    if not documents:
        raise ValueError(f"No nonblank text found in {RAW_DATA_PATH}.")

    # Include the actual chunk texts and their source metadata, not just the file name.
    signature_input = {
        "splitter": "independent-lines-literal-periods-v1",
        "chunk_size": CHUNK_SIZE,
        "chunk_overlap": CHUNK_OVERLAP,
        "embed_model": EMBED_MODEL,
        "embed_dimensions": EMBED_DIMENSIONS,
        "documents": [document.model_dump() for document in documents],
    }
    signature = hashlib.sha256(
        json.dumps(signature_input, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    for document in documents:
        document.metadata["pipeline_signature"] = signature
        document.metadata["embed_model"] = EMBED_MODEL
    return documents


def find_existing_chunks(
    client: QdrantClient, documents: list[Document]
) -> set[int]:
    """Validate an existing collection and identify chunks already stored on disk.

    Matching points can be reused after an interrupted run. Changed data or
    configuration requires a new collection name; existing data is never deleted.
    """
    if not client.collection_exists(COLLECTION_NAME):
        return set()

    vectors = client.get_collection(COLLECTION_NAME).config.params.vectors
    if (
        not isinstance(vectors, models.VectorParams)
        or vectors.size != EMBED_DIMENSIONS
        or vectors.distance != models.Distance.COSINE
    ):
        raise ValueError(
            f"Collection {COLLECTION_NAME!r} has incompatible vector settings. "
            "Choose a new COLLECTION_NAME in data_pipeline/config.py."
        )

    existing: set[int] = set()
    offset = None
    while True:
        records, offset = client.scroll(
            collection_name=COLLECTION_NAME,
            limit=BATCH_SIZE,
            offset=offset,
            with_payload=True,
            with_vectors=False,
        )
        for record in records:
            payload = record.payload or {}
            if (
                not isinstance(record.id, int)
                or not 0 <= record.id < len(documents)
                or payload.get("page_content") != documents[record.id].page_content
                or payload.get("metadata") != documents[record.id].metadata
            ):
                raise ValueError(
                    f"Collection {COLLECTION_NAME!r} contains different data or settings. "
                    "Choose a new COLLECTION_NAME in data_pipeline/config.py."
                )
            existing.add(record.id)
        if offset is None:
            return existing


def main() -> None:
    """Load, split, embed missing chunks in batches, and close local storage."""
    if BATCH_SIZE <= 0:
        raise ValueError("BATCH_SIZE must be positive.")

    documents = prepare_documents()
    load_dotenv(PROJECT_ROOT / ".env")  # Existing environment variables take precedence.

    client = QdrantClient(path=str(QDRANT_PATH))
    try:
        existing = find_existing_chunks(client, documents)
        missing = [doc for doc in documents if doc.metadata["chunk_id"] not in existing]
        if not missing:
            print(f"All {len(documents)} chunks are already stored; no embedding calls needed.")
            return

        if not os.environ.get("OPENAI_API_KEY"):
            raise ValueError("Set OPENAI_API_KEY in the environment or the project's .env file.")

        embeddings = OpenAIEmbeddings(
            model=EMBED_MODEL,
            dimensions=EMBED_DIMENSIONS,
            chunk_size=BATCH_SIZE,
            # Keep the supplied text intact rather than silently splitting it into tokens.
            check_embedding_ctx_length=False,
            max_retries=3,
            request_timeout=60,
        )
        if not client.collection_exists(COLLECTION_NAME):
            client.create_collection(
                collection_name=COLLECTION_NAME,
                vectors_config=models.VectorParams(
                    size=EMBED_DIMENSIONS,
                    distance=models.Distance.COSINE,
                ),
            )

        completed = len(existing)
        for start in range(0, len(missing), BATCH_SIZE):
            batch = missing[start : start + BATCH_SIZE]
            vectors = embeddings.embed_documents([doc.page_content for doc in batch])
            points = [
                models.PointStruct(
                    id=doc.metadata["chunk_id"],
                    vector=vector,
                    # These keys match LangChain's default Qdrant payload structure.
                    payload={"page_content": doc.page_content, "metadata": doc.metadata},
                )
                for doc, vector in zip(batch, vectors, strict=True)
            ]
            client.upsert(collection_name=COLLECTION_NAME, points=points, wait=True)
            completed += len(batch)
            print(f"Stored {completed}/{len(documents)} chunks.")

        print(f"Saved collection {COLLECTION_NAME!r} to {QDRANT_PATH}.")
    finally:
        client.close()


if __name__ == "__main__":
    main()
