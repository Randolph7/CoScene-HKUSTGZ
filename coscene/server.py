"""HTTP API. Every node serves the same API and web UI; whichever node the phone opens acts as
the coordinator for that query: it embeds the query once, fans out vectors to all peers, merges."""
from __future__ import annotations

import asyncio
import base64
import io
import re
import time
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path
from typing import List, Optional

import httpx
import numpy as np
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from PIL import Image, ImageOps, UnidentifiedImageError
from pydantic import BaseModel, Field

from .search import local_search
from .activity import Activity
from .text_compute import MAX_IMAGE_BYTES

STATIC = Path(__file__).parent / "static"


class Ctx:
    cfg = db = clip = face = indexer = mesh = planner = captions = None
    worker = coordinator = text_compute = None


ctx = Ctx()
ctx.activity = Activity()
app = FastAPI(title="CoScene")
# LAN-only toy: the UI served by one node reads face boxes from other nodes directly.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

from .api_v2 import install as install_v2
install_v2(app, ctx)


def models() -> dict:
    result = {"clip": ctx.cfg.clip_id, "face": ctx.cfg.face_id}
    if ctx.text_compute is not None:
        result["text"] = ctx.text_compute.model
    return result


COMPUTE = {"queue": 0, "served": 0}   # work this node does for weaker peers
TEXT_ACTIVE = 0
TEXT_PATH_LIMITS = {"/api/compute/text": MAX_IMAGE_BYTES + 65536, "/api/embeddings": 65536,
                    "/api/compute/photo": MAX_IMAGE_BYTES, "/api/asr": 1024 * 1024}


def info() -> dict:
    return {"id": ctx.cfg.node_id, "name": ctx.cfg.name, "url": ctx.mesh.self_url,
            "models": models(), "stats": ctx.db.stats(), "index": ctx.indexer.snapshot(),
            "llm": ctx.planner.enabled, "face_enabled": ctx.face is not None,
            "captions": {"model": ctx.cfg.captions if ctx.cfg.captions in ("fake", "off")
                         else f"{ctx.cfg.captions}:{ctx.cfg.caption_model}",
                         **(ctx.captions.status if ctx.captions else {"state": "off"})},
            "power": ctx.cfg.power, "helper": ctx.cfg.helper, "compute": COMPUTE, "monitor": True,
            "scheduler": {"mode": ctx.cfg.scheduler, "demo_version": "1.0",
                          "load": ctx.worker.load() if ctx.worker else None}}


def b64vec(v) -> str:
    return base64.b64encode(np.asarray(v, np.float32).tobytes()).decode()


@app.middleware("http")
async def admit_text_request(request, call_next):
    global TEXT_ACTIVE
    limit = TEXT_PATH_LIMITS.get(request.url.path)
    if request.method != "POST" or limit is None:
        return await call_next(request)
    if ctx.text_compute is None:
        return JSONResponse({"detail": "text compute is unavailable"}, status_code=503)
    if not ctx.cfg.helper:
        return JSONResponse({"detail": "this node does not accept work"}, status_code=403)
    try:
        client_ip = ip_address(request.client.host) if request.client else None
    except ValueError:
        client_ip = None
    if client_ip is None or not (client_ip.is_loopback or client_ip in ctx.cfg.text_subnet):
        return JSONResponse({"detail": "client is outside the text compute subnet"}, status_code=403)
    length = request.headers.get("content-length", "")
    if ("transfer-encoding" in request.headers or not length.isascii()
            or not length.isdecimal() or len(length) > 9):
        return JSONResponse({"detail": "Content-Length required"}, status_code=411)
    if int(length) > limit:
        return JSONResponse({"detail": "request too large"}, status_code=413)
    if TEXT_ACTIVE >= 4:
        return JSONResponse({"detail": "text compute queue is full"}, status_code=429,
                            headers={"Retry-After": "1"})
    TEXT_ACTIVE += 1
    COMPUTE["queue"] += 1
    try:
        response = await call_next(request)
        if response.status_code == 200:
            COMPUTE["served"] += 1
            print(f"[text] served {request.url.path} to {client_ip}", flush=True)
        return response
    finally:
        TEXT_ACTIVE -= 1
        COMPUTE["queue"] -= 1


_NODE_ID = re.compile(r"[0-9a-f]{8,64}")


def request_source(request) -> str:
    """Who sent this compute request: the sender's node id when it says so (X-CoScene-Node, sent by
    CoScene peers), else its IP. The id keeps two nodes on one machine apart on the dashboard;
    it is only used for attribution, never for admission."""
    sender = request.headers.get("x-coscene-node", "").strip().lower()
    if _NODE_ID.fullmatch(sender):
        return sender
    return request.client.host if request.client else ""


@app.post("/api/asr")
async def api_asr(request: Request):
    """Speech-to-text relay for boards (LAN only, size-limited by the guard above).
    A board without PSRAM (M5StickC) cannot hold its recording and a TLS session at the same
    time, so it posts the WAV here over plain HTTP and this node calls DeepSeek ASR. Only
    this one sentence of audio leaves the LAN, exactly as when the board calls it directly."""
    import os
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    if not key:
        raise HTTPException(503, "DEEPSEEK_API_KEY is not set on this node")
    wav = await request.body()
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post("https://api.deepseek.com/v1/tools/asr", headers={"Authorization": f"Bearer {key}"},
                              files={"file": ("speech.wav", wav, "audio/wav")})
    if r.status_code != 200:
        raise HTTPException(502, f"ASR HTTP {r.status_code}")
    return {"text": str(r.json().get("text") or "")}


@app.post("/api/compute/photo")
async def api_compute_photo(request: Request):
    """Lend compute to a model-less device (the ESP32 boards' SD cards): one raw JPEG in, every
    vector it needs out, as plain JSON numbers. The device stores them and answers
    /api/local/search itself; the photo is dropped here after the call."""
    if ctx.face is None or ctx.cfg.clip_id != "off":
        raise HTTPException(409, "needs a face model and --clip off")
    raw = await request.body()
    source = request_source(request)
    try:
        with Image.open(io.BytesIO(raw)) as original:
            if original.width * original.height > 40_000_000:
                raise ValueError("too many pixels")
            img = ImageOps.exif_transpose(original).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "invalid image") from exc

    def work():
        small = img.copy()
        small.thumbnail((1600, 1600))
        w, h = small.size
        with ctx.activity.track("face", source):
            faces = ctx.face.faces(small)
        buf = io.BytesIO()
        small.save(buf, "JPEG", quality=88)
        # a node started without --text-model-dir still serves faces; text fields are then empty
        text, vec = (ctx.text_compute.from_image(buf.getvalue(), source=source)
                     if ctx.text_compute is not None else ("", None))
        thumb = img.copy()
        thumb.thumbnail((480, 480))
        tb = io.BytesIO()
        thumb.save(tb, "JPEG", quality=80)
        r = lambda v: [round(float(x), 5) for x in v]
        return {"models": models(), "width": w, "height": h,
                "faces": [{"box": [round(float(x), 4) for x in b],     # already 0..1
                           "vec": r(e / max(np.linalg.norm(e), 1e-8))} for b, _, e in faces],
                "text": text, "text_vec": None if vec is None else r(vec),
                "thumb": base64.b64encode(tb.getvalue()).decode("ascii")}
    return await run_in_threadpool(work)


@app.post("/api/compute/text")
def api_compute_text(request: Request, text_model: str = Form(...), image: UploadFile = File(...)):
    """Recognize one image and return a compatible text embedding to a peer."""
    if text_model != ctx.text_compute.model:
        raise HTTPException(409, "text model mismatch")
    raw = image.file.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "image too large")
    try:
        text, vector = ctx.text_compute.from_image(raw, source=request_source(request))
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "invalid image") from exc
    return {"text": text, "vec": None if vector is None else base64.b64encode(vector.tobytes()).decode("ascii")}


class TextEmbeddingRequest(BaseModel):
    text: str = Field(min_length=1, max_length=8192)


@app.post("/api/embeddings")
def api_text_embedding(body: TextEmbeddingRequest, request: Request):
    text = body.text.strip()
    if not text:
        raise HTTPException(422, "text must contain non-whitespace characters")
    vector = ctx.text_compute.encode(text, source=request_source(request))
    return {"model": ctx.text_compute.model, "embedding": vector.tolist()}


@app.post("/api/compute/index")
async def api_compute_index(request: Request, clip_model: str = Form(...), face_model: str = Form(...),
                            images: List[UploadFile] = File(...)):
    """Lend compute: embed images for a weaker peer. Images live only in memory and are dropped
    after the call; only vectors and face boxes go back."""
    if ctx.worker is not None:
        raise HTTPException(426, "EFT nodes require v2 reservation before upload")
    if not ctx.cfg.helper:
        raise HTTPException(403, "this node does not accept work")
    if clip_model != ctx.cfg.clip_id or face_model != ctx.cfg.face_id:
        raise HTTPException(409, "model mismatch")
    imgs = [Image.open(io.BytesIO(await f.read())).convert("RGB") for f in images]
    source = request_source(request)
    COMPUTE["queue"] += len(imgs)
    try:
        def work():
            vecs = [None] * len(imgs)
            if ctx.clip is not None:
                with ctx.activity.track("clip", source, len(imgs)):
                    vecs = ctx.clip.images(imgs)
            out = []
            for img, v in zip(imgs, vecs):
                faces = []
                if ctx.face is not None:
                    with ctx.activity.track("face", source):
                        faces = ctx.face.faces(img)
                out.append({"clip": None if v is None else b64vec(v),
                            "faces": [{"box": list(b), "score": s, "emb": b64vec(e)} for b, s, e in faces]})
            return out
        items = await run_in_threadpool(work)
    finally:
        COMPUTE["queue"] -= len(imgs)
        del imgs
    COMPUTE["served"] += len(items)
    return {"items": items}


def day_ts(s: str | None) -> float | None:
    if not s:
        return None
    return datetime.strptime(s[:10], "%Y-%m-%d").timestamp()


FILLER = ("的照片", "的图片", "照片", "图片", "那一页", "那页", "有没有", "帮我找", "找一下", "找")
EN_STOP = {"the", "a", "an", "of", "in", "on", "at", "my", "me",
           "photo", "photos", "picture", "pictures"}


def split_keywords(q: str) -> list[str]:
    """No-LLM fallback: split a query into keywords on spaces / punctuation, drop filler words."""
    q = q.lower()
    for f in FILLER:
        q = q.replace(f, " ")
    out = []
    for w in re.split(r"[\s,，、。.;；:：!?！？/|]+", q):
        w = w.strip(".,!?;:，。！？；：\"'")
        if w and w not in EN_STOP:
            out.append(w)
    return out


# ======================================================================= peer-facing API
class LocalQuery(BaseModel):
    models: dict
    # typing.Optional/List (not `list[float] | None`): pydantic evaluates these at runtime,
    # and the Jetson Nano only gets Python 3.8
    clip_vec: Optional[List[float]] = None
    face_vec: Optional[List[float]] = None
    text_vec: Optional[List[float]] = None
    keywords: Optional[List[str]] = None
    face_threshold: float = 0.4
    date_from: Optional[float] = None
    date_to: Optional[float] = None
    limit: int = 60


@app.get("/api/info")
def api_info():
    return info()


@app.post("/api/local/search")
async def api_local_search(q: LocalQuery):
    mine = models()
    if q.clip_vec is not None and q.models.get("clip") != mine["clip"]:
        raise HTTPException(409, f"clip model mismatch: {mine['clip']}")
    if q.face_vec is not None and q.models.get("face") != mine["face"]:
        raise HTTPException(409, f"face model mismatch: {mine['face']}")
    text_vec = None
    text_model = q.models.get("text")
    if q.text_vec is not None:
        if len(q.text_vec) != 512 or not np.isfinite(q.text_vec).all():
            raise HTTPException(422, "invalid text embedding")
        text_vec = np.asarray(q.text_vec, dtype=np.float32)
    res = await run_in_threadpool(
        local_search, ctx.db, clip_vec=q.clip_vec, face_vec=q.face_vec, keywords=q.keywords,
        face_threshold=q.face_threshold, date_from=q.date_from, date_to=q.date_to, limit=q.limit,
        text_vec=text_vec, text_model=text_model)
    return {"results": res}


@app.get("/api/local/face/{fid}/vector")
def api_face_vector(fid: int):
    v = ctx.db.face_vec(fid)
    if v is None:
        raise HTTPException(404)
    return {"face_model": ctx.cfg.face_id, "vec": v.tolist()}


@app.get("/api/thumb/{pid}")
def api_thumb(pid: int):
    p = ctx.indexer.thumb_path(pid)
    if not p.exists():
        raise HTTPException(404)
    # Photo ids can be reused after deletions, so a thumbnail must never be cached by id alone:
    # "no-cache" makes the browser revalidate (FileResponse sends ETag / Last-Modified -> cheap 304).
    return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})


@app.get("/api/photo/{pid}")
def api_photo(pid: int):
    row = ctx.db.photo(pid)
    if not row or not Path(row["path"]).exists():
        raise HTTPException(404)
    path = Path(row["path"])
    if path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
        return FileResponse(path)
    img = ImageOps.exif_transpose(Image.open(path)).convert("RGB")   # HEIC/BMP -> JPEG for browsers
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return Response(buf.getvalue(), media_type="image/jpeg")


@app.get("/api/photo/{pid}/meta")
def api_photo_meta(pid: int):
    row = ctx.db.photo(pid)
    if not row:
        raise HTTPException(404)
    return {"id": pid, "name": Path(row["path"]).name, "taken_at": row["taken_at"],
            "width": row["width"], "height": row["height"],
            "caption": row["caption"], "tags": row["tags"], "slide_text": row["slide_text"],
            "ocr_text": ctx.db.photo_ocr(pid),
            "faces": [{"id": f["id"], "box": [f["x1"], f["y1"], f["x2"], f["y2"]]}
                      for f in ctx.db.faces_of(pid)]}


@app.post("/api/rescan")
def api_rescan():
    ctx.indexer.rescan()
    return {"ok": True, "index": ctx.indexer.snapshot()}


# ======================================================================= coordinator API
async def node_list(filter_ids: list[str] | None = None) -> list[dict]:
    me = {"id": ctx.cfg.node_id, "name": ctx.cfg.name, "url": "", "self": True,
          "clip": ctx.cfg.clip_id, "face": ctx.cfg.face_id,
          "text": ctx.text_compute.model if ctx.text_compute else None}
    nodes = [me] + [dict(p, self=False) for p in ctx.mesh.list()]
    if filter_ids:
        keep = set(filter_ids)
        nodes = [n for n in nodes if n["id"] in keep or n["name"] in keep]
    return nodes


# Peers that could not be reached recently are skipped instead of making every search wait for
# their timeout (mDNS can keep a dead node listed for a while, e.g. after its Wi-Fi dropped).
DEAD: dict[str, float] = {}       # node id -> time of the last failed connection
DEAD_FOR = 30.0                   # seconds a dead peer is skipped before we try it again
FANOUT_TIMEOUT = httpx.Timeout(8.0, connect=1.5)   # LAN: a live node accepts within milliseconds


async def fan_out(clip_vec, face_vec, date_from, date_to, node_filter=None, limit=60,
                  keywords=None, text_query=None) -> dict:
    body = {"models": models(),
            "clip_vec": None if clip_vec is None else np.asarray(clip_vec).tolist(),
            "face_vec": None if face_vec is None else np.asarray(face_vec).tolist(),
            "keywords": keywords or None,
            "face_threshold": ctx.cfg.face_threshold,
            "date_from": date_from, "date_to": date_to, "limit": limit}
    if ctx.text_compute is not None and text_query and text_query.strip():
        vector = await run_in_threadpool(ctx.text_compute.encode_query, text_query.strip())
        body["text_vec"] = vector.tolist()
    nodes = await node_list(node_filter)

    async def one(client, n):
        t0 = time.perf_counter()
        node = {"id": n["id"], "name": n["name"], "url": n["url"], "self": n["self"]}
        if not n["self"] and time.time() - DEAD.get(n["id"], 0) < DEAD_FOR:
            return node, [], 0, "offline (skipped)"
        try:
            if n["self"]:
                res = (await api_local_search(LocalQuery(**body)))["results"]
            else:
                r = await client.post(f"{n['url']}/api/local/search", json=body)
                if r.status_code == 409:
                    raise RuntimeError(r.json().get("detail", "model mismatch"))
                r.raise_for_status()
                res = r.json()["results"]
            err = None
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            DEAD[n["id"]] = time.time()
            res, err = [], str(e) or type(e).__name__
        except Exception as e:
            res, err = [], str(e) or type(e).__name__
        else:
            DEAD.pop(n["id"], None)
        ms = round((time.perf_counter() - t0) * 1000)
        return node, res, ms, err

    async with httpx.AsyncClient(timeout=FANOUT_TIMEOUT, trust_env=False) as client:
        outs = await asyncio.gather(*(one(client, n) for n in nodes))

    merged, report = [], []
    for node, res, ms, err in outs:
        report.append({**node, "count": len(res), "ms": ms, "error": err})
        for r in res:
            merged.append({**r, "node": node})
    if merged and merged[0]["kind"] == "date":
        merged.sort(key=lambda r: -r["taken_at"])
    else:
        merged.sort(key=lambda r: -r["score"])
    return {"results": merged[:limit], "nodes": report}


async def face_from_ref(node_id: str, face_id: int):
    if node_id == ctx.cfg.node_id:
        v = ctx.db.face_vec(face_id)
        if v is None:
            raise HTTPException(404, "face not found")
        return v
    peer = next((p for p in ctx.mesh.list() if p["id"] == node_id), None)
    if not peer:
        raise HTTPException(404, "node offline")
    async with httpx.AsyncClient(timeout=5, trust_env=False) as c:
        r = await c.get(f"{peer['url']}/api/local/face/{face_id}/vector")
    r.raise_for_status()
    d = r.json()
    if d["face_model"] != ctx.cfg.face_id:
        raise HTTPException(409, "face model mismatch between nodes")
    return np.asarray(d["vec"], np.float32)


async def face_from_upload(file: UploadFile):
    if ctx.face is None:
        raise HTTPException(400, "face search is disabled on this node")
    if ctx.worker is not None:
        from .pipeline import MAX_BYTES, canonical_image
        raw = await file.read(MAX_BYTES + 1)
        if not 0 < len(raw) <= MAX_BYTES:
            raise HTTPException(413, "query image must be between 1 byte and 8 MiB")
        def query_work():
            with Image.open(io.BytesIO(raw)) as original:
                if original.width * original.height > 40_000_000:
                    raise HTTPException(413, "query exceeds 40 megapixels")
                img, _ = canonical_image(original)
            return ctx.face.faces(img)
        faces = await run_in_threadpool(ctx.worker.run_query, query_work, len(raw))
    else:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(await file.read()))).convert("RGB")
        img.thumbnail((1280, 1280))
        faces = await run_in_threadpool(ctx.face.faces, img)
    if not faces:
        raise HTTPException(422, "no face found in the selfie")
    box, _, vec = max(faces, key=lambda f: (f[0][2] - f[0][0]) * (f[0][3] - f[0][1]))
    return vec


async def encode_text(q: str | None):
    if not q or not q.strip() or ctx.clip is None:
        return None
    return await run_in_threadpool(ctx.clip.text, q.strip())


@app.post("/api/search")
async def api_search(q: str = Form(""), keywords: str = Form(""), date_from: str = Form(""),
                     date_to: str = Form(""), nodes: str = Form(""), face_node: str = Form(""),
                     face_id: int = Form(0), limit: int = Form(60), selfie: Optional[UploadFile] = File(None)):
    """Unified search: any mix of text, keywords, selfie, face-reference (click a face), dates, devices.
    `keywords` (comma separated) is for terminals with preset buttons, e.g. "蛋糕,cake"."""
    face_vec = None
    if selfie is not None and selfie.filename:
        face_vec = await face_from_upload(selfie)
    elif face_node and face_id:
        face_vec = await face_from_ref(face_node, face_id)
    kws = [k.strip() for k in re.split(r"[,，、]", keywords) if k.strip()] or split_keywords(q)
    clip_vec = await encode_text(q)
    node_filter = [n for n in nodes.split(",") if n] or None
    out = await fan_out(clip_vec, face_vec, day_ts(date_from), day_ts(date_to), node_filter, limit,
                        keywords=kws, text_query=q)
    out["keywords"] = kws
    return out


@app.post("/api/ask")
async def api_ask(question: str = Form(...), selfie: Optional[UploadFile] = File(None), limit: int = Form(60)):
    has_selfie = selfie is not None and bool(selfie.filename)
    nodes = await node_list()
    names = [n["name"] for n in nodes]
    plan, llm_error = None, None
    if ctx.planner.enabled:
        try:
            plan = await run_in_threadpool(ctx.planner.plan, question, names, has_selfie)
        except Exception as e:      # no key / offline: degrade to plain keyword search
            llm_error = str(e)[:200]
    if plan is None:
        plan = {"reply": "", "semantic_query": question, "keywords": split_keywords(question),
                "date_from": "", "date_to": "", "nodes": [], "use_selfie": has_selfie}
    # A short query such as "Astronaut." can make the planner return keywords=[].
    # Keep the raw query as a fallback so we never turn it into an unfiltered dump.
    raw_kws = plan.get("keywords") or []
    if isinstance(raw_kws, str):
        raw_kws = [raw_kws]
    kws = [str(k).strip() for k in raw_kws if str(k).strip()]
    if not kws:
        kws = split_keywords(question)
    plan["keywords"] = kws
    if not str(plan.get("semantic_query") or "").strip():
        plan["semantic_query"] = question
    face_vec = await face_from_upload(selfie) if (has_selfie and plan.get("use_selfie")) else None
    clip_vec = await encode_text(plan.get("semantic_query"))
    out = await fan_out(clip_vec, face_vec, day_ts(plan.get("date_from")), day_ts(plan.get("date_to")),
                        plan.get("nodes") or None, limit, keywords=plan.get("keywords"),
                        text_query=plan.get("semantic_query"))
    out["plan"] = plan
    if llm_error:
        out["llm_error"] = llm_error
    return out


@app.get("/api/mesh")
async def api_mesh():
    peers = ctx.mesh.list()

    async def ping(c, p):
        try:
            r = await c.get(f"{p['url']}/api/info")
            r.raise_for_status()
            node = r.json()
            if (isinstance(node, dict) and node.get("id") == p["id"]
                    and isinstance(node.get("name"), str) and isinstance(node.get("models"), dict)):
                return {**node, "url": p["url"], "online": True}
        except (httpx.HTTPError, ValueError):
            pass
        return None

    async with httpx.AsyncClient(timeout=2, trust_env=False) as c:
        # httpx's timeout is per phase, so a slow board or a stale address could hold this list for
        # 5-9 s and the gallery (8 s budget) would show "disconnected". Cap each peer at 2.5 s total.
        async def capped(p):
            try:
                return await asyncio.wait_for(ping(c, p), 2.5)
            except asyncio.TimeoutError:
                return None
        others = await asyncio.gather(*(capped(p) for p in peers))
    me = {**info(), "url": "", "online": True, "self": True}
    nodes = {me["id"]: me}
    for node in others:
        if node is not None and node["id"] not in nodes:
            node["compatible"] = node["models"].get("clip") == ctx.cfg.clip_id
            nodes[node["id"]] = node
    return {"nodes": list(nodes.values())}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


def _label_sources(tasks):
    """Attach a human-readable source_label to activity records (EFT owner id, peer IP or local)."""
    from urllib.parse import urlsplit

    peers = ctx.mesh.list()
    by_id = {peer["id"]: peer["name"] for peer in peers}
    by_host, ids_by_host = {}, {}
    for peer in peers:
        host = urlsplit(peer["url"]).hostname
        if host:
            by_host.setdefault(host, set()).add(peer["name"])
            ids_by_host.setdefault(host, set()).add(peer["id"])

    local_sources = {None, ctx.cfg.node_id, "127.0.0.1", "::1", urlsplit(ctx.mesh.self_url).hostname}
    for task in tasks:
        source = task["source"]
        source_id = None
        if source in local_sources:
            label, source_id = f"{ctx.cfg.name} · 本机", ctx.cfg.node_id
        elif source in by_id:
            label, source_id = by_id[source], source
        elif len(by_host.get(source, ())) == 1:
            label, source_id = f"{next(iter(by_host[source]))} · {source}", next(iter(ids_by_host[source]))
        else:
            label = source or "未知设备"
        task.update(source_label=label, source_id=source_id)
    return tasks


@app.get("/api/monitor")
def api_monitor():
    activity = ctx.activity.snapshot()
    _label_sources(activity["active"] + activity["recent"])
    providers = ctx.text_compute.providers if ctx.text_compute is not None else {}
    return {
        "node": ctx.cfg.name,
        "sampled_at": time.time(),
        "active": activity["active"],
        "recent": activity["recent"],
        "ocr": {"enabled": bool(providers), "providers": {k: v for k, v in providers.items() if k != "bge"}},
        "bge": {"enabled": bool(providers), "providers": providers.get("bge", []),
                "model": ctx.text_compute.model if ctx.text_compute else None},
    }


@app.get("/monitor")
def monitor():
    return FileResponse(STATIC / "monitor.html")


_SYSSTATS = None


@app.get("/api/sysstats")
def api_sysstats():
    """CPU / memory / GPU utilisation of this host, sampled once a second (see sysstats.py)."""
    global _SYSSTATS
    if _SYSSTATS is None:
        from .sysstats import SysStats
        _SYSSTATS = SysStats().start()
    activity = ctx.activity.snapshot()
    totals = ctx.activity.totals_snapshot()
    _label_sources(activity["active"] + activity["recent"] + totals["flows"])
    face_providers = []
    for attr in ("det", "rec"):
        session = getattr(ctx.face, attr, None) if ctx.face is not None else None
        if session is not None and hasattr(session, "get_providers"):
            face_providers = session.get_providers()
            break
    return {"id": ctx.cfg.node_id, "node": ctx.cfg.name, "url": ctx.mesh.self_url,
            "sampled_at": time.time(), **_SYSSTATS.snapshot(),
            "active": activity["active"], "recent": activity["recent"],
            "active_tasks": len(activity["active"]), "totals": totals,
            "queue": {"compute_queue": COMPUTE["queue"], "served": COMPUTE["served"], "text_active": TEXT_ACTIVE,
                      "worker": ctx.worker.load() if ctx.worker else None},
            "backends": {"face": ctx.cfg.face_id, "face_providers": face_providers, "clip": ctx.cfg.clip_id,
                         "text": ctx.text_compute.providers if ctx.text_compute is not None else {},
                         "scheduler": ctx.cfg.scheduler, "offload": getattr(ctx.cfg, "offload", None),
                         "power": ctx.cfg.power}}


@app.get("/nodes")
def nodes_page():
    return FileResponse(STATIC / "nodes.html")
