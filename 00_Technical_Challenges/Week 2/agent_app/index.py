"""Open the existing course index; startup never re-embeds the corpus."""

from pathlib import Path

from langchain_core.callbacks import CallbackManagerForRetrieverRun
from langchain_core.documents import Document
from langchain_core.retrievers import BaseRetriever
from langchain_openai import OpenAIEmbeddings
from langchain_qdrant import QdrantVectorStore
from pydantic import Field
from qdrant_client import QdrantClient

from data_pipeline.config import (
    AGENT_MODEL,
    COLLECTION_NAME,
    EMBED_DIMENSIONS,
    EMBED_MODEL,
    QDRANT_PATH,
    RAW_DATA_PATH,
)
from data_pipeline.ingest import find_existing_chunks, prepare_documents

CHAT_MODEL = AGENT_MODEL
EMBEDDING_MODEL = EMBED_MODEL


class CourseRetriever(BaseRetriever):
    """Retrieve course passages with cosine scores and a per-call result limit."""

    vector_store: QdrantVectorStore
    k: int = Field(default=3, ge=1, le=10)

    def _get_relevant_documents(
        self,
        query: str,
        *,
        run_manager: CallbackManagerForRetrieverRun,
        k: int | None = None,
    ) -> list[Document]:
        limit = self.k if k is None else k
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10:
            raise ValueError("k must be an integer from 1 to 10.")
        results = self.vector_store.similarity_search_with_score(query, k=limit)
        return [
            Document(
                page_content=document.page_content,
                metadata={**document.metadata, "score": float(score)},
            )
            for document, score in results
        ]

    def close(self) -> None:
        """Release the local Qdrant directory lock."""
        self.vector_store.client.close()


def build_retriever(corpus_path: Path, k: int = 3) -> CourseRetriever:
    """Load and validate the course collection created by data_pipeline.ingest.

    Reuse its existing chunks and vectors. Only a user question is embedded
    during retrieval. Missing or changed data requires a separate ingestion run.
    """
    if corpus_path.resolve() != RAW_DATA_PATH.resolve():
        raise ValueError(f"The course assistant uses {RAW_DATA_PATH}.")
    if not QDRANT_PATH.is_dir():
        raise RuntimeError("Course index missing. Run: uv run python -m data_pipeline.ingest")

    documents = prepare_documents()
    client = QdrantClient(path=str(QDRANT_PATH))
    try:
        existing = find_existing_chunks(client, documents)
        if len(existing) != len(documents):
            raise RuntimeError(
                "Course index is missing or incomplete. "
                "Run: uv run python -m data_pipeline.ingest"
            )
        embeddings = OpenAIEmbeddings(
            model=EMBED_MODEL,
            dimensions=EMBED_DIMENSIONS,
            check_embedding_ctx_length=False,
            max_retries=2,
            request_timeout=60,
        )
        vector_store = QdrantVectorStore(
            client=client,
            collection_name=COLLECTION_NAME,
            embedding=embeddings,
            # Already validated above; the library's default also embeds dummy text.
            validate_collection_config=False,
        )
        return CourseRetriever(vector_store=vector_store, k=k)
    except Exception:
        client.close()
        raise
