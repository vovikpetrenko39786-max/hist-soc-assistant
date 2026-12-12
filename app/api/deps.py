import secrets
from collections.abc import AsyncIterator

from fastapi import Header, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import SessionLocal


def check_library_admin(key: str | None, configured: str | None) -> None:
    if not configured or not configured.strip() or not configured.isascii():
        raise HTTPException(status_code=503, detail="ADMIN_API_KEY is not configured")
    if not key or not key.isascii() or not secrets.compare_digest(key, configured):
        raise HTTPException(status_code=401, detail="Invalid admin key")


def require_library_admin(x_admin_key: str | None = Header(default=None)) -> None:
    check_library_admin(x_admin_key, get_settings().admin_api_key)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
