"""Launch the real EFT demo, optionally reusing existing model and CUDA libraries.

Remaining arguments are passed to `python -m coscene`; no synthetic delay is added.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--model-dir", type=Path)
    parser.add_argument("--cuda-lib-dir")
    parser.add_argument("--require-cuda", action="store_true")
    parser.add_argument("--cpu-only", action="store_true")
    parser.add_argument("--ort-threads", type=int)
    args, remaining = parser.parse_known_args()
    if args.cpu_only and args.require_cuda:
        parser.error("--cpu-only and --require-cuda are mutually exclusive")
    if args.ort_threads is not None and args.ort_threads < 1:
        parser.error("--ort-threads must be positive")
    import onnxruntime as ort
    if args.cpu_only or args.ort_threads:
        original_session = ort.InferenceSession
        def configured_session(*pos, **kw):
            if args.cpu_only:
                kw['providers'] = ['CPUExecutionProvider']
            if args.ort_threads:
                options = kw.get('sess_options') or ort.SessionOptions()
                options.intra_op_num_threads = args.ort_threads
                options.inter_op_num_threads = 1
                kw['sess_options'] = options
            return original_session(*pos, **kw)
        ort.InferenceSession = configured_session
    if args.cuda_lib_dir:
        ort.preload_dlls(directory=args.cuda_lib_dir)
    from coscene import embed
    from coscene import __main__ as entry
    if args.model_dir:
        embed.MODEL_DIR = args.model_dir.resolve()
    elif not list(embed.MODEL_DIR.rglob("w600k_*.onnx")):
        old = Path.home() / ".meshlens" / "models"
        if list(old.rglob("w600k_*.onnx")):
            embed.MODEL_DIR = old
    if args.require_cuda:
        original = entry.make_face
        def checked_face(cfg):
            face = original(cfg)
            if any("CUDAExecutionProvider" not in getattr(face, key).get_providers() for key in ("det", "rec")):
                raise RuntimeError("CUDA session unavailable; refusing to label CPU fallback as a GPU demo")
            return face
        entry.make_face = checked_face
    sys.argv = [sys.argv[0], "--scheduler", "eft", "--clip", "off", "--face", "insightface",
                "--captions", "off", "--llm", "off", *remaining]
    entry.main()


if __name__ == "__main__":
    main()
