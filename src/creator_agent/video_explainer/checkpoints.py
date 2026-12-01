"""Human-readable JSON checkpoints, replaced only after a complete write."""

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def file_hash(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def signature(*inputs) -> str:
    encoded = json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    tmp = Path(temporary.name)
    try:
        with temporary as f:
            f.write(text)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write_json(path: Path, data: dict) -> None:
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def cached(path: Path, key: str) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"无法读取 {path}；请检查 JSON 或用 --from-stage 重做该阶段") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} 顶层必须是对象；请检查 JSON 或用 --from-stage 重做该阶段")
    return data if data.get("cache_key") == key else None
