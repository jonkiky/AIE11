"""Load nonblank lines and split them independently at literal periods."""

from pathlib import Path

from langchain_core.documents import Document

from .config import CHUNK_SIZE, RAW_DATA_PATH


def split_line(line: str, chunk_size: int = CHUNK_SIZE) -> list[str]:
    """Strip one line and split it without overlap or merging short remainders.

    For a long remainder, include the last period that fits in ``chunk_size``.
    If none fits, include the next period after the limit instead. If there is
    no period, keep the entire remainder, however long. Only ``.`` is a boundary;
    question marks, exclamation marks, and Unicode ellipses are ordinary text.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive character count.")

    remainder = line.strip()
    chunks: list[str] = []
    while len(remainder) > chunk_size:
        period = remainder.rfind(".", 0, chunk_size)
        if period == -1:
            period = remainder.find(".", chunk_size)
        if period == -1:
            break

        end = period + 1
        chunks.append(remainder[:end].strip())
        remainder = remainder[end:].strip()

    if remainder:
        chunks.append(remainder)
    return chunks


def load_chunks(
    path: Path = RAW_DATA_PATH,
    chunk_size: int = CHUNK_SIZE,
) -> list[Document]:
    """Read UTF-8 text, skip blank lines, and retain source and chunk identities.

    Line numbers are one-based and include blank lines in the original file.
    Chunk IDs are zero-based across the file. Short lines remain separate chunks.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive character count.")

    documents: list[Document] = []
    with path.open(encoding="utf-8-sig") as source:
        for line_number, line in enumerate(source, start=1):
            for line_chunk_id, text in enumerate(split_line(line, chunk_size)):
                documents.append(
                    Document(
                        page_content=text,
                        metadata={
                            "source": str(path),
                            "line_number": line_number,
                            "line_chunk_id": line_chunk_id,
                            "chunk_id": len(documents),
                        },
                    )
                )
    return documents
