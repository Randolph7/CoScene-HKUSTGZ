"""Node configuration: CLI flags with environment-variable fallbacks."""
from __future__ import annotations

import argparse
import os
import socket
import uuid
from dataclasses import dataclass, field
from ipaddress import IPv4Network, ip_network
from pathlib import Path


@dataclass
class Config:
    name: str
    port: int
    media: list[Path]
    data_dir: Path
    clip_backend: str          # "off" (default, hybrid) | "clip" | "fake"
    clip_model: str
    clip_pretrained: str
    face_backend: str          # "insightface" | "fake" | "off"
    face_model: str            # buffalo_l (PC) | buffalo_s (Pi)
    face_threshold: float
    llm: str                   # "anthropic" | "ollama" | "off"
    llm_model: str
    ollama_url: str
    scan_interval: int
    batch_size: int
    peers: list[str] = field(default_factory=list)   # static peers when mDNS is blocked
    captions: str = "deepseek"  # deepseek | qwen | openai | claude | fake | off: vision API per photo
    caption_model: str = "deepseek-flash"
    ip: str = ""
    power: float = 1.0         # relative compute score advertised to peers
    offload: str = "auto"      # "auto" | "never": borrow a stronger peer's compute for indexing
    helper: bool = True        # accept indexing work from weaker peers
    offload_side: int = 800    # longest side of the downscaled image sent to a helper
    node_id: str = ""
    scheduler: str = "legacy"
    calibration_images: list[Path] = field(default_factory=list)
    demo_delay_ms: float = 0
    text_model_dir: Path | None = None
    text_cuda: bool = False
    text_subnet: IPv4Network | None = None

    @property
    def clip_id(self) -> str:
        if self.clip_backend == "off":
            return "off"
        if self.clip_backend == "fake":
            return "fake-clip"
        return f"openclip:{self.clip_model}:{self.clip_pretrained}"

    @property
    def face_id(self) -> str:
        if self.face_backend == "off":
            return "off"
        if self.face_backend == "fake":
            return "fake-face"
        return f"insightface:{self.face_model}"


def _ip_rank(ip: str) -> int:
    """Lower is better. Real home-LAN ranges first; VPN/proxy TUN (198.18/15), link-local, loopback last."""
    a, b = (int(x) for x in ip.split(".")[:2])
    if a == 127 or (a == 169 and b == 254) or (a == 198 and b in (18, 19)):
        return 9
    if a == 192 and b == 168:
        return 0
    if a == 10:
        return 1
    if a == 172 and 16 <= b <= 31:
        return 2      # often Docker/WSL/Hyper-V virtual adapters
    return 3


def lan_ip(override: str = "") -> str:
    """Best-effort LAN address. Proxies like Clash/V2Ray in TUN mode own the default route, so we
    collect every IPv4 address and prefer private LAN ranges over the default-route one."""
    if override:
        return override
    cands: set[str] = set()
    try:
        cands |= {ai[4][0] for ai in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    except OSError:
        pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))     # no packet is actually sent
        cands.add(s.getsockname()[0])
    except OSError:
        pass
    finally:
        s.close()
    return min(cands, key=_ip_rank) if cands else "127.0.0.1"


def detect_power() -> float:
    """Rough compute score: CPU cores, discounted on ARM boards (Pi, Jetson), boosted by a CUDA GPU.
    The GPU check asks onnxruntime (what actually runs the face models), so it works without torch.
    A desktop GPU (e.g. RTX 4060) adds 32; an embedded one (Jetson Nano) adds 8."""
    import platform
    arm = platform.machine().lower() in ("aarch64", "arm64", "armv7l", "armv6l")
    score = float(os.cpu_count() or 1) * (0.3 if arm else 1.0)
    cuda = False
    try:
        import onnxruntime as ort
        cuda = "CUDAExecutionProvider" in ort.get_available_providers()
    except Exception:
        pass
    if not cuda:
        try:
            import torch
            cuda = torch.cuda.is_available()
        except Exception:
            pass
    if cuda:
        score += 8 if arm else 32
    return round(score, 1)


def load() -> Config:
    env = os.environ.get
    p = argparse.ArgumentParser(description="CoScene node")
    p.add_argument("--name", default=env("COSCENE_NAME", socket.gethostname()))
    p.add_argument("--port", type=int, default=int(env("COSCENE_PORT", "8765")))
    p.add_argument("--media", action="append", default=None,
                   help="media folder to index (repeatable)")
    p.add_argument("--data", default=env("COSCENE_DATA", ""))
    p.add_argument("--clip", default=env("COSCENE_CLIP", "off"), choices=["off", "clip", "fake"],
                   help="local CLIP image search (off by default: captions from the API replace it)")
    p.add_argument("--captions", default=env("COSCENE_CAPTIONS", "deepseek"),
                   choices=["deepseek", "qwen", "openai", "claude", "fake", "off"],
                   help="describe photos + read slide text with a vision API "
                        "(deepseek: DEEPSEEK_API_KEY; qwen: DASHSCOPE_API_KEY; claude: ANTHROPIC_API_KEY; "
                        "openai: any compatible API via COSCENE_API_BASE + COSCENE_API_KEY)")
    p.add_argument("--caption-model", default=env("COSCENE_CAPTION_MODEL", ""),
                   help="default: deepseek-flash / qwen-vl-max / claude-opus-5-5")
    p.add_argument("--clip-model", default=env("COSCENE_CLIP_MODEL", "ViT-B-32"))
    p.add_argument("--clip-pretrained", default=env("COSCENE_CLIP_PRETRAINED", "laion2b_s34b_b79k"))
    p.add_argument("--face", default=env("COSCENE_FACE", "insightface"),
                   choices=["insightface", "fake", "off"])
    p.add_argument("--face-model", default=env("COSCENE_FACE_MODEL", "buffalo_l"))
    p.add_argument("--face-threshold", type=float, default=float(env("COSCENE_FACE_THRESHOLD", "0.40")))
    p.add_argument("--llm", default=env("COSCENE_LLM", "deepseek"),
                   choices=["deepseek", "qwen", "openai", "anthropic", "ollama", "off"])
    p.add_argument("--llm-model", default=env("COSCENE_LLM_MODEL", ""))
    p.add_argument("--ollama-url", default=env("COSCENE_OLLAMA_URL", "http://127.0.0.1:11434"))
    p.add_argument("--scan-interval", type=int, default=int(env("COSCENE_SCAN_INTERVAL", "300")))
    p.add_argument("--batch-size", type=int, default=int(env("COSCENE_BATCH", "8")))
    p.add_argument("--ip", default=env("COSCENE_IP", ""),
                   help="LAN IP to announce (auto-detected; set it if a VPN/proxy confuses detection)")
    p.add_argument("--power", type=float, default=float(env("COSCENE_POWER", "0")),
                   help="compute score advertised to peers (0 = auto-detect)")
    p.add_argument("--offload", default=env("COSCENE_OFFLOAD", "auto"), choices=["auto", "never"],
                   help="auto: send downscaled images to a stronger peer for indexing")
    p.add_argument("--no-helper", action="store_true",
                   help="don't accept indexing work from other nodes")
    p.add_argument("--offload-side", type=int, default=int(env("COSCENE_OFFLOAD_SIDE", "800")))
    p.add_argument("--peer", action="append", default=None,
                   help="static peer URL, e.g. http://192.168.1.20:8765 (repeatable)")
    p.add_argument("--scheduler", choices=["legacy", "eft"], default=env("COSCENE_SCHEDULER", "legacy"),
                   help="eft: demo v1 measured, single-slot face scheduling (requires --clip off)")
    p.add_argument("--calibration-image", action="append", default=[],
                   help="authorized representative image; repeatable; required for real EFT face calibration")
    p.add_argument("--demo-delay-ms", type=float, default=0,
                   help="synthetic service delay for --face fake --scheduler eft demonstrations only")
    p.add_argument("--text-model-dir", type=Path, help="enable peer OCR+BGE using these local ONNX weights")
    p.add_argument("--text-cuda", action="store_true", help="require CUDA for OCR+BGE")
    p.add_argument("--text-subnet", type=ip_network, help="limit text compute to this private IPv4 subnet and loopback")
    a = p.parse_args()
    if a.scheduler == "eft" and (a.clip != "off" or a.face == "off"):
        p.error("demo v1 EFT requires --clip off and --face fake or insightface")
    if not 0 <= a.demo_delay_ms <= 2000 or (a.demo_delay_ms and (a.face != "fake" or a.scheduler != "eft")):
        p.error("--demo-delay-ms requires fake EFT and must be between 0 and 2000")
    if a.batch_size < 1:
        p.error("--batch-size must be positive")
    if a.text_model_dir and (a.text_subnet is None or a.text_subnet.version != 4
                             or not any(a.text_subnet.subnet_of(ip_network(cidr))
                                        for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))):
        p.error("--text-model-dir requires a private IPv4 --text-subnet")

    media = a.media or [m for m in env("COSCENE_MEDIA", "").split(os.pathsep) if m]
    peers = a.peer or [x for x in env("COSCENE_PEERS", "").split(",") if x]
    data_dir = Path(a.data or Path("data") / a.name).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "thumbs").mkdir(exist_ok=True)

    defaults = {"anthropic": "claude-opus-5-5", "claude": "claude-opus-5-5", "ollama": "qwen2.5:7b",
                "deepseek": "deepseek-flash", "qwen": "qwen-plus"}
    llm_model = a.llm_model or defaults.get(a.llm, "")
    caption_model = a.caption_model or {**defaults, "qwen": "qwen-vl-max"}.get(a.captions, "")

    cfg = Config(
        name=a.name, port=a.port, media=[Path(m).expanduser().resolve() for m in media],
        data_dir=data_dir, clip_backend=a.clip, clip_model=a.clip_model,
        clip_pretrained=a.clip_pretrained, face_backend=a.face, face_model=a.face_model,
        face_threshold=a.face_threshold, llm=a.llm, llm_model=llm_model,
        ollama_url=a.ollama_url.rstrip("/"), scan_interval=a.scan_interval,
        batch_size=a.batch_size, peers=[x.rstrip("/") for x in peers], ip=a.ip,
        power=a.power or detect_power(), offload=a.offload, helper=not a.no_helper,
        offload_side=a.offload_side, captions=a.captions, caption_model=caption_model,
        scheduler=a.scheduler, calibration_images=[Path(x).resolve() for x in a.calibration_image],
        demo_delay_ms=a.demo_delay_ms,
        text_model_dir=a.text_model_dir, text_cuda=a.text_cuda, text_subnet=a.text_subnet,
    )
    id_file = data_dir / "node_id"
    if not id_file.exists():
        id_file.write_text(uuid.uuid4().hex)
    cfg.node_id = id_file.read_text().strip()
    return cfg
