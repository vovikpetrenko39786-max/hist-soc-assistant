import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_session, require_library_admin
from app.schemas.retrieval import RetrievalRequest, RetrievalResponse, SourceEmbeddingOut
from app.services.embeddings import EmbeddingError, EmbeddingRevisionChanged, EmbeddingService
from app.services.retrieval import RetrievalError, RetrievalService

router = APIRouter(prefix="/retrieval", tags=["retrieval"])
retrieval_service = RetrievalService()
embedding_service = EmbeddingService()


@router.post("/search", response_model=RetrievalResponse)
async def search(payload: RetrievalRequest, session: AsyncSession = Depends(get_session)):
    try:
        return await retrieval_service.retrieve(session, payload)
    except RetrievalError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post(
    "/sources/{source_id}/embed", response_model=SourceEmbeddingOut,
    dependencies=[Depends(require_library_admin)],
)
async def embed_source(
    source_id: uuid.UUID,
    force: bool = Query(default=False),
    session: AsyncSession = Depends(get_session),
    replacement_run_id: uuid.UUID | None = None,
):
    try:
        return await embedding_service.embed_source(
            session, source_id, force=force, replacement_run_id=replacement_run_id,
            require_replacement_id=True,
        )
    except EmbeddingRevisionChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except EmbeddingError as exc:
        if str(exc) == "Source not found":
            raise HTTPException(status_code=404, detail="Source not found") from exc
        # A provider exception may contain excerpts of a submitted textbook.
        raise HTTPException(status_code=400, detail="Indexing failed. Check ingestion status.") from exc
