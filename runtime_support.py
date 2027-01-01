"""Discover optional CUDA DLLs without changing the user's global PATH."""
import os
from pathlib import Path
import site
import sys
import threading

_LOCK = threading.Lock()
_HANDLES = {}


def register_cuda_dlls():
    if os.name != "nt":
        return []
    base = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    roots = [base / "tools" / "cuda", *map(Path, site.getsitepackages()),
             Path(site.getusersitepackages())]
    if os.environ.get("LIVEPOT_CUDA_DIR"):
        roots.insert(0, Path(os.environ["LIVEPOT_CUDA_DIR"]))
    found = []
    with _LOCK:
        for root in roots:
            for package in ("cublas", "cudnn", "cuda_runtime"):
                folder = root / "nvidia" / package / "bin"
                if folder.is_dir():
                    name = str(folder.resolve())
                    if name not in _HANDLES:
                        _HANDLES[name] = os.add_dll_directory(name)
                    found.append(name)
    return found
