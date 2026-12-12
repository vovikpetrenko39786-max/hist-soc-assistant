from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
import uuid

from fastapi import UploadFile
from sqlalchemy import BigInteger, delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.entities import (
    Source,
    SourceChunk,
    SourceIngestionRun,
    SourcePage,
    SourceSection,
)
from app.services.pdf_ingestion import ChunkExtract, PDFIngestionAnalyzer, PDFInspection


PENDING_REPLACEMENT = "replacement_pending"


async def pending_replacement(session: AsyncSession, source_id: uuid.UUID) -> SourceIngestionRun | None:
    """Call under the source row lock. There can be only one pending edition."""
    return (await session.scalars(
        select(SourceIngestionRun).where(
            SourceIngestionRun.source_id == source_id,
            SourceIngestionRun.status == PENDING_REPLACEMENT,
        ).execution_options(populate_existing=True)
    )).one_or_none()


def active_revision(source: Source) -> dict:
    return {
        "file_hash": source.file_hash,
        "ingested_at": (source.ingested_at.astimezone(timezone.utc).isoformat()
                        if source.ingested_at else None),
    }


async def lock_digest(session: AsyncSession, file_hash: str) -> None:
    # All writers take the digest lock before the source row lock.
    digest_lock = int.from_bytes(bytes.fromhex(file_hash)[:8], "big", signed=True)
    await session.execute(select(func.pg_advisory_xact_lock(
        literal(digest_lock, type_=BigInteger())
    )))


class SourceIngestionError(Exception):
    pass


class DuplicateSourceFileError(SourceIngestionError):
    def __init__(self, source_id: uuid.UUID):
        super().__init__(f'Identical file is already attached to source {source_id}')
        self.source_id = source_id


class SourceIngestionService:
    def __init__(self):
        self.settings = get_settings()
        self.analyzer = PDFIngestionAnalyzer()

    def _storage_root(self) -> Path:
        base = Path(self.settings.source_storage_dir)
        if not base.is_absolute():
            project_root = Path(__file__).resolve().parents[2]
            base = project_root / base
        base.mkdir(parents=True, exist_ok=True)
        return base

    @staticmethod
    def _safe_filename(filename: str) -> str:
        filename = Path(filename).name
        stem = re.sub(r'[^0-9A-Za-zА-Яа-я._-]+', '_', filename).strip('._')
        return stem or 'source.pdf'

    async def _save_upload(self, upload: UploadFile, temp_path: Path) -> tuple[str, int]:
        h = sha256()
        total = 0
        with temp_path.open('wb') as out:
            while True:
                block = await upload.read(1024 * 1024)
                if not block:
                    break
                total += len(block)
                h.update(block)
                out.write(block)
        await upload.seek(0)
        return h.hexdigest(), total

    @staticmethod
    async def _lock_source(session: AsyncSession, source_id: uuid.UUID) -> Source | None:
        return await session.scalar(
            select(Source)
            .where(Source.id == source_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def ingest_pdf(
        self,
        session: AsyncSession,
        source_id: uuid.UUID,
        upload: UploadFile,
        replace: bool = False,
    ) -> dict:
        source = await session.scalar(select(Source).where(Source.id == source_id))
        if source is None:
            raise SourceIngestionError('Source not found')

        original_name = upload.filename or 'source.pdf'
        if Path(original_name).suffix.lower() != '.pdf':
            raise SourceIngestionError('Only PDF uploads are accepted in v0.7')

        storage_root = self._storage_root()
        source_dir = storage_root / str(source.id)
        source_dir.mkdir(parents=True, exist_ok=True)
        temp_path = source_dir / f'.upload-{uuid.uuid4().hex}.tmp'
        try:
            file_hash, size_bytes = await self._save_upload(upload, temp_path)

            # Serialize matching content across cards, then uploads to the same
            # card. A hash-key collision only serializes unrelated uploads; the
            # duplicate check below still compares the full SHA-256.
            await lock_digest(session, file_hash)
            # The upload can be slow. Lock only once it is staged, then reload
            # the row: another transaction may have uploaded an edition meanwhile.
            source = await self._lock_source(session, source_id)
            if source is None:
                raise SourceIngestionError('Source not found')

            duplicate = await session.scalar(
                select(Source).where(Source.file_hash == file_hash, Source.id != source.id)
            )
            if duplicate is not None:
                raise DuplicateSourceFileError(duplicate.id)

            other_card = await session.scalar(select(SourceIngestionRun.source_id).where(
                SourceIngestionRun.file_hash == file_hash,
                SourceIngestionRun.status == PENDING_REPLACEMENT,
                SourceIngestionRun.source_id != source.id,
            ))
            if other_card is not None:
                raise DuplicateSourceFileError(other_card)

            # A retried upload must not invalidate an existing index. Explicit
            # replacement may still rebuild the same bytes, e.g. after OCR fixes.
            if source.file_hash == file_hash and not replace:
                raise DuplicateSourceFileError(source.id)

            if source.file_hash and source.file_hash != file_hash and not replace:
                raise SourceIngestionError(
                    'Source already has another file. Use replace=true to replace it.'
                )

            # Never overwrite the active PDF, even on an explicit same-byte rebuild.
            final_name = f'{uuid.uuid4().hex}_{self._safe_filename(original_name)}'
            final_path = source_dir / final_name
            temp_path.replace(final_path)
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                # Cleanup failure must not replace the original ingestion error.
                pass

        source_id_value = source.id
        failed_run_data = {
            'source_id': source_id_value,
            'status': 'failed',
            'original_filename': original_name,
            'stored_file_path': str(final_path),
            'file_hash': file_hash,
            'file_size_bytes': size_bytes,
            'extraction_method': 'pymupdf',
        }

        run = SourceIngestionRun(
            source_id=source.id,
            status='file_received',
            original_filename=original_name,
            stored_file_path=str(final_path),
            file_hash=file_hash,
            file_size_bytes=size_bytes,
            extraction_method='pymupdf',
        )
        session.add(run)
        await session.flush()

        try:
            inspection = self.analyzer.inspect(final_path)
            run.status = 'validated'
            run.page_count = inspection.page_count
            run.text_char_count = inspection.text_char_count
            run.pages_with_text = inspection.pages_with_text
            run.needs_ocr = inspection.needs_ocr
            failed_run_data.update({
                'page_count': inspection.page_count,
                'text_char_count': inspection.text_char_count,
                'pages_with_text': inspection.pages_with_text,
                'needs_ocr': inspection.needs_ocr,
            })

            if inspection.page_count == 0:
                raise SourceIngestionError('PDF has no pages')
            if inspection.file_hash != file_hash:
                raise SourceIngestionError('PDF changed during upload')

            chunks = self.analyzer.make_chunks(inspection)
            if not chunks:
                previous_chunk_id = await session.scalar(
                    select(SourceChunk.id).where(SourceChunk.source_id == source_id_value).limit(1)
                )
                if previous_chunk_id is not None:
                    raise SourceIngestionError(
                        'Replacement PDF has no searchable text. The current textbook was kept. '
                        'Run OCR and try again.'
                    )

            # Keep the active rows and PDF intact across requests and process
            # restarts. Only the explicit /embed operation may publish a candidate.
            indexed = await session.scalar(select(SourceChunk.id).where(
                SourceChunk.source_id == source_id,
                SourceChunk.embedding_status == "ready",
                SourceChunk.embedding.is_not(None),
            ).limit(1))
            previous = await pending_replacement(session, source_id)
            if previous is not None:
                previous.status = "superseded"
                previous.completed_at = datetime.now(timezone.utc)

            if indexed is not None:
                run.status = PENDING_REPLACEMENT
                run.metadata_json = {"base_revision": active_revision(source)}
            else:
                await self.install_pdf(session, source, run, inspection, chunks)
                failed_run_data.update(
                    sections_created=run.sections_created, chunks_created=run.chunks_created
                )
                if inspection.needs_ocr:
                    source.availability_status = source.ingestion_status = run.status = 'needs_ocr'
                elif chunks:
                    source.availability_status = 'chunked'
                    source.ingestion_status = run.status = 'chunked_embedding_pending'
                else:
                    source.availability_status = source.ingestion_status = run.status = 'text_extracted'
                run.completed_at = datetime.now(timezone.utc)
            # Build the response while a failure can still roll back the change.
            # A read after commit could incorrectly record a second, failed run.
            await session.flush()
            result = self._run_result(source, run)
            await session.commit()
            return result
        except Exception as exc:
            # Never commit derivative deletes or a partially built replacement.
            await session.rollback()

            failed_run = SourceIngestionRun(
                **failed_run_data,
                error_message=str(exc),
                completed_at=datetime.now(timezone.utc),
            )
            try:
                current_source = await self._lock_source(session, source_id_value)
                if current_source is None:
                    await session.rollback()
                else:
                    # An overlapping upload can have committed since our rollback.
                    if not (current_source.file_path or current_source.file_hash):
                        current_source.ingestion_status = 'failed'
                    session.add(failed_run)
                    await session.commit()
            except Exception:
                # Preserving the previous source/index is more important than
                # masking the original failure with an audit-write failure.
                await session.rollback()
            if isinstance(exc, SourceIngestionError):
                raise
            raise SourceIngestionError(str(exc)) from exc

    @staticmethod
    async def install_pdf(
        session: AsyncSession,
        source: Source,
        run: SourceIngestionRun,
        inspection: PDFInspection,
        chunks: list[ChunkExtract],
    ) -> list[SourceChunk]:
        """Replace derivatives inside the caller's transaction, under its source lock."""
        await session.execute(delete(SourceChunk).where(SourceChunk.source_id == source.id))
        await session.execute(delete(SourceSection).where(SourceSection.source_id == source.id))
        await session.execute(delete(SourcePage).where(SourcePage.source_id == source.id))

        for page in inspection.pages:
            session.add(SourcePage(
                source_id=source.id,
                page_number_pdf=page.page_number_pdf,
                page_label=page.page_label,
                printed_page=page.printed_page,
                text=page.text,
                text_hash=page.text_hash,
                char_count=page.char_count,
                has_text=page.has_text,
                extraction_method='pymupdf',
                metadata_json={'width': page.width, 'height': page.height},
            ))
        run.status = 'text_extracted'
        await session.flush()

        section_rows: dict[int, SourceSection] = {}
        for sec in inspection.sections:
            parent = section_rows.get(sec.parent_order_index) if sec.parent_order_index is not None else None
            row = SourceSection(
                source_id=source.id,
                parent_section_id=parent.id if parent else None,
                toc_level=sec.level,
                title=sec.title,
                start_page_pdf=sec.start_page_pdf,
                end_page_pdf=sec.end_page_pdf,
                order_index=sec.order_index,
            )
            session.add(row)
            await session.flush()
            section_rows[sec.order_index] = row
        run.sections_created = len(section_rows)

        rows = []
        for chunk in chunks:
            sec_row = section_rows.get(chunk.section_order_index) if chunk.section_order_index is not None else None
            rows.append(SourceChunk(
                source_id=source.id,
                section_id=sec_row.id if sec_row else None,
                chunk_index=chunk.chunk_index,
                section=sec_row.title[:300] if sec_row else None,
                page_pdf=chunk.page_pdf_start,
                page_pdf_end=chunk.page_pdf_end,
                page_print=chunk.page_print_start,
                page_print_end=chunk.page_print_end,
                content_type='main_text',
                text=chunk.text,
                text_hash=chunk.text_hash,
                char_count=chunk.char_count,
                embedding_status='pending',
                metadata_json={'ingestion_version': 'v0.7'},
            ))
        session.add_all(rows)
        run.chunks_created = len(rows)

        source.file_path = run.stored_file_path
        source.file_hash = inspection.file_hash
        source.page_count = inspection.page_count
        source.has_text_layer = inspection.has_text_layer
        source.text_char_count = inspection.text_char_count
        source.ingested_at = datetime.now(timezone.utc)
        metadata = dict(source.metadata_json or {})
        for key in ('embedding_provider', 'embedding_model', 'embedding_dim',
                    'embedding_production_quality'):
            metadata.pop(key, None)
        source.metadata_json = {
            **metadata,
            'pdf_metadata': inspection.metadata,
            'pages_with_text': inspection.pages_with_text,
            'ingestion_version': 'v0.7',
        }
        return rows

    async def status(self, session: AsyncSession, source_id: uuid.UUID) -> dict:
        # Use a single database snapshot so the status cannot combine the
        # active PDF before a switch with a run reported after the switch.
        pending = (
            select(SourceIngestionRun.id)
            .where(SourceIngestionRun.source_id == Source.id,
                   SourceIngestionRun.status == PENDING_REPLACEMENT)
            .correlate(Source).scalar_subquery()
        )
        row = (await session.execute(
            select(Source, SourceIngestionRun, pending)
            .outerjoin(SourceIngestionRun, SourceIngestionRun.source_id == Source.id)
            .where(Source.id == source_id)
            .order_by(SourceIngestionRun.started_at.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )).one_or_none()
        if row is None:
            raise SourceIngestionError('Source not found')
        source, run, pending_id = row
        return {
            'source_id': str(source.id),
            'source_key': source.source_key,
            'title': source.title,
            'availability_status': source.availability_status,
            'ingestion_status': source.ingestion_status,
            'file_path': source.file_path,
            'file_hash': source.file_hash,
            'page_count': source.page_count,
            'has_text_layer': source.has_text_layer,
            'text_char_count': source.text_char_count,
            'latest_run': None if run is None else self._run_only(run),
            'pending_run_id': str(pending_id) if pending_id else None,
        }

    @staticmethod
    def _run_only(run: SourceIngestionRun) -> dict:
        return {
            'run_id': str(run.id),
            'status': run.status,
            'original_filename': run.original_filename,
            'file_hash': run.file_hash,
            'file_size_bytes': run.file_size_bytes,
            'page_count': run.page_count,
            'text_char_count': run.text_char_count,
            'pages_with_text': run.pages_with_text,
            'sections_created': run.sections_created,
            'chunks_created': run.chunks_created,
            'needs_ocr': run.needs_ocr,
            'error_message': run.error_message,
            'started_at': run.started_at.isoformat() if run.started_at else None,
            'completed_at': run.completed_at.isoformat() if run.completed_at else None,
        }

    def _run_result(self, source: Source, run: SourceIngestionRun) -> dict:
        return {
            'source_id': str(source.id),
            'source_key': source.source_key,
            'title': source.title,
            'availability_status': source.availability_status,
            'ingestion_status': source.ingestion_status,
            'active_file_hash': source.file_hash,
            'has_text_layer': bool(run.pages_with_text),
            **self._run_only(run),
        }
