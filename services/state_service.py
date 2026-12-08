from gres import Connection, scalar

from db import connection


class StateService:
    @staticmethod
    async def get(key: str) -> dict | None:
        async with connection() as conn:
            return await conn.fetch_optional('SELECT data FROM state WHERE key = $1', (key,), row=scalar(dict))

    @staticmethod
    async def set(key: str, data: dict) -> None:
        async with connection() as conn:
            await set_state(conn, key, data)


async def set_state(conn: Connection, key: str, data: dict) -> None:
    await conn.execute(
        'INSERT INTO state VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data',
        (key, data),
    )
