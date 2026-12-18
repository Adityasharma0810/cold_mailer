"""Minimal, dependency-free GGUF header validator.

Reads the GGUF magic/version, key metadata and estimates parameter count from
the tensor table without loading the model.  It is the first gate for custom
GGUF files before the real llama-server load + test prompt.
"""
from __future__ import annotations

import os
import struct
from pathlib import Path
from typing import Any, BinaryIO

GGUF_MAGIC = b"GGUF"
_SCALAR_FORMATS = {
    0: ("<B", 1), 1: ("<b", 1), 2: ("<H", 2), 3: ("<h", 2), 4: ("<I", 4), 5: ("<i", 4),
    6: ("<f", 4), 7: ("<?", 1), 10: ("<Q", 8), 11: ("<q", 8), 12: ("<d", 8),
}
_GGML_TYPE_SIZES = {0: 4, 1: 2, 2: 18, 3: 20, 6: 22, 7: 24, 8: 34, 9: 24, 10: 26, 11: 30, 12: 20, 13: 20, 14: 22, 15: 28, 16: 26, 17: 28, 18: 26, 19: 30, 20: 24, 21: 22, 22: 24, 23: 28, 24: 24, 25: 26, 26: 26, 27: 22, 28: 24, 29: 32, 30: 30, 34: 40, 35: 36, 36: 32, 37: 32, 38: 40, 39: 38}


class GGUFError(ValueError):
    pass


class _Reader:
    def __init__(self, fh: BinaryIO, size: int, max_bytes: int = 64 * 1024 * 1024) -> None:
        self.fh = fh
        self.size = size
        self.read_bytes = 0
        self.max_bytes = max_bytes

    def read(self, n: int) -> bytes:
        if n < 0 or self.read_bytes + n > self.size or self.read_bytes + n > self.max_bytes:
            raise GGUFError("Unexpected end of GGUF header or header too large")
        data = self.fh.read(n)
        if len(data) != n:
            raise GGUFError("Truncated GGUF file")
        self.read_bytes += n
        return data

    def u32(self) -> int: return struct.unpack("<I", self.read(4))[0]
    def u64(self) -> int: return struct.unpack("<Q", self.read(8))[0]
    def i32(self) -> int: return struct.unpack("<i", self.read(4))[0]
    def string(self) -> str:
        n = self.u64()
        if n > 16 * 1024 * 1024:
            raise GGUFError("GGUF string too large")
        return self.read(n).decode("utf-8", errors="replace")

    def value(self, vtype: int, depth: int = 0) -> Any:
        if depth > 8:
            raise GGUFError("GGUF metadata nesting too deep")
        if vtype in _SCALAR_FORMATS:
            fmt, n = _SCALAR_FORMATS[vtype]
            return struct.unpack(fmt, self.read(n))[0]
        if vtype == 8:  # string
            return self.string()
        if vtype == 9:  # array
            atype = self.u32()
            count = self.u64()
            if count > 1_000_000:
                raise GGUFError("GGUF array too large")
            if atype in (0, 1) and count > 10_000:
                # tokenizer vocab arrays; keep just a summary
                total = 0
                fmt, n = _SCALAR_FORMATS[atype]
                for _ in range(count):
                    total += n
                if self.read_bytes + total > self.max_bytes:
                    raise GGUFError("GGUF tokenizer metadata too large")
                self.fh.seek(total, os.SEEK_CUR)
                self.read_bytes += total
                return f"<{count} items>"
            return [self.value(atype, depth + 1) for _ in range(count)]
        raise GGUFError(f"Unknown GGUF metadata value type {vtype}")


def inspect_gguf(path: str | os.PathLike[str], max_scan_bytes: int = 2 * 1024 ** 3) -> dict[str, Any]:
    p = Path(path)
    if not p.is_file():
        raise GGUFError("GGUF file does not exist")
    size = p.stat().st_size
    if size < 24:
        raise GGUFError("File is too small to be a GGUF model")
    with open(p, "rb") as fh:
        magic = fh.read(4)
        if magic != GGUF_MAGIC:
            raise GGUFError("Not a GGUF file (bad magic)")
        rest = fh.read(4)
        if len(rest) < 4:
            raise GGUFError("Truncated GGUF header")
        version = struct.unpack("<I", rest)[0]
        if version not in (1, 2, 3):
            raise GGUFError(f"Unsupported GGUF version {version}")
        r = _Reader(fh, size, max_scan_bytes)
        r.read_bytes = 8
        # v1 used 32-bit counts; v2+ uses 64-bit.
        if version == 1:
            tensor_count = struct.unpack("<I", r.read(4))[0]
            kv_count = struct.unpack("<I", r.read(4))[0]
        else:
            tensor_count = r.u64()
            kv_count = r.u64()
        if tensor_count > 1_000_000 or kv_count > 1_000_000:
            raise GGUFError("Implausible GGUF counts")
        meta: dict[str, Any] = {}
        for _ in range(min(kv_count, 20000)):
            key = r.string()
            vtype = r.u32()
            val = r.value(vtype)
            meta[key] = val
        arch = str(meta.get("general.architecture", "") or "")
        total_params = 0
        n_tensors = 0
        # Tensor info: name, n_dims, dims[n_dims], ggml_type, offset
        for _ in range(min(tensor_count, 200000)):
            try:
                _name = r.string()
                n_dims = r.u32()
                if n_dims > 8:
                    raise GGUFError("Bad tensor dimensions")
                dims = [r.u64() for _ in range(n_dims)]
                _ggml_type = r.u32()
                _offset = r.u64()
            except GGUFError:
                break
            prod = 1
            for d in dims:
                prod *= d
            total_params += prod
            n_tensors += 1
        name = meta.get("general.name") or p.stem
        return {
            "name": str(name),
            "architecture": arch,
            "version": version,
            "file_type": meta.get("general.file_type"),
            "quantization": _file_type_name(meta.get("general.file_type")),
            "context_length": _ctx(meta, arch),
            "embedding_length": meta.get(f"{arch}.embedding_length") if arch else None,
            "block_count": meta.get(f"{arch}.block_count") if arch else None,
            "tensor_count": int(tensor_count),
            "tensors_parsed": n_tensors,
            "params": int(total_params),
            "params_b": round(total_params / 1e9, 3) if total_params else None,
            "size_bytes": size,
            "size_gb": round(size / (1024 ** 3), 2),
            "has_tokenizer": any(k.startswith("tokenizer.") for k in meta),
            "metadata_keys": len(meta),
            "valid": True,
        }


def _ctx(meta: dict[str, Any], arch: str) -> int | None:
    for key in (f"{arch}.context_length", "general.context_length", "llama.context_length"):
        if key in meta and isinstance(meta[key], int):
            return int(meta[key])
    return None


def _file_type_name(ft: Any) -> str:
    return {
        0: "F32", 1: "F16", 2: "Q4_0", 3: "Q4_1", 7: "Q8_0", 8: "Q5_0", 9: "Q5_1",
        10: "Q2_K", 11: "Q3_K_S", 12: "Q3_K_M", 13: "Q3_K_L", 14: "Q4_K_S", 15: "Q4_K_M",
        16: "Q5_K_S", 17: "Q5_K_M", 18: "Q6_K",
    }.get(ft, "unknown")


def estimate_hf_params(repo_id: str, filename: str) -> float | None:
    """Best-effort parameter estimate from a filename such as 'Model-3B-Instruct-Q4_K_M.gguf'."""
    import re

    m = re.search(r"(\d+(?:\.\d+)?)\s*[bB](?![a-zA-Z])", filename)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d+)m(?![a-zA-Z])", filename.lower())
    if m:
        return round(float(m.group(1)) / 1000.0, 3)
    return None
