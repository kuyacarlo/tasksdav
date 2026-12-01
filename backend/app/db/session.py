from collections.abc import AsyncGenerator

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.models import Base, GoogleAccount, User

settings = get_settings()
engine = create_async_engine(
    settings.async_database_url,
    echo=False,
    pool_pre_ping=True,
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

_schema_ready = False


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            text(
                "ALTER TABLE list_maps ADD COLUMN IF NOT EXISTS google_account_id "
                "INTEGER REFERENCES google_accounts(id) ON DELETE CASCADE"
            )
        )


async def _backfill_google_accounts(session: AsyncSession) -> None:
    """One-shot: users → google_accounts + list_maps.google_account_id."""
    result = await session.execute(select(User))
    for user in result.scalars():
        existing = (
            await session.execute(
                select(GoogleAccount).where(GoogleAccount.google_sub == user.google_sub)
            )
        ).scalar_one_or_none()
        if existing is None:
            existing = GoogleAccount(
                user_id=user.id,
                google_sub=user.google_sub,
                email=user.email,
                refresh_token_enc=user.refresh_token_enc,
            )
            session.add(existing)
            await session.flush()
        await session.execute(
            text(
                "UPDATE list_maps SET google_account_id = :aid "
                "WHERE user_id = :uid AND google_account_id IS NULL"
            ),
            {"aid": existing.id, "uid": user.id},
        )
    await session.commit()


async def ensure_schema() -> None:
    global _schema_ready
    if _schema_ready:
        return
    await init_db()
    async with SessionLocal() as session:
        await _backfill_google_accounts(session)
    _schema_ready = True


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    await ensure_schema()
    async with SessionLocal() as session:
        yield session
