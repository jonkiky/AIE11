"""Shared configuration for the course data pipeline."""

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_DATA_PATH = PROJECT_ROOT / "data" / "think_like_aceo_kb.txt"
QDRANT_PATH = PROJECT_ROOT / "qdrant_storage"
COLLECTION_NAME = "think_like_a_ceo"

# Shared with the course assistant; ingestion itself only uses EMBED_MODEL.
AGENT_MODEL = "gpt-5.6-sol"
EMBED_MODEL = "text-embedding-3-small"
EMBED_DIMENSIONS = 1536

CHUNK_SIZE = 1000  # Characters, not tokens; period boundaries may exceed this.
# Follow the detailed "without overlap" rule rather than the earlier overlap=100.
CHUNK_OVERLAP = 0
BATCH_SIZE = 64
