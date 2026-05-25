import asyncpg
from fastapi import Request


async def get_db(request: Request) -> asyncpg.Connection:
    """Acquire a connection from the app-level asyncpg pool."""
    async with request.app.state.db_pool.acquire() as conn:
        yield conn
