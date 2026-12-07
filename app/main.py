import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from secrets import compare_digest

import httpx
from fastapi import FastAPI, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from app.bale import BaleClient, BaleError, Update
from app.config import Settings
from app.runtime import Runtime, event

MAX_UPDATE_BYTES = 131072


async def deliver(runtime):
    while True:
        try:
            delivered = await asyncio.to_thread(runtime.deliver_one)
        except Exception as error:
            event("outbox_worker_error", error_type=type(error).__name__)
            delivered = False
        if not delivered:
            await asyncio.sleep(0.5)


async def poll(runtime):
    offset = 0
    while True:
        try:
            entries = await asyncio.to_thread(runtime.bale.call, "getUpdates", {"offset": offset, "timeout": 20})
            for raw in entries:
                try:
                    update = Update.model_validate(raw)
                except ValidationError:
                    event("poll_invalid_update")
                    update_id = raw.get("update_id") if isinstance(raw, dict) else None
                    if type(update_id) is int:
                        offset = max(offset, update_id + 1)
                        continue
                    raise
                await asyncio.to_thread(runtime.update, update)
                offset = max(offset, update.update_id + 1)
            if not entries:
                await asyncio.sleep(0.2)
        except Exception as error:
            event("poll_failed", error_type=type(error).__name__)
            await asyncio.sleep(3)


def create_app(settings=None, *, engine=None, client=None, workers=True):
    settings = settings or Settings()
    secret = settings.webhook_secret.get_secret_value()
    if len(secret) < 32 or not secret.isascii() or not all(c.isalnum() or c in "-_" for c in secret):
        raise ValueError("WEBHOOK_SECRET must be a URL-safe random string of at least 32 characters")
    engine = engine if engine is not None else create_engine(settings.database_url, pool_pre_ping=True)

    @asynccontextmanager
    async def lifespan(app):
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logging.getLogger("httpx").setLevel(logging.WARNING)
        http = client if client is not None else httpx.Client(timeout=httpx.Timeout(30, connect=5))
        runtime = Runtime(engine, settings, BaleClient(settings.bale_token.get_secret_value(), http))
        app.state.runtime = runtime
        jobs = [asyncio.create_task(deliver(runtime))] if workers else []
        if workers and settings.update_mode == "polling":
            jobs.append(asyncio.create_task(poll(runtime)))
        try:
            yield
        finally:
            for job in jobs:
                job.cancel()
            for job in jobs:
                with suppress(asyncio.CancelledError):
                    await job
            if client is None:
                http.close()
            engine.dispose()

    app = FastAPI(title="Bale Feedback Bot", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT id FROM system_state WHERE id = 1")).scalar_one()
        except SQLAlchemyError:
            raise HTTPException(503, "database unavailable") from None
        return {"status": "ok"}

    @app.post("/webhook/{credential}", include_in_schema=False)
    async def webhook(credential: str, request: Request):
        if settings.update_mode != "webhook" or not compare_digest(credential.encode(), secret.encode()):
            raise HTTPException(404)
        chunks = bytearray()
        async for chunk in request.stream():
            chunks.extend(chunk)
            if len(chunks) > MAX_UPDATE_BYTES:
                raise HTTPException(413)
        try:
            update = Update.model_validate_json(chunks)
        except ValidationError:
            raise HTTPException(400, "invalid update") from None
        try:
            await asyncio.to_thread(request.app.state.runtime.update, update)
        except BaleError:
            raise HTTPException(503, "Bale temporarily unavailable") from None
        return {"ok": True}

    return app
