"""Download the pinned BGE assets used by TextCompute and verify their SHA-256.

Existing files are checked, never silently replaced. RapidOCR carries its OCR
weights in its installed package; this script only prepares BGE.
"""
import argparse
import hashlib
import tempfile
from pathlib import Path

import httpx


REVISION = "fcecc3c5fef6becfa2b2bdda15c1c938857be534"
BASE_URL = f"https://huggingface.co/Xenova/bge-small-zh-v1.5/resolve/{REVISION}"
ASSETS = (
    ("onnx/model.onnx", "bge-small-zh.onnx", "69a0b846f4f116b5e6aabf9546ea6754d02264f3211a13a1bd69b31b8040749a"),
    ("tokenizer.json", "tokenizer.json", "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"),
)


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prepare(directory, verify_only=False):
    directory.mkdir(parents=True, exist_ok=True)
    with httpx.Client(follow_redirects=True, timeout=120) as client:
        for remote, name, expected in ASSETS:
            target = directory / name
            if not target.exists():
                if verify_only:
                    raise FileNotFoundError(target)
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False) as stream:
                        temporary = Path(stream.name)
                        with client.stream("GET", f"{BASE_URL}/{remote}") as response:
                            response.raise_for_status()
                            for chunk in response.iter_bytes(1024 * 1024):
                                stream.write(chunk)
                    if sha256(temporary) != expected:
                        raise ValueError(f"Downloaded SHA-256 mismatch: {name}")
                    # rename (instead of replace) also refuses an existing target on Windows.
                    temporary.rename(target)
                finally:
                    if temporary is not None and temporary.exists():
                        temporary.unlink()
            if sha256(target) != expected:
                raise ValueError(f"SHA-256 mismatch: {target}; preserve or move it before downloading again")
            print(f"OK {name} sha256={expected}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/models/text"))
    parser.add_argument("--verify-only", action="store_true", help="check existing files without downloading")
    args = parser.parse_args()
    prepare(args.output.resolve(), args.verify_only)


if __name__ == "__main__":
    main()
