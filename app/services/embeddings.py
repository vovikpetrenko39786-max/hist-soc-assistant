from __future__ import annotations

import hashlib
import math
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.entities import Source, SourceChunk
from app.services.pdf_ingestion import PDFIngestionAnalyzer
from app.services.source_ingestion import (
    SourceIngestionService, active_revision, lock_digest, pending_replacement,
)

settings = get_settings()
_TOKEN_RE = re.compile(r"[\wа-яё]+", re.IGNORECASE | re.UNICODE)


class EmbeddingError(RuntimeError):
    pass


class EmbeddingRevisionChanged(EmbeddingError):
    """The indexed version was replaced while vectors were being prepared."""


class EmbeddingProvider(Protocol):
    name: str
    model: str
    dim: int
    production_quality: bool

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    async def embed_query(self, text: str) -> list[float]: ...


def _l2_normalize(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    return values if norm == 0 else [v / norm for v in values]


class HashEmbeddingProvider:
    """Offline deterministic development provider, not a semantic production model."""

    name = "hash"
    production_quality = False

    def __init__(self, dim: int = 384, model: str = "hash-384-v1"):
        self.dim = dim
        self.model = model

    def _embed(self, text: str) -> list[float]:
        tokens = _TOKEN_RE.findall(text.lower())
        features = list(tokens) + [f"{a}::{b}" for a, b in zip(tokens, tokens[1:])]
        vector = [0.0] * self.dim
        for token in features:
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=16).digest()
            index = int.from_bytes(digest[:8], "big") % self.dim
            sign = 1.0 if digest[8] % 2 == 0 else -1.0
            vector[index] += sign
        return _l2_normalize(vector)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


class HttpEmbeddingProvider:
    """Production adapter for a compatible /embeddings HTTP endpoint."""

    name = "http"
    production_quality = True

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        model: str,
        dim: int,
        timeout_seconds: float = 60.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.dim = dim
        self.timeout_seconds = timeout_seconds

    async def _call(self, texts: list[str]) -> list[list[float]]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response = await client.post(
                f"{self.base_url}/embeddings",
                headers=headers,
                json={"model": self.model, "input": texts},
            )
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise EmbeddingError(
                    f"Embedding endpoint returned {response.status_code}"
                ) from exc
            payload = response.json()

        rows = payload.get("data")
        if not isinstance(rows, list) or len(rows) != len(texts):
            raise EmbeddingError("Unexpected embedding response shape")
        if any(not isinstance(row, dict) for row in rows):
            raise EmbeddingError("Invalid embedding row")
        # If positions are supplied, every input must have exactly one output.
        if any("index" in row for row in rows):
            if any(type(row.get("index")) is not int for row in rows):
                raise EmbeddingError("Missing or invalid embedding index")
            rows = sorted(rows, key=lambda row: row["index"])
            if any(row["index"] != i for i, row in enumerate(rows)):
                raise EmbeddingError("Duplicate or out-of-range embedding index")
        vectors = [row.get("embedding") for row in rows]
        if any(not isinstance(v, list) for v in vectors):
            raise EmbeddingError("Embedding response has no vector data")
        for vector in vectors:
            if len(vector) != self.dim:
                raise EmbeddingError(
                    f"Embedding dimension mismatch: expected {self.dim}, got {len(vector)}"
                )
        return vectors

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._call(texts)

    async def embed_query(self, text: str) -> list[float]:
        return (await self._call([text]))[0]


def get_embedding_provider() -> EmbeddingProvider:
    provider = settings.embedding_provider.lower().strip()
    if provider == "hash":
        return HashEmbeddingProvider(settings.embedding_dim, settings.embedding_model)
    if provider == "http":
        if not settings.embedding_http_base_url:
            raise EmbeddingError("EMBEDDING_HTTP_BASE_URL is required for provider=http")
        return HttpEmbeddingProvider(
            base_url=settings.embedding_http_base_url,
            api_key=settings.embedding_http_api_key or settings.openai_api_key,
            model=settings.embedding_http_model or settings.embedding_model,
            dim=settings.embedding_dim,
            timeout_seconds=settings.embedding_http_timeout_seconds,
        )
    raise EmbeddingError(f"Unsupported embedding provider: {settings.embedding_provider}")


@dataclass
class EmbeddingRunResult:
    source_id: str
    source_key: str | None
    provider: str
    model: str
    dim: int
    chunks_total: int
    chunks_embedded: int
    chunks_ready: int
    source_status: str
    production_quality: bool


@dataclass(frozen=True)
class PendingPDF:
    run_id: uuid.UUID
    digest: str
    path: str


class EmbeddingService:
    @staticmethod
    async def _lock_source(session: AsyncSession, source_id: uuid.UUID) -> Source | None:
        return await session.scalar(
            select(Source).where(Source.id == source_id).with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    def _ready(chunk: SourceChunk, provider: EmbeddingProvider) -> bool:
        return (
            chunk.embedding_status == "ready"
            and chunk.embedding_model == provider.model
            and chunk.embedding_dim == provider.dim
            and chunk.embedding is not None
        )

    @staticmethod
    def _check_provider(source: Source, provider: EmbeddingProvider) -> None:
        if not provider.production_quality and (
            source.ingestion_status == "rag_ready"
            or (source.metadata_json or {}).get("embedding_production_quality")
        ):
            raise EmbeddingError("Refusing to replace production vectors with test vectors")

    @staticmethod
    async def _prepare(provider: EmbeddingProvider, texts: list[str]) -> list[list[float]]:
        result = []
        batch_size = max(1, settings.embedding_batch_size)
        for start in range(0, len(texts), batch_size):
            batch = texts[start:start + batch_size]
            vectors = await provider.embed_documents(batch)
            if len(vectors) != len(batch):
                raise EmbeddingError("Embedding provider returned wrong batch size")
            for vector in vectors:
                if len(vector) != provider.dim:
                    raise EmbeddingError("Embedding dimension mismatch")
                if not all(type(v) in (float, int) and math.isfinite(v) for v in vector):
                    raise EmbeddingError("Invalid embedding values")
                if not any(vector):
                    raise EmbeddingError("Empty embedding cannot be used for cosine search")
            result.extend(vectors)
        return result

    @staticmethod
    def _apply(
        source: Source, chunks: list[SourceChunk], provider: EmbeddingProvider,
        prepared: dict, force: bool,
    ) -> dict:
        now = datetime.now(timezone.utc)
        embedded_count = 0
        for chunk in chunks:
            if chunk.id not in prepared or (not force and EmbeddingService._ready(chunk, provider)):
                continue
            chunk.embedding = prepared[chunk.id]
            chunk.embedding_status = "ready"
            chunk.embedding_model = provider.model
            chunk.embedding_dim = provider.dim
            chunk.embedded_at = now
            embedded_count += 1
        ready_count = sum(EmbeddingService._ready(chunk, provider) for chunk in chunks)
        if chunks and ready_count == len(chunks):
            status = "rag_ready" if provider.production_quality else "rag_ready_dev"
        else:
            status = "embedding_partial"
        source.availability_status = source.ingestion_status = status
        source.metadata_json = {
            **(source.metadata_json or {}),
            "embedding_provider": provider.name,
            "embedding_model": provider.model,
            "embedding_dim": provider.dim,
            "embedding_production_quality": provider.production_quality,
        }
        return EmbeddingRunResult(
            source_id=str(source.id),
            source_key=source.source_key,
            provider=provider.name,
            model=provider.model,
            dim=provider.dim,
            chunks_total=len(chunks),
            chunks_embedded=embedded_count,
            chunks_ready=ready_count,
            source_status=status,
            production_quality=provider.production_quality,
        ).__dict__

    async def embed_source(
        self,
        session: AsyncSession,
        source_id: uuid.UUID,
        force: bool = False,
        replacement_run_id: uuid.UUID | None = None,
        require_replacement_id: bool = False,
    ) -> dict:
        stmt = (
            select(SourceChunk).where(SourceChunk.source_id == source_id)
            .order_by(SourceChunk.chunk_index, SourceChunk.id)
            .execution_options(populate_existing=True)
        )
        try:
            source = await self._lock_source(session, source_id)
            if source is None:
                raise EmbeddingError("Source not found")
            run = await pending_replacement(session, source_id)
            if run is not None and require_replacement_id and replacement_run_id is None:
                raise EmbeddingRevisionChanged("Specify replacement_run_id from the upload response.")
            if replacement_run_id is not None and (not run or run.id != replacement_run_id):
                raise EmbeddingRevisionChanged("Replacement is no longer pending. Check upload status.")
            if run is not None:
                candidate = PendingPDF(run.id, run.file_hash, run.stored_file_path)
            else:
                candidate = None
                if source.ingestion_status in {"needs_ocr", "failed", None}:
                    raise EmbeddingError(
                        f"Source is not ready for embeddings: ingestion_status={source.ingestion_status}"
                    )
                provider = get_embedding_provider()
                self._check_provider(source, provider)
                chunks = list(await session.scalars(stmt))
                revision = (active_revision(source), tuple(chunk.id for chunk in chunks))
                pending = {
                    chunk.id: chunk.text for chunk in chunks
                    if force or not self._ready(chunk, provider)
                }
        finally:
            # Release the row lock before parsing the candidate or calling the provider.
            await session.rollback()

        if candidate is not None:
            return await self._embed_replacement(session, source_id, candidate)

        vectors = await self._prepare(provider, list(pending.values()))
        prepared = dict(zip(pending, vectors, strict=True))
        async with session.begin():
            source = await self._lock_source(session, source_id)
            if source is None or await pending_replacement(session, source_id) is not None:
                raise EmbeddingRevisionChanged("Textbook changed during indexing. Retry indexing.")
            chunks = list(await session.scalars(stmt))
            if revision != (active_revision(source), tuple(chunk.id for chunk in chunks)):
                raise EmbeddingRevisionChanged("Textbook changed during indexing. Retry indexing.")
            self._check_provider(source, provider)
            return self._apply(source, chunks, provider, prepared, force)

    async def _embed_replacement(
        self, session: AsyncSession, source_id: uuid.UUID, candidate: PendingPDF,
    ) -> dict:
        # Never persist raw exceptions from a provider (they can contain document text).
        failure = "Cannot read the staged PDF or verify its checksum."
        try:
            analyzer = PDFIngestionAnalyzer()
            inspection = analyzer.inspect(candidate.path)
            extracts = analyzer.make_chunks(inspection)
            if inspection.file_hash != candidate.digest or not extracts:
                raise EmbeddingError(failure)
            failure = "Cannot prepare a complete vector index for the replacement."
            provider = get_embedding_provider()
            vectors = await self._prepare(provider, [chunk.text for chunk in extracts])

            failure = "Cannot publish the replacement. Check the PDF and index configuration."
            async with session.begin():
                await lock_digest(session, candidate.digest)
                source = await self._lock_source(session, source_id)
                run = await pending_replacement(session, source_id)
                if (source is None or run is None or run.id != candidate.run_id
                        or run.metadata_json.get("base_revision") != active_revision(source)
                        or run.file_hash != candidate.digest or run.stored_file_path != candidate.path):
                    raise EmbeddingRevisionChanged("Replacement changed. Check upload status.")
                self._check_provider(source, provider)
                if analyzer.sha256_file(candidate.path) != candidate.digest:
                    raise EmbeddingError("Staged PDF changed during indexing")
                duplicate = await session.scalar(select(Source.id).where(
                    Source.file_hash == candidate.digest, Source.id != source_id
                ))
                if duplicate:
                    raise EmbeddingError("Another source already uses this PDF")

                chunks = await SourceIngestionService.install_pdf(
                    session, source, run, inspection, extracts
                )
                # Flush assigns UUIDs to the new rows. Changes are still invisible to readers.
                await session.flush()
                prepared = {c.id: v for c, v in zip(chunks, vectors, strict=True)}
                result = self._apply(source, chunks, provider, prepared, force=True)
                run.status = source.ingestion_status
                run.completed_at = datetime.now(timezone.utc)
                await session.flush()
                # pgvector stores float32. Even finite Python numbers can underflow
                # to zero. Verify every stored row can participate in cosine search.
                distance = SourceChunk.embedding.cosine_distance(SourceChunk.embedding)
                ready = await session.scalar(select(func.count(SourceChunk.id)).where(
                    SourceChunk.source_id == source_id,
                    SourceChunk.embedding_status == "ready",
                    func.abs(distance) < 1e-4,
                ))
                if ready != len(extracts):
                    raise EmbeddingError("Replacement vector check failed")
                return result
        except Exception as exc:
            # The transaction above rolled back. Only terminate this candidate if
            # another worker has not already published or superseded it.
            async with session.begin():
                await self._lock_source(session, source_id)
                run = await pending_replacement(session, source_id)
                if run and run.id == candidate.run_id:
                    run.status = "failed"
                    run.error_message = failure
                    run.completed_at = datetime.now(timezone.utc)
            if isinstance(exc, EmbeddingError):
                raise
            raise EmbeddingError(failure) from exc
