"""Small reservation first, bounded streaming upload second; never decode in the API."""
import json
import asyncio

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .worker import AdmissionError


def install(app, ctx):
    def worker():
        if ctx.worker is None:
            raise HTTPException(404, "start with --scheduler eft to enable v2")
        return ctx.worker

    @app.exception_handler(AdmissionError)
    async def admission_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers={"Retry-After": "1"})

    async def bounded_body(request, limit):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                raise HTTPException(413, "request exceeds reserved byte budget")
            body.extend(chunk)
        return bytes(body)

    def token(request):
        return request.headers.get("X-Reservation-Token", "")

    @app.get("/api/v2/capabilities")
    def capabilities():
        return worker().capabilities()

    @app.get("/api/v2/load")
    def load():
        return worker().load()

    @app.get("/api/v2/review")
    def review():
        w = worker()
        return {"demo_version": "1.0", "capabilities": w.capabilities(), "load": w.load(),
                "tasks": ctx.coordinator.store.recent(),
                "limits": "Single face pipeline; small-sample calibration; no multi-GPU or cross-backend quality certification"}

    @app.post("/api/v2/reservations")
    async def reserve(request: Request):
        w = worker()
        try:
            spec = json.loads(await bounded_body(request, 16384))
            if not isinstance(spec, dict):
                raise ValueError()
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(422, "invalid reservation JSON")
        return w.reserve(spec)

    @app.post("/api/v2/tasks/{task_id}/input", status_code=202)
    async def upload(task_id: str, attempt: int, request: Request):
        w = worker()
        credential = token(request)
        spec = w.claim_upload(task_id, attempt, credential)
        try:
            raw = await asyncio.wait_for(bounded_body(request, spec["bytes"]), timeout=spec["upload_timeout_s"])
            return w.submit(task_id, attempt, credential, raw)
        except asyncio.TimeoutError:
            w.abort_upload(task_id, attempt, credential)
            raise HTTPException(408, "upload lease expired")
        except BaseException:
            w.abort_upload(task_id, attempt, credential)
            raise

    @app.get("/api/v2/tasks/{task_id}")
    def status(task_id: str, attempt: int, request: Request):
        return worker().status(task_id, attempt, token(request))

    @app.post("/api/v2/tasks/{task_id}/cancel")
    def cancel(task_id: str, attempt: int, request: Request):
        return worker().cancel(task_id, attempt, token(request))
