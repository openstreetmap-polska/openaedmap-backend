from gres import Connection, Pool, scalar

from db import pool


class StateService:
    @staticmethod
    async def get(key: str) -> dict | None:
        return await pool().fetch_optional(t'SELECT data FROM state WHERE key = {key}', row=scalar(dict))

    @staticmethod
    async def set(key: str, data: dict) -> None:
        await set_state(pool(), key, data)


async def set_state(db: Connection | Pool, key: str, data: dict) -> None:
    await db.execute(
        t'INSERT INTO state VALUES ({key}, {data}) ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data',
    )
