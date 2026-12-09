"""Run the installed Real-ESRGAN engine with bounded GPU frame batches."""

from __future__ import annotations

import argparse
import gc
import importlib.util
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from copy import copy
from pathlib import Path
from threading import Barrier, BrokenBarrierError

BATCH_SIZES = (1, 2, 4)
BATCH_UNSUPPORTED = 78


class UnsupportedBatchError(RuntimeError):
    pass


class _EngineReady(BaseException):
    pass


def _load_engine(script: Path, engine_args: list[str]):
    spec = importlib.util.spec_from_file_location("_doraemon_realesrgan", script)
    if spec is None or spec.loader is None:
        raise UnsupportedBatchError(f"Cannot import {script}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    original_argv = sys.argv
    sys.argv = [str(script), *engine_args]
    try:
        spec.loader.exec_module(module)
        entry = getattr(module, "main", None)
        factory = getattr(module, "RealESRGANer", None)
        if not callable(entry) or not callable(factory):
            raise UnsupportedBatchError("Installed script does not expose main and RealESRGANer")

        # The installed CLI selects the checkpoint's architecture inside main().
        def capture(*args, **kwargs):
            raise _EngineReady(factory(*args, **kwargs))

        module.RealESRGANer = capture
        try:
            entry()
        except _EngineReady as ready:
            return ready.args[0]
        finally:
            module.RealESRGANer = factory
    finally:
        sys.argv = original_argv
    return None


def _enhance_batch(engine, images, outscale: float, pool: ThreadPoolExecutor, torch):
    if len(images) == 1:
        return [engine.enhance(images[0], outscale=outscale)[0]]

    inputs = [None] * len(images)
    predictions = None
    stream = torch.cuda.current_stream(engine.device)

    def forward():
        nonlocal predictions
        if len({tuple(tensor.shape) for tensor in inputs}) != 1:
            raise UnsupportedBatchError("Prepared frames have different shapes")
        with torch.no_grad():
            predictions = engine.model(torch.cat(inputs, dim=0))
        if predictions.shape[0] != len(images):
            raise UnsupportedBatchError("The model did not return one prediction per frame")

    ready = Barrier(len(images), action=forward)

    def enhance(index):
        worker = None
        try:
            # Each copy keeps its own padding and image state while sharing the loaded model.
            worker = copy(engine)

            def process():
                if inputs[index] is not None or worker.img.ndim != 4 or worker.img.shape[0] != 1:
                    raise UnsupportedBatchError("Expected one untiled tensor per input frame")
                inputs[index] = worker.img
                ready.wait()
                worker.output = predictions[index : index + 1]

            worker.process = process
            with torch.cuda.stream(stream):
                image, _ = worker.enhance(images[index], outscale=outscale)
            if inputs[index] is None:
                raise UnsupportedBatchError("Installed enhance() does not use process()")
            return image
        except BaseException:
            ready.abort()
            raise
        finally:
            if worker is not None:
                worker.process = engine.process
                worker.img = worker.output = None

    jobs = []
    try:
        for index in range(len(images)):
            jobs.append(pool.submit(enhance, index))
        wait(jobs)
    except BaseException:
        ready.abort()
        raise
    inputs.clear()
    predictions = None
    for job in jobs:
        error = job.exception()
        if error is not None and not isinstance(error, BrokenBarrierError):
            raise error
    return [job.result() for job in jobs]


def _upscale_frames(engine, input_dir: Path, output_dir: Path, requested: int, outscale: float) -> None:
    import cv2
    import numpy as np
    import torch

    if torch.device(engine.device).type != "cuda":
        raise RuntimeError("Batch Real-ESRGAN requires a CUDA model")
    frames = sorted(input_dir.glob("frame_*.jpg"))
    torch.cuda.reset_peak_memory_stats(engine.device)
    print(f"[BATCH] requested={requested}; device={engine.device}; frames={len(frames)}", flush=True)
    started = time.monotonic()
    offset = 0
    limit = requested
    with ThreadPoolExecutor(max_workers=requested) as pool:
        while offset < len(frames):
            paths = frames[offset : offset + limit]
            images = []
            for path in paths:
                img = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_UNCHANGED)
                if img is None:
                    raise RuntimeError(f"Cannot decode frame: {path}")
                images.append(img)
            smaller = 0
            try:
                outputs = _enhance_batch(engine, images, outscale, pool, torch)
            except UnsupportedBatchError as exc:
                print(f"[WARNING] {exc}; continuing with single-frame CUDA inference", flush=True)
                limit = 1
                continue
            except torch.cuda.OutOfMemoryError:
                if len(paths) == 1:
                    raise
                smaller = limit // 2
            if smaller:
                gc.collect()
                torch.cuda.empty_cache()
                print(f"[WARNING] CUDA out of memory at batch={len(paths)}; retrying with batch={smaller}", flush=True)
                limit = smaller
                continue
            for path, image in zip(paths, outputs):
                ok, jpeg = cv2.imencode(".jpg", image)
                if not ok:
                    raise RuntimeError(f"Cannot encode upscaled frame: {path}")
                (output_dir / f"{path.stem}_out.jpg").write_bytes(jpeg.tobytes())
            offset += len(paths)
            del outputs

    elapsed = max(time.monotonic() - started, 0.001)
    peak = torch.cuda.max_memory_allocated(engine.device) / 1024**2
    print(
        f"[BATCH DONE] frames={offset}; batch_limit={limit}; {offset / elapsed:.2f} frames/s; CUDA peak={peak:.1f} MiB",
        flush=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch_size", type=int, choices=BATCH_SIZES[1:])
    parser.add_argument("script", type=Path)
    parser.add_argument("engine_args", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    frame_parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    frame_parser.add_argument("-i", type=Path, required=True)
    frame_parser.add_argument("-o", type=Path, required=True)
    frame_parser.add_argument("--outscale", type=float, required=True)
    paths, _ = frame_parser.parse_known_args(args.engine_args)

    original_path = sys.path[:]
    sys.path.insert(0, str(args.script.parent))
    try:
        engine = _load_engine(args.script, args.engine_args)
        if engine is None:
            print("[WARNING] No batch-compatible model factory was used; installed inference ran as-is", flush=True)
            return 0
        if not (
            getattr(engine, "tile_size", None) == 0
            and callable(getattr(engine, "enhance", None))
            and callable(getattr(engine, "process", None))
            and callable(getattr(engine, "model", None))
        ):
            raise UnsupportedBatchError("Installed RealESRGANer does not expose untiled frame processing")
        _upscale_frames(engine, paths.i, paths.o, args.batch_size, paths.outscale)
    except UnsupportedBatchError as exc:
        print(f"[WARNING] Batch inference unavailable: {exc}", flush=True)
        return BATCH_UNSUPPORTED
    finally:
        sys.path[:] = original_path
    return 0


if __name__ == "__main__":
    sys.exit(main())
