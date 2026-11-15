"""python -m coscene --name pc --media D:/Photos"""
from __future__ import annotations

import uvicorn

from . import config
from .captions import CaptionWorker, make_captioner
from .db import DB
from .embed import make_clip, make_face
from .indexer import Indexer
from .llm import Planner
from .mesh import Mesh
from .server import app, ctx


def main():
    cfg = config.load()
    ip = config.lan_ip(cfg.ip)
    print(f"[coscene] node '{cfg.name}' ({cfg.node_id[:8]}) data={cfg.data_dir}")
    print(f"[coscene] clip={cfg.clip_id} face={cfg.face_id} llm={cfg.llm}:{cfg.llm_model or '-'}")
    if not cfg.media:
        print("[coscene] no --media folders given: this node will only coordinate queries")

    ctx.cfg = cfg
    ctx.db = DB(cfg.data_dir / "index.db")
    ctx.clip = make_clip(cfg)
    ctx.face = make_face(cfg)
    ctx.text_compute = None
    if cfg.text_model_dir is not None and cfg.helper:
        from .text_compute import TextCompute
        ctx.text_compute = TextCompute(cfg.text_model_dir, cfg.text_cuda, activity=ctx.activity)
        print(f"[text] {ctx.text_compute.model} providers={ctx.text_compute.providers}")
    ctx.worker = ctx.coordinator = None
    if cfg.scheduler == "eft":
        from .pipeline import FacePipeline, Profile
        from .worker import Worker
        profile = Profile(FacePipeline(ctx.face, cfg.face_id, cfg.demo_delay_ms))
        # No indexer, query or helper can run until startup calibration completes.
        profile.calibrate(cfg.calibration_images)
        print(f"[eft] {profile.snapshot()}")
        ctx.worker = Worker(profile, cfg.node_id, helper=cfg.helper, activity=ctx.activity)
        ctx.db.check_models(cfg.clip_id, cfg.face_id + ":" + profile.pipeline.pipeline_id)
    else:
        ctx.db.check_models(cfg.clip_id, cfg.face_id)
    ctx.planner = Planner(cfg)
    ctx.indexer = Indexer(cfg, ctx.db, ctx.clip, ctx.face, ctx.text_compute, activity=ctx.activity)
    ctx.mesh = Mesh(cfg, ip, text_model=ctx.text_compute.model if ctx.text_compute else None)
    ctx.indexer.mesh = ctx.mesh
    if ctx.worker is not None:
        from .coordinator import Coordinator
        ctx.coordinator = Coordinator(cfg, ctx.db, ctx.worker, ctx.mesh)
        ctx.indexer.coordinator = ctx.coordinator
    print(f"[coscene] power={cfg.power} offload={cfg.offload} helper={cfg.helper}")

    captioner = make_captioner(cfg)
    if captioner is not None:
        ctx.captions = CaptionWorker(ctx.db, captioner)
        ctx.captions.start()
    print(f"[coscene] captions={cfg.captions}"
          f"{':' + cfg.caption_model if cfg.captions not in ('fake', 'off') else ''}")

    ctx.indexer.start()
    ctx.mesh.start()
    print(f"[coscene] open http://{ip}:{cfg.port} on your phone")
    try:
        uvicorn.run(app, host="0.0.0.0", port=cfg.port, log_level="warning", proxy_headers=False)
    finally:
        ctx.mesh.stop()
        if ctx.worker is not None:
            ctx.worker.close()


if __name__ == "__main__":
    main()
