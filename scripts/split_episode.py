"""Episode splitter: detect title cards in a multi-story video and cut it.

A downloaded Doraemon episode file (e.g. ``935.mp4``) usually contains two
stories (rarely three), each starting with a static title card held for ~6s.
This tool finds those cards WITHOUT OCR/AI, purely from vision statistics:

  0. Split memory (default on): the scan decodes video, so its cost tracks how
     much of the file it walks through. Every healthy split is therefore
     remembered as JSON under ``data/doraemon_split_memory/`` (one
     ``<episode>.json`` per episode plus a ``patterns.json`` summary), and
     later runs decode only the windows the memory predicts -- card #1 a
     couple of minutes in, the next card one story later -- in chunks that
     stop as soon as the card is complete. A 25-minute broadcast then costs
     a few hundred video-seconds instead of all of it. The windows only
     decide WHERE to look: the frame-accurate boundaries still come from
     steps 1-6 below, and a window with no card falls back to a scan from
     there to the end. ``--no-prior`` scans everything, ``--no-memory``
     keeps a run from recording, ``--memory-dir`` relocates the memory.
  1. Low-frequency scan (one sample every --interval seconds, default 0.5s),
     each sample reduced to a tiny grayscale signature.
  2. Find runs where every sample matches the run's FIRST sample (the anchor)
     at similarity >= --sim (default 0.999). A title card is a still image, so
     every frame is near-identical to the anchor; ordinary "static" anime
     shots (held cels, talking heads) still drift well below 0.999 over a
     multi-second run and are rejected. Comparing consecutive samples instead
     (the old approach) lets any slow-moving shot through.
  3. Reject runs that are black / near-solid color (fades, eyecatches).
  4. Check the run is entered/exited via an abrupt scene change.
  5. Refine each surviving run frame-by-frame (+-2s padding): the card's exact
     first/last frame is the strongest discontinuity (hard cut) on each side.
  6. Verify the card actually shows BIG TITLE TEXT (no OCR): on the card's
     middle frame, MSER components of character size are clustered into
     baseline-aligned lines; a title line is >=4 same-size components whose
     interiors are stroke-dense AND high-contrast, sitting in the TOP of the
     frame (line centre <=0.34H, title cards put their big text at the top),
     centred horizontally, reaching neither frame edge and wide enough to be
     a phrase. Static shots without title text (post-story bumpers, sponsor
     stills, held cels of characters) are dropped here; in --preview they are
     kept but labelled NOTEXT. --no-text-filter disables.
  7. Split points = the START of every title card INCLUDING the first one:
     story #1 begins at its card, and the OP/intro before it is discarded
     (--keep-intro keeps the old behavior of starting story #1 at 0:00).
  8. Output names come from the episode titles embedded in the filename:
     「ドラえもん 「A」「B」.mp4」 -> A.mp4 / B.mp4; falls back to <stem>_N
     when the title count doesn't match the episode count.
  9. Snap each story's END to the nearest black frame: for non-last stories
     the last black run (>=0.15s) at least 120s before the next title card.
     Black runs in the roughly two minutes nearest the
     card belong to sponsor/eyecatch transitions, not the story end; cutting
     there keeps that interstitial junk. When that window holds no black run
     (the two stories are packed back to back and the next card follows the
     story end within seconds), a fallback window runs up to the card and keeps
     only runs followed by >=1s of content, which rejects the card's own
     transition-in black. For the last story use the last black run 2~3 minutes
     before the video ends; the trailing black is the tail transition, and
     ED/preview interstitials after the story are excluded. "Black" covers both
     true black and an off-black FLAT solid (sources that render the gap as
     uniform dark gray). If no black run is found the original boundary is
     kept, and when that unsnapped story is the LAST one the confirm prompt
     offers a fix: it prints the hardest scene change inside the usual ~2min
     ED tail window (some episodes hard-cut straight into the ED, so there is
     no black to snap to) and accepts a manual end time (e.g. 22:49.95, or
     MM:SS / HH:MM:SS / seconds) instead of just y/N. END rows in the contact
     sheet show the last visible frame before the aligned black run
     (end_XX.jpg too).
  9b. The reference card WINS over black whenever it matches: the card that
     FOLLOWS each story is the same every week, so it doubles as a reference
     still — assets/end1.jpg is the 次回予告 card that opens right after story
     #1, assets/end2.jpg the ED's 原作 credit card after story #2. The tail of
     that story (END_REF_SEARCH_BACK seconds) is scanned frame by frame for the
     first frame matching the reference at --end-ref-sim (default 0.96; real
     hand-overs measure 0.98+), the matched similarity is printed, and the cut
     goes ON that frame so the frame before it (the story's real last picture)
     ends the episode. A story ends where that card begins, whereas black only
     sees a gap — which can also be a short black flash inside the story (a
     942 run cut 34s early that way). Black is the fallback when the story has
     no reference or nothing matches; --no-end-ref disables the reference.
     END rows for a reference-located story show the card itself (the
     operator's still) plus its similarity, so the cut can be eyeballed
     against the reference.
 10. Cut with ffmpeg (frame-accurate re-encode by default; --copy for fast
     keyframe-aligned stream copy). The re-encode uses a GPU encoder
     (nvenc/qsv/amf/videotoolbox) when one actually works on this machine —
     verified with a tiny probe encode — else falls back to libx264 (--cpu
     forces CPU). Frame decoding for detection likewise prefers hardware
     acceleration via OpenCV's FFmpeg backend (D3D11/DXVA on Windows).

Usage:
    uv run python scripts/split_episode.py input/935.mp4 --preview   # detect + report + images only
    uv run python scripts/split_episode.py input/935.mp4             # detect + cut + write 935_split.json
    uv run python scripts/split_episode.py input/935.mp4 --no-prior   # ignore the learned search windows
    uv run python scripts/split_episode.py input/935.mp4 --confirm   # detect + show contact sheet, y/n -> cut
    uv run python scripts/split_episode.py input/935.mp4 --confirm-anomaly
        # cut directly when the split looks healthy; only anomalies (title-card
        # count != 2, a story end not snapped to a black run, a story outside
        # 8~13 minutes) pop the contact sheet for a y/n decision
        # at either prompt you may instead type a new end time for the LAST
        # story (e.g. 22:49.95) when the story hard-cuts into the ED
    uv run python scripts/split_episode.py input/935.mp4 -o output --episodes 2 --copy

First run on a new source should always be --preview: it writes
``<output>/preview/candidate_XX.jpg`` and ``contact_sheet.jpg`` so you can
eyeball that the candidates really are title cards before cutting anything.

Re-running is cheap: when ``<stem>_split.json`` and every clip it names are
already on disk the split is skipped (no detection scan), and individual clips
that exist are not re-encoded. ``--force`` redoes both.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import cv2
import numpy as np

# --- tuning knobs (all overridable / verified via --preview) -----------------
SIG_SIZE = (96, 54)  # tiny grayscale signature for frame comparison
ANCHOR_SIM = 0.999  # every sample in a card run matches the run's first frame this closely
DIP_SIM = 0.995  # encoder "breathing" dips below ANCHOR_SIM tolerated down to this floor
MAX_DIP_RUN = 2  # ...for at most this many consecutive samples
MIN_CARD_DURATION = 5.0  # title card holds ~6s; ordinary static shots rarely hold 5s
REFINE_PAD = 2.0  # seconds to scan on each side of a candidate run
CUT_SIM = 0.9  # adjacent-frame sim below this at the boundary = hard scene cut
BLACK_MEAN = 12.0  # below -> black screen, reject
WHITE_MEAN = 243.0  # above -> washed-out solid, reject
SOLID_STD = 12.0  # below -> near-solid color frame, reject
# --- title-text verification (step 6; all fractions of frame height) --------
TEXT_CHAR_H_MIN = 0.03  # MSER component height range for "character" candidates
TEXT_CHAR_H_MAX = 0.25
TEXT_LINE_MIN = 4  # a title line needs at least this many same-size components
TEXT_DENSITY_MIN = 0.055  # mean interior stroke density of a real text line
TEXT_CONTRAST_MIN = 70.0  # median interior luma std of a line's glyphs: a real
# glyph mixes a bright stroke with a dark outline (~95-105 on these cards), while
# the flat-ish art clutter of an ordinary still (foliage, roof edges, faces)
# measures ~40 even though its interiors are edge-dense
TEXT_CY_MAX = 0.34  # the title's line centre must sit in the TOP third of the
# frame: a title card puts its big text at the top, whereas the text-like clutter
# of a mid-frame still (a held cel of characters in a yard) sits around the middle
TEXT_LINE_H_MIN = 0.12  # median char height of the TITLE line: real titles are
# ~0.17H; corner logos / mini-corner captions are ~0.08H and must not count
TEXT_CX_TOL = 0.15  # ...and the line is x-centred: titles are centred on the
# card, art clutter that clusters into glyph-sized boxes is not
TEXT_EDGE_MARGIN = 0.02  # a title line never touches the left / right frame edge
TEXT_SPAN_MIN = 0.20  # a title is a whole phrase, not a lone corner caption
TEXT_X_GAP_RATIO = 2.5  # max x-gap between consecutive glyphs, in median glyph widths
TEXT_BASELINE_TOL = 0.55  # max |cy - line baseline| in medians glyph heights

# --- episode end snapping (step 9) -------------------------------------------
# Non-last stories: the end black run must start at least two minutes before
# the next title card. Search through that cutoff and use the last qualifying
# run, but not before the earliest healthy story end (STORY_MIN_MINUTES), which
# guards against mid-story black frames. Sponsor cards / bumpers / the next
# story's transition-in occupy the roughly two minutes before the card, so
# black runs in that region must NOT be treated as the previous story's end.
# When that window holds no black run the stories are packed back to back: the
# story-end black sits only a few seconds before the next card, with just the
# next story's corner caption in between. The fallback then searches the whole
# span up to the card but keeps only runs FOLLOWED by at least
# END_BLACK_FALLBACK_GAP seconds of content — the card's own transition-in black
# runs straight into the card, so that rule rejects it.
END_BLACK_BEFORE_CARD_MIN = 120.0
END_BLACK_FALLBACK_GAP = 1.0
# Last story: same idea against the video tail — the end black run must sit
# 2~3 minutes before the video ends. The trailing seconds of black are the
# transition into the tail; ED/preview interstitials after the story are cut.
END_BLACK_BEFORE_END_MIN = 120.0
END_BLACK_BEFORE_END_MAX = 180.0
END_BLACK_MIN_RUN = 0.15  # ignore sub-0.15s black flickers
# Some sources render the inter-story gap as a flat dark gray (every pixel
# identical, mean ~40) instead of true black. That frame marks the story end
# just as well as pure black does, so a dark FLAT frame counts as black.
BLACK_SOLID_MEAN = 60.0
# End preview frame (contact sheet END rows / end_XX.jpg): the literal frame
# before the black run is often a dark fade-out tail (mean barely above the
# black threshold), which is uninformative to eyeball. Walk back up to 2s to
# the last clearly visible content frame instead. The CUT point is unaffected.
END_PREVIEW_MIN_MEAN = 35.0
END_PREVIEW_MAX_BACKTRACK = 2.0
# Last story that hard-cuts into the ED (no black run anywhere): the tail
# (ED + 次回予告 + sponsor bumpers) stays ~2 minutes on this broadcast, so the
# story/ED boundary sits 120~135s before the video end. Only used to print a
# hint for the operator — a cut candidate must be at least this much of a
# scene change (frame-to-frame similarity) to be worth suggesting.
END_TAIL_HINT_MIN = 120.0
END_TAIL_HINT_MAX = 135.0
END_TAIL_CUT_SIM_MAX = 0.80

# --- end fallback: reference end stills (step 9b) ----------------------------
# Some episodes hand the last story frame straight to the next card with no
# black run to snap to (hard cut, or a gap shorter than END_BLACK_MIN_RUN), so
# step 9 finds nothing and the boundary would keep the following interstitial.
# The hand-over card is identical every week, so a still of it marks the story
# end just as well: assets/end1.jpg is the 次回予告 card that opens right after
# story #1, assets/end2.jpg the ED's 原作 credit card that opens right after
# story #2. The cut goes ON the matching frame, which leaves the story's real
# last picture (the frame before it) as the episode's final frame.
END_REF_DIR = Path(__file__).resolve().parents[1] / "assets"
END_REF_NAME = re.compile(r"end(\d+)\.(?:jpe?g|png)$", re.IGNORECASE)
# Real hand-overs measure ~0.985+; an ordinary bright/bluish scene peaks around
# 0.95, so the threshold sits clear of both.
END_REF_MIN_SIM = 0.96
END_REF_HOLD = 0.2  # the card is a still: the match must survive this long
END_REF_HOLD_SLACK = 0.02  # dips tolerated while the card's own text animates in
END_REF_SEARCH_BACK = 210.0  # scan this much story tail before the boundary


# --- anomaly gate for --confirm-anomaly --------------------------------------
# A normal broadcast episode: 2 title cards (2 stories), every story end
# snapped to a black run, and each story runs 8~13 minutes. Anything else is
# worth a human glance (contact sheet + y/n) before cutting.
EXPECTED_TITLE_CARDS = 2
STORY_MIN_MINUTES = 8.0
STORY_MAX_MINUTES = 13.0

# --- split memory: search windows learned from previous episodes --------------
# The low-frequency scan decodes video, so its cost is proportional to how much
# of the file it walks through -- a whole 25-minute broadcast on every run. But
# each week's episode has the same skeleton: card #1 a couple of minutes in
# (right after the OP), then the next card one story later (8~13 min). Every
# finished healthy split is therefore remembered as JSON under MEMORY_DIR, and
# later runs decode only the windows the memory predicts, stopping as soon as
# the card is complete. The windows decide WHERE to look, never the boundary:
# the frame-accurate times still come from the real cut detection.
MEMORY_DIR = Path(__file__).resolve().parents[1] / "data" / "doraemon_split_memory"
PATTERNS_NAME = "patterns.json"  # memory summary written next to the per-episode records
PRIOR_PAD = 30.0  # seconds of slack padded on both sides of a learned window
PRIOR_MIN_WINDOW = 120.0  # a learned window is never narrower than this
PRIOR_MIN_SAMPLES = 5  # fewer remembered episodes -> keep the structural defaults
DEFAULT_FIRST_CARD = (40.0, 160.0)  # card #1 (after the OP) on an unknown source
DEFAULT_CARD_GAP = (STORY_MIN_MINUTES * 60.0, STORY_MAX_MINUTES * 60.0 + 60.0)
SCAN_CHUNK = 60.0  # seconds of video decoded before an early-exit window re-checks


@dataclass
class Sample:
    t: float
    sig: np.ndarray
    mean: float
    std: float


@dataclass
class Candidate:
    """A refined title-card candidate, times in seconds."""

    start: float
    end: float
    duration: float
    similarity: float  # min similarity vs the run's anchor frame
    abrupt_start: bool
    abrupt_end: bool
    ref_sig: np.ndarray = field(repr=False)  # signature at card middle
    has_title_text: bool = True  # step-6 check; default keeps hand-built cards

    @property
    def score(self) -> float:
        s = self.duration
        if self.abrupt_start:
            s *= 1.2
        if self.abrupt_end:
            s *= 1.1
        return s


@dataclass
class EndRefResult:
    """Where a reference end still was found in a story tail (step 9b).

    ``hit_frame`` is the first frame at or above the similarity threshold that
    survives the hold — the story's cut point. ``best_*`` is the window's peak,
    so a near miss (0.95 vs the 0.96 threshold) can be told apart from "the
    card is not in this window at all" when reporting.
    """

    hit_frame: int | None = None
    hit_sim: float = 0.0
    best_frame: int | None = None
    best_sim: float = 0.0


def fmt_time(t: float) -> str:
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def similarity(a: np.ndarray, b: np.ndarray) -> float:
    return 1.0 - float(np.mean(cv2.absdiff(a, b))) / 255.0


def open_capture(video: Path) -> cv2.VideoCapture:
    """Open the video, preferring GPU (hardware) decode when available.

    OpenCV's FFmpeg backend can offload H.264 decode to the GPU (D3D11/DXVA
    on Windows). Probe one frame; if hardware decode fails for any reason,
    fall back to plain software decoding.
    """
    try:
        cap = cv2.VideoCapture(str(video), cv2.CAP_FFMPEG, [cv2.CAP_PROP_HW_ACCELERATION, cv2.VIDEO_ACCELERATION_ANY])
        if cap.isOpened() and cap.grab():
            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            return cap
        cap.release()
    except Exception:
        pass
    return cv2.VideoCapture(str(video))


def scan_samples(
    cap: cv2.VideoCapture, fps: float, interval: float, t0: float = 0.0, t1: float | None = None
) -> list[Sample]:
    """Decode one frame every ``interval`` seconds in ``[t0, t1]``.

    Frames in between are ``grab``-skipped (still decoded, but not converted),
    so the cost is proportional to the SPAN of video scanned -- which is exactly
    what the learned search windows (see ``SplitPrior``) shrink.
    """
    step = max(1, round(fps * interval))
    f0 = max(0, int(round(t0 * fps)))
    f1 = None if t1 is None else int(round(t1 * fps))
    samples: list[Sample] = []
    cap.set(cv2.CAP_PROP_POS_FRAMES, f0)
    idx = f0  # frame index of the sample about to be read
    while f1 is None or idx <= f1:
        ok, frame = cap.read()
        if not ok or frame is None:
            return samples
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        sig = cv2.resize(gray, SIG_SIZE, interpolation=cv2.INTER_AREA)
        samples.append(Sample(t=idx / fps, sig=sig, mean=float(sig.mean()), std=float(sig.std())))
        idx += step
        for _ in range(step - 1):
            if not cap.grab():
                return samples
        if len(samples) % 500 == 0:
            print(f"  扫描中... {fmt_time(idx / fps)}", file=sys.stderr)
    return samples


def find_stable_runs(samples: list[Sample], anchor_sim: float, min_duration: float) -> list[tuple[int, int, float]]:
    """Return ``(start_idx, end_idx, min_anchor_sim)`` runs of static samples.

    Every sample in a run is compared against the run's FIRST sample (the
    anchor), not its predecessor: a title card is a still image, so all its
    frames sit in a tight band (~0.9995+) against the anchor, while ordinary
    static-looking anime shots (held cels, blinking characters, background
    scroll) drift away from the anchor over seconds even though each
    consecutive pair looks similar. x264 rate-control "breathing" causes
    isolated dips, so up to MAX_DIP_RUN consecutive samples in
    [DIP_SIM, anchor_sim) are tolerated without ending the run (they just
    don't count toward min_anchor_sim). A run qualifies when it lasts
    >= min_duration.
    """
    runs: list[tuple[int, int, float]] = []
    start: int | None = None
    min_sim = 1.0
    dip_run = 0

    def close(a: int, b: int) -> None:
        if samples[b].t - samples[a].t >= min_duration:
            runs.append((a, b, min_sim))

    for i in range(1, len(samples)):
        if start is None:
            # a run opens on a near-identical consecutive pair
            if similarity(samples[i - 1].sig, samples[i].sig) >= anchor_sim:
                start = i - 1
                min_sim = 1.0
                dip_run = 0
            continue
        sim = similarity(samples[start].sig, samples[i].sig)
        if sim >= anchor_sim:
            min_sim = min(min_sim, sim)
            dip_run = 0
        elif sim >= DIP_SIM and dip_run < MAX_DIP_RUN:
            dip_run += 1  # tolerated breathing; run continues
        else:
            close(start, i - 1)
            start = None
            dip_run = 0
    if start is not None:
        close(start, len(samples) - 1)
    return runs


def is_black_or_solid(samples: list[Sample], a: int, b: int) -> bool:
    mid = samples[(a + b) // 2]
    return mid.mean < BLACK_MEAN or mid.mean > WHITE_MEAN or mid.std < SOLID_STD


def read_frame_at(cap: cv2.VideoCapture, frame_no: int) -> tuple[bool, np.ndarray | None]:
    cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no)
    ok, frame = cap.read()
    return (ok, frame if ok else None)


def find_cut_frame(cap: cv2.VideoCapture, fps: float, t0: float, t1: float) -> tuple[int, float]:
    """Return ``(frame, sim)`` of the largest discontinuity in ``[t0, t1]``.

    The cut frame is the FIRST frame after the transition, i.e. the first
    frame of the new shot. ``sim`` is the adjacent-frame similarity at that
    point (low = hard cut).
    """
    f0 = max(0, int(t0 * fps))
    f1 = max(f0 + 1, int(t1 * fps))
    cap.set(cv2.CAP_PROP_POS_FRAMES, f0)
    ok, frame = cap.read()
    if not ok:
        return f0, 1.0
    prev = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), SIG_SIZE, interpolation=cv2.INTER_AREA)
    best_f, best_sim = f0, 1.0
    for f in range(f0 + 1, f1 + 1):
        ok, frame = cap.read()
        if not ok:
            break
        sig = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), SIG_SIZE, interpolation=cv2.INTER_AREA)
        sim = similarity(prev, sig)
        if sim < best_sim:
            best_f, best_sim = f, sim
        prev = sig
    return best_f, best_sim


def refine_candidate(
    cap: cv2.VideoCapture,
    fps: float,
    samples: list[Sample],
    a: int,
    b: int,
    anchor_sim_min: float,
    pad: float,
    min_duration: float,
) -> Candidate | None:
    """Frame-precise card boundaries via the hard cuts bracketing the card.

    Instead of matching frames against a reference (fragile under x264
    flicker), find the strongest discontinuity within +-pad of each coarse
    boundary: the card's first frame is the frame right after the incoming
    cut, its last frame is the one right before the outgoing cut. If a side
    has no abrupt transition (fade, or card touches the video edge), fall
    back to the coarse 0.5s-resolution boundary.
    """
    approx_start, approx_end = samples[a].t, samples[b].t

    cut_in, sim_in = find_cut_frame(cap, fps, approx_start - pad, approx_start + 1.0)
    cut_out, sim_out = find_cut_frame(cap, fps, approx_end - 1.0, approx_end + pad)

    abrupt_start = sim_in < CUT_SIM
    abrupt_end = sim_out < CUT_SIM
    start_f = cut_in if abrupt_start else round(approx_start * fps)
    end_f = cut_out if abrupt_end else round(approx_end * fps)  # exclusive
    if end_f <= start_f:
        return None
    duration = (end_f - start_f) / fps
    if duration < min_duration * 0.75:
        return None
    return Candidate(
        start=start_f / fps,
        end=end_f / fps,
        duration=duration,
        similarity=round(anchor_sim_min, 4),
        abrupt_start=abrupt_start,
        abrupt_end=abrupt_end,
        ref_sig=samples[(a + b) // 2].sig,
    )


def _mser_char_boxes(gray: np.ndarray) -> list[tuple[int, int, int, int]]:
    """Character-size MSER components (both polarities), IoU-deduped."""
    h, w = gray.shape
    boxes = []
    for g in (gray, 255 - gray):
        mser = cv2.MSER_create(delta=5, min_area=int(gray.size * 0.00008), max_area=int(gray.size * 0.02))
        _, bbs = mser.detectRegions(g)
        boxes.extend(map(tuple, bbs))
    boxes.sort(key=lambda b: b[2] * b[3], reverse=True)
    kept: list[tuple[int, int, int, int]] = []
    for b in boxes:
        x, y, bw, bh = b
        if not (TEXT_CHAR_H_MIN <= bh / h <= TEXT_CHAR_H_MAX and 0.12 <= bw / bh <= 1.5):
            continue
        if any(
            (max(0, min(x + bw, X + W) - max(x, X)) * max(0, min(y + bh, Y + H) - max(y, Y)))
            > 0.65 * min(bw * bh, W * H)
            for (X, Y, W, H) in kept
        ):
            continue
        kept.append(b)
    return kept


def _cluster_lines(boxes: list[tuple[int, int, int, int]]) -> list[list[tuple[int, int, int, int]]]:
    """Greedy 1-D sweep: assign boxes to x-contiguous, baseline-aligned lines.

    A box joins an open line when it starts within TEXT_X_GAP_RATIO medians
    glyph widths of that line's right edge AND its vertical center sits within
    TEXT_BASELINE_TOL median glyph heights of that line's baseline; otherwise
    it opens a new line. Closest baseline wins.
    """
    lines: list[list[tuple[int, int, int, int]]] = []
    for b in sorted(boxes, key=lambda b: b[0]):
        x, y, w, h = b
        cy = y + h / 2
        best, best_dy = -1, 0.0
        for i, line in enumerate(lines):
            mh = float(np.median([q[3] for q in line]))
            mw = float(np.median([q[2] for q in line]))
            right = max(q[0] + q[2] for q in line)
            base = float(np.median([q[1] + q[3] / 2 for q in line]))
            if x - right > TEXT_X_GAP_RATIO * mw or abs(cy - base) > TEXT_BASELINE_TOL * mh:
                continue
            if best < 0 or abs(cy - base) < best_dy:
                best, best_dy = i, abs(cy - base)
        if best < 0:
            lines.append([b])
        else:
            lines[best].append(b)
    return lines


def _baseline_lines(boxes: list[tuple[int, int, int, int]]) -> list[list[tuple[int, int, int, int]]]:
    """Cluster char boxes into baseline-aligned lines (union-find + sweep).

    The union-find pass only pre-buckets boxes by compatible height and
    vertical overlap; it is transitive, so a title's glyphs can chain into
    background art of a similar glyph height. Measuring baseline spread on
    that bucketed group therefore says nothing about the title — each bucket
    is swept into real lines first, and only those lines are validated.
    """
    n = len(boxes)
    parent = list(range(n))

    def find(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for i in range(n):
        xi, yi, wi, hi = boxes[i]
        for j in range(i + 1, n):
            xj, yj, wj, hj = boxes[j]
            if abs(hi - hj) > 0.35 * min(hi, hj):
                continue
            if min(yi + hi, yj + hj) - max(yi, yj) < 0.45 * min(hi, hj):
                continue
            parent[find(i)] = find(j)

    groups: dict[int, list] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(boxes[i])

    lines: list[list[tuple[int, int, int, int]]] = []
    for g in groups.values():
        if len(g) < TEXT_LINE_MIN:
            continue
        for line in _cluster_lines(g):
            if len(line) < TEXT_LINE_MIN:
                continue
            med_h = float(np.median([b[3] for b in line]))
            if np.array([b[1] + b[3] / 2 for b in line]).std() > 0.55 * med_h:
                continue
            lines.append(sorted(line, key=lambda b: b[0]))
    return lines


def _interior_roi(box: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Inner rectangle of a glyph box, excluding a boundary ring.

    Text strokes criss-cross the character interior; a blob's outline only
    lives at its boundary, so blob interiors are nearly edge-free. The same
    ring is skipped for both the stroke-density and the contrast measure so
    neither counts the outline itself as evidence.
    """
    x, y, w, h = box
    r = int(min(w, h) * 0.18)
    return x + r, y + r, x + w - r, y + h - r


def _interior_stroke_density(edges: np.ndarray, box: tuple[int, int, int, int]) -> float:
    """Edge density inside a box EXCLUDING a boundary ring.

    Text strokes criss-cross the character interior; a blob's outline only
    lives at its boundary, so blob interiors are nearly edge-free.
    """
    x0, y0, x1, y1 = _interior_roi(box)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    roi = edges[y0:y1, x0:x1]
    return float(np.count_nonzero(roi)) / roi.size


def _interior_contrast(gray: np.ndarray, box: tuple[int, int, int, int]) -> float:
    """Luma std inside a box EXCLUDING a boundary ring.

    A real title glyph puts a bright stroke next to a dark outline, so its
    interior is strongly two-toned (std ~95-105). Art clutter that survived
    the stroke-density test (foliage, roof edges, a character's face) is much
    flatter inside (~40), which is what separates text from "text-like".
    """
    x0, y0, x1, y1 = _interior_roi(box)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return float(gray[y0:y1, x0:x1].std())


@dataclass(frozen=True)
class LineStats:
    """Geometry and appearance of one clustered text line.

    ``cy``, ``med_h``, ``cx``, ``x0``, ``x1`` are fractions of the frame; and
    ``span`` derives the line's width from the edges.
    """

    cy: float  # vertical centre of the line
    med_h: float  # median glyph height
    density: float  # mean interior stroke density across the line's glyphs
    cx: float  # horizontal centre of the line's bounding box
    x0: float  # left edge
    x1: float  # right edge
    contrast: float  # median interior luma std across the line's glyphs

    @property
    def span(self) -> float:
        return self.x1 - self.x0


def _line_stats(gray: np.ndarray, edges: np.ndarray, line: list[tuple[int, int, int, int]]) -> LineStats:
    h, w = gray.shape[:2]
    xs = [b[0] for b in line]
    x1s = [b[0] + b[2] for b in line]
    return LineStats(
        cy=float(np.mean([b[1] + b[3] / 2 for b in line])) / h,
        med_h=float(np.median([b[3] for b in line])) / h,
        density=float(np.mean([_interior_stroke_density(edges, b) for b in line])),
        cx=((min(xs) + max(x1s)) / 2) / w,
        x0=min(xs) / w,
        x1=max(x1s) / w,
        contrast=float(np.median([_interior_contrast(gray, b) for b in line])),
    )


def _is_title_line(s: LineStats) -> bool:
    """True when a clustered line looks like the card's BIG TITLE TEXT.

    Every gate must hold: big glyphs, stroke-dense AND high-contrast interiors,
    in the TOP of the frame, centred horizontally, reaching neither frame edge,
    and wide enough to be a phrase. The top-band + centring + contrast gates
    are what keep an ordinary held cel out: its art (faces, foliage, roof lines)
    clusters into glyph-sized stroke-dense boxes, but that clutter sits around
    the middle of the frame, is not a centred phrase, and is flatter inside.
    """
    return (
        s.cy <= TEXT_CY_MAX
        and s.med_h >= TEXT_LINE_H_MIN
        and s.density >= TEXT_DENSITY_MIN
        and s.contrast >= TEXT_CONTRAST_MIN
        and abs(s.cx - 0.5) <= TEXT_CX_TOL
        and s.x0 >= TEXT_EDGE_MARGIN
        and s.x1 <= 1.0 - TEXT_EDGE_MARGIN
        and s.span >= TEXT_SPAN_MIN
    )


def has_title_text(frame: np.ndarray) -> bool:
    """True if the frame shows a line of BIG TITLE TEXT (see docstring step 6)."""
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (3, 3), 0), 60, 160)
    boxes = _mser_char_boxes(gray)
    return any(_is_title_line(_line_stats(gray, edges, line)) for line in _baseline_lines(boxes))


def _is_black_frame(sig: np.ndarray) -> bool:
    """True for true black AND for an off-black flat solid (see BLACK_SOLID_MEAN)."""
    return float(sig.mean()) < BLACK_MEAN or (float(sig.std()) < SOLID_STD and float(sig.mean()) < BLACK_SOLID_MEAN)


def find_black_run_end(cap: cv2.VideoCapture, fps: float, t0: float, t1: float, gap_after: float = 0.0) -> int | None:
    """Frame index of the LAST black run's first frame (>=END_BLACK_MIN_RUN)
    in the window [t0, t1].

    A story's true content ends where the black gap before the interstitial
    (or the video's trailing black) begins; the run start is the cut point,
    so the black itself is excluded.

    ``gap_after`` > 0 additionally requires at least that many seconds between
    the run's END and the window end, i.e. real content must follow the run.
    The card's own transition-in black runs right into the window end (the
    card), so the packed-stories fallback ignores it with this rule.
    """
    f1 = int(t1 * fps)
    f0 = max(0, int(t0 * fps))
    cap.set(cv2.CAP_PROP_POS_FRAMES, f0)
    min_run_f = max(1, int(END_BLACK_MIN_RUN * fps))
    gap_f = int(gap_after * fps)
    last_start: int | None = None
    run_start: int | None = None
    f = f0
    while f <= f1:
        ok, frame = cap.read()
        if not ok:
            break
        sig = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), SIG_SIZE, interpolation=cv2.INTER_AREA)
        if _is_black_frame(sig):
            if run_start is None:
                run_start = f
        elif run_start is not None:
            if f - run_start >= min_run_f and _has_content_after(f, f1, gap_f):
                last_start = run_start
            run_start = None
        f += 1
    if run_start is not None and f - run_start >= min_run_f and _has_content_after(f, f1, gap_f):
        last_start = run_start
    return last_start


def _has_content_after(run_end: int, window_end: int, gap_f: int) -> bool:
    """True when at least ``gap_f`` frames follow ``run_end`` inside the window."""
    return gap_f == 0 or window_end - run_end >= gap_f


def _frame_sig(frame: np.ndarray) -> np.ndarray:
    """Tiny grayscale signature every frame comparison is made on."""
    return cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), SIG_SIZE, interpolation=cv2.INTER_AREA)


def read_image_sig(image: Path) -> np.ndarray | None:
    """Signature of a still on disk, or ``None`` when it cannot be decoded.

    ``cv2.imread`` returns None for non-ASCII paths on Windows, so the bytes go
    through ``imdecode`` instead (the repo lives under user folders that may not
    be plain ASCII).
    """
    try:
        data = np.frombuffer(image.read_bytes(), dtype=np.uint8)
    except OSError:
        return None
    gray = cv2.imdecode(data, cv2.IMREAD_GRAYSCALE)
    if gray is None:
        return None
    return cv2.resize(gray, SIG_SIZE, interpolation=cv2.INTER_AREA)


def load_end_refs(directory: Path) -> list[tuple[str, np.ndarray] | None]:
    """Reference end stills ``end1.jpg`` / ``end2.jpg`` ... mapped to stories.

    Entry ``i`` is the card that follows story ``i+1`` (``end1.jpg`` after story
    #1, ``end2.jpg`` after story #2 ...); ``None`` means that story has no
    reference and the fallback is skipped for it.
    """
    found: dict[int, Path] = {}
    if directory.is_dir():
        for image in directory.iterdir():
            match = END_REF_NAME.match(image.name)
            if match and image.is_file():
                found[int(match.group(1))] = image
    if not found:
        return []
    refs: list[tuple[str, np.ndarray] | None] = [None] * max(found)
    for index, image in sorted(found.items()):
        sig = read_image_sig(image)
        if sig is None:
            print(f"  ⚠️ 无法读取参考结尾图 {image}")
        else:
            refs[index - 1] = (image.name, sig)
    return refs


def find_end_ref_frame(
    cap: cv2.VideoCapture,
    fps: float,
    t0: float,
    t1: float,
    ref_sig: np.ndarray,
    min_sim: float = END_REF_MIN_SIM,
) -> EndRefResult:
    """Scan [t0, t1] for the reference end still (step 9b).

    The reference is the card that opens right after the story, so the first
    frame that matches it is the cut point and the frame before it becomes the
    story's last picture.

    Every frame is compared — the hand-over card's own picture changes within a
    few frames (the 次回予告 thumbnail and the ED text fade in), so the match is
    only this strong on its first frames and a coarser sampling could step over
    them. The window is one story tail, so the full decode stays affordable.
    """
    result = EndRefResult()
    f0 = max(0, int(round(t0 * fps)))
    f1 = int(t1 * fps)
    if f1 <= f0:
        return result
    cap.set(cv2.CAP_PROP_POS_FRAMES, f0)
    for f in range(f0, f1 + 1):
        ok, frame = cap.read()
        if not ok or frame is None:
            break
        sim = similarity(ref_sig, _frame_sig(frame))
        if result.best_frame is None or sim > result.best_sim:
            result.best_frame, result.best_sim = f, sim
        if sim < min_sim:
            continue
        if _ref_holds(cap, fps, f, ref_sig, min_sim):
            result.hit_frame, result.hit_sim = f, sim
            break
        # the hold probe read ahead, so the sequential scan must be pulled back
        # to the frame right after this one before continuing
        cap.set(cv2.CAP_PROP_POS_FRAMES, f + 1)
    return result


def _ref_holds(cap: cv2.VideoCapture, fps: float, frame_no: int, ref_sig: np.ndarray, min_sim: float) -> bool:
    """True when the reference still stays on screen after ``frame_no``.

    A single bright/flat frame can brush past the threshold by accident; the
    hand-over card is a static still held for seconds, so the match has to
    survive END_REF_HOLD. Its own text/thumbnail animates in, hence the slack.
    """
    hold_f = max(2, int(round(END_REF_HOLD * fps)))
    floor = min_sim - END_REF_HOLD_SLACK
    cap.set(cv2.CAP_PROP_POS_FRAMES, frame_no + 1)
    seen = 0
    for _ in range(hold_f):
        ok, frame = cap.read()
        if not ok or frame is None:
            break
        seen += 1
        if similarity(ref_sig, _frame_sig(frame)) < floor:
            return False
    return seen >= hold_f // 2


def _snap_to_end_ref(
    cap: cv2.VideoCapture,
    fps: float,
    ep: dict,
    ref: tuple[str, np.ndarray],
    ref_sim: float,
) -> tuple[int, float, str] | None:
    """``(frame, similarity, ref name)`` for the reference card, printing both."""
    name, ref_sig = ref
    t0 = max(ep["start"] + STORY_MIN_MINUTES * 60.0, ep["end"] - END_REF_SEARCH_BACK)
    found = find_end_ref_frame(cap, fps, t0, ep["end"], ref_sig, ref_sim)
    if found.hit_frame is None:
        best = (
            f"{fmt_time(found.best_frame / fps)} 相似度 {found.best_sim:.4f}"
            if found.best_frame is not None
            else "窗口为空"
        )
        print(f"  {ep['name']} 参考图 {name} 未命中(阈值 {ref_sim:.2f})，窗口最高: {best}")
        return None
    print(
        f"  {ep['name']} 参考图 {name} 命中帧 {fmt_time(found.hit_frame / fps)} "
        f"相似度 {found.hit_sim:.4f} -> 以该帧切分, 前一帧为最后一帧"
    )
    return found.hit_frame, found.hit_sim, name


def _snap_to_end_black(cap: cv2.VideoCapture, fps: float, ep: dict, last: bool) -> int | None:
    """Step-9 black-run sweep (the guarded window, then the card-adjacent one)."""
    if last:
        t0, t1 = ep["end"] - END_BLACK_BEFORE_END_MAX, ep["end"] - END_BLACK_BEFORE_END_MIN
        return find_black_run_end(cap, fps, t0, t1)
    t0 = ep["start"] + STORY_MIN_MINUTES * 60.0
    black_f = find_black_run_end(cap, fps, t0, ep["end"] - END_BLACK_BEFORE_CARD_MIN)
    if black_f is not None:
        return black_f
    # packed stories: nothing in the guarded window, so the end black sits right
    # before the card. Take the last run that is followed by real content
    # (skips the card transition-in).
    black_f = find_black_run_end(cap, fps, t0, ep["end"], gap_after=END_BLACK_FALLBACK_GAP)
    if black_f is not None:
        print(f"  {ep['name']} 结尾黑帧位于下一张标题卡的紧前方，已改用后备窗口对齐")
    return black_f


def adjust_episode_ends(
    video: Path,
    fps: float,
    episodes: list[dict],
    end_refs: list[tuple[str, np.ndarray] | None] | None = None,
    ref_sim: float = END_REF_MIN_SIM,
) -> None:
    """Locate each episode's end (step 9/9b). Mutates ``episodes``: sets ``end``
    (seconds), ``end_frame`` (exact boundary frame index, used for the end
    preview so no float-rounding can shift it off by a frame), and the
    ``end_source`` / ``end_ref`` / ``end_sim`` fields the preview and the log
    report.

    The reference card wins whenever it matches: a story ends where that card
    begins, while the black heuristic only sees a black gap — which can also be
    a short black flash INSIDE the story (the 942 case, 34s too early). Black
    stays as the fallback when the story has no reference or nothing matches.
    """
    cap = open_capture(video)
    try:
        for i, ep in enumerate(episodes):
            last = i == len(episodes) - 1
            ref = end_refs[i] if end_refs and i < len(end_refs) else None
            boundary_f: int | None = None
            if ref is not None:
                hit = _snap_to_end_ref(cap, fps, ep, ref, ref_sim)
                if hit is not None:
                    boundary_f, sim, name = hit
                    ep["end_source"] = "ref"
                    ep["end_ref"] = name
                    ep["end_sim"] = round(sim, 4)
            if boundary_f is None:
                boundary_f = _snap_to_end_black(cap, fps, ep, last)
                if boundary_f is not None:
                    ep["end_source"] = "black"
            if boundary_f is None:
                print(f"  {ep['name']} 未命中参考结尾图也未找到黑帧，保持原结尾 {fmt_time(ep['end'])}")
                continue
            boundary = boundary_f / fps
            if boundary <= ep["start"] + 1.0:
                print(f"  {ep['name']} 结尾异常(早于故事起点)，保持原结尾 {fmt_time(ep['end'])}")
                ep.pop("end_source", None)
                continue
            if abs(boundary - ep["end"]) > 0.05:
                # the reference can sit slightly past the plain boundary
                # (--keep-intro layouts) and black can sit before it; both are
                # the story's real hand-over, so the cut follows the located frame
                print(f"  结尾落点 {ep['name']}: {fmt_time(ep['end'])} -> {fmt_time(boundary)}")
                ep["end"] = round(boundary, 3)
            ep["end_frame"] = boundary_f
    finally:
        cap.release()


def suggest_tail_cut(video: Path, fps: float, end: float) -> float | None:
    """Best guess for the story/ED boundary when no black run marks it.

    Some episodes hard-cut straight from the last story into the ED: no fade,
    no black frame, so the black-run snap finds nothing and the story keeps the
    ED + 次回予告 + sponsor bumpers (roughly two minutes). The tail length is
    fairly constant, so look for the HARDEST scene change inside
    [end-135s, end-120s] and offer it as a hint; the operator confirms or types
    another time at the prompt (a cut is not applied automatically — the ED
    sequence itself has cuts, so this is only a suggestion).
    """
    t0 = end - END_TAIL_HINT_MAX
    t1 = end - END_TAIL_HINT_MIN
    if t0 <= 0:
        return None
    cap = open_capture(video)
    try:
        start = int(round(t0 * fps))
        cap.set(cv2.CAP_PROP_POS_FRAMES, start)
        prev: np.ndarray | None = None
        best: tuple[float, float] | None = None
        idx = start
        while idx / fps <= t1:
            ok, frame = cap.read()
            if not ok:
                break
            sig = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), SIG_SIZE, interpolation=cv2.INTER_AREA)
            if prev is not None:
                sim = similarity(prev, sig)
                if sim <= END_TAIL_CUT_SIM_MAX and (best is None or sim < best[0]):
                    best = (sim, idx / fps)
            prev = sig
            idx += 1
        return None if best is None else best[1]
    finally:
        cap.release()


def parse_time_spec(text: str) -> float | None:
    """Parse a manual time from the confirm prompt; ``None`` when it isn't one.

    Accepts ``MM:SS[.ms]``, ``HH:MM:SS[.ms]`` and plain ``SS[.ms]``. Anything
    else (``y``, ``n``, empty) returns ``None`` so the caller keeps its y/N
    handling.
    """
    s = text.strip()
    if not s or s.count(":") > 2:
        return None
    try:
        parts = [float(part) for part in s.split(":")]
    except ValueError:
        return None
    total = 0.0
    for part in parts:
        total = total * 60.0 + part
    return total if total >= 0 else None


def split_anomalies(split_cards: list[Candidate], episodes: list[dict]) -> list[str]:
    """Anomalies worth a human confirmation before cutting (--confirm-anomaly).

    Checks the three things a healthy Doraemon split always satisfies: the
    usual title-card count, every story end snapped to a black run
    (``end_frame`` set by adjust_episode_ends), and each story 8~13 minutes.
    """
    issues: list[str] = []
    if len(split_cards) != EXPECTED_TITLE_CARDS:
        issues.append(f"标题卡数量异常: {len(split_cards)} 个 (通常为 {EXPECTED_TITLE_CARDS} 个)")
    missing_end = [ep["name"] for ep in episodes if "end_frame" not in ep]
    if missing_end:
        issues.append(
            f"尾帧数量异常: {len(missing_end)}/{len(episodes)} 集结尾未对齐到黑帧或参考结尾图 "
            f"({', '.join(missing_end)})"
        )
    for ep in episodes:
        minutes = (ep["end"] - ep["start"]) / 60.0
        if not (STORY_MIN_MINUTES <= minutes <= STORY_MAX_MINUTES):
            issues.append(
                f"单集时长异常: {ep['name']} {minutes:.1f} 分钟 "
                f"(正常 {STORY_MIN_MINUTES:.0f}~{STORY_MAX_MINUTES:.0f} 分钟)"
            )
    return issues


@dataclass(frozen=True)
class SplitPrior:
    """Where title cards are expected, learned from previously split episodes.

    ``samples`` is how many episodes the numbers rest on; below
    PRIOR_MIN_SAMPLES the structural defaults are used instead of a learned
    range, so a single unusual episode cannot pin the search to its own
    timing. Either way the prior only narrows WHERE to decode: the exact
    boundary of every card is still measured on the frames themselves.
    """

    samples: int = 0
    card_target: int = EXPECTED_TITLE_CARDS  # how many cards one episode has
    first_card: tuple[float, float] = DEFAULT_FIRST_CARD  # card #1 start (s)
    card_gap: tuple[float, float] = DEFAULT_CARD_GAP  # card-to-card distance (s)

    def first_card_window(self, duration: float) -> tuple[float, float] | None:
        """Search window holding card #1 (``None`` when it lies past the end)."""
        return _search_window(self.first_card, duration)

    def next_card_window(self, prev_start: float, duration: float) -> tuple[float, float] | None:
        """Search window holding the card that follows ``prev_start``.

        No window is offered when even the earliest predicted time would leave
        less than a whole story before the video ends: a card there could not
        open one, so searching for it only costs decode time.
        """
        if prev_start + self.card_gap[0] >= duration - STORY_MIN_MINUTES * 60.0:
            return None
        return _search_window((prev_start + self.card_gap[0], prev_start + self.card_gap[1]), duration)


def _search_window(bounds: tuple[float, float], duration: float) -> tuple[float, float] | None:
    """Padded, clamped, minimum-width search window (``None`` = nothing to scan)."""
    lo, hi = bounds
    if lo >= duration:
        # the earliest position the memory predicts is already past the video
        # end, so no card can sit in this window at all
        return None
    if hi - lo < PRIOR_MIN_WINDOW:
        mid = (lo + hi) / 2
        lo, hi = mid - PRIOR_MIN_WINDOW / 2, mid + PRIOR_MIN_WINDOW / 2
    lo = max(0.0, lo - PRIOR_PAD)
    hi = min(duration, hi + PRIOR_PAD)
    if hi - lo < 1.0:
        return None
    return lo, hi


def _card_starts(record: dict) -> list[float]:
    return [float(card["start"]) for card in record.get("cards") or [] if "start" in card]


def read_split_records(memory_dir: Path) -> list[dict]:
    """Every remembered split in ``memory_dir`` (``patterns.json`` aside).

    A corrupt or foreign file is skipped rather than failing the run: the
    memory is an optimisation, never a dependency.
    """
    records: list[dict] = []
    if not memory_dir.is_dir():
        return records
    for path in sorted(memory_dir.glob("*.json")):
        if path.name == PATTERNS_NAME:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and _card_starts(data):
            records.append(data)
    return records


def load_split_prior(memory_dir: Path) -> SplitPrior:
    """``SplitPrior`` learned from the remembered splits (defaults when cold)."""
    firsts: list[float] = []
    gaps: list[float] = []
    counts: list[int] = []
    for record in read_split_records(memory_dir):
        starts = _card_starts(record)
        if not starts:
            continue
        counts.append(len(starts))
        firsts.append(starts[0])
        gaps.extend(b - a for a, b in zip(starts, starts[1:]))
    if not firsts:
        return SplitPrior()
    target = Counter(counts).most_common(1)[0][0]
    if len(firsts) < PRIOR_MIN_SAMPLES:
        return SplitPrior(samples=len(firsts), card_target=target)
    return SplitPrior(
        samples=len(firsts),
        card_target=target,
        first_card=(min(firsts), max(firsts)),
        card_gap=(min(gaps), max(gaps)) if gaps else DEFAULT_CARD_GAP,
    )


def _range_summary(values: list[float]) -> dict | None:
    if not values:
        return None
    return {
        "min": round(min(values), 3),
        "median": round(float(np.median(values)), 3),
        "max": round(max(values), 3),
    }


def summarize_split_memory(memory_dir: Path) -> dict:
    """Human-readable summary of what the memory knows (written as patterns.json)."""
    records = read_split_records(memory_dir)
    firsts: list[float] = []
    gaps: list[float] = []
    counts: list[int] = []
    for record in records:
        starts = _card_starts(record)
        counts.append(len(starts))
        firsts.append(starts[0])
        gaps.extend(b - a for a, b in zip(starts, starts[1:]))
    prior = load_split_prior(memory_dir)
    return {
        "samples": len(records),
        "card_counts": dict(Counter(counts)),
        "first_card_seconds": _range_summary(firsts),
        "card_gap_seconds": _range_summary(gaps),
        "search": {
            "first_card_window_seconds": list(prior.first_card),
            "card_gap_window_seconds": list(prior.card_gap),
            "pad_seconds": PRIOR_PAD,
            "min_window_seconds": PRIOR_MIN_WINDOW,
            "min_samples_for_learned": PRIOR_MIN_SAMPLES,
        },
        "episodes": [record.get("episode") or Path(str(record.get("source", "?"))).stem for record in records],
    }


def remember_split(memory_dir: Path, result: dict) -> Path | None:
    """Remember a healthy split so later runs can search smaller windows.

    Only a split a human would accept is worth remembering: the same anomalies
    ``--confirm-anomaly`` stops on (card count, snapped ends, 8~13 minute
    stories) gate the record, plus every split card must really carry title
    text. A mis-detected episode therefore cannot skew the windows later runs
    decode.
    """
    try:
        episodes = result.get("episodes") or []
        cards = result.get("title_cards") or []
        stem = Path(str(result.get("source") or "")).stem
        if not stem or not episodes or not cards:
            return None
        issues = split_anomalies(cards, episodes)
        if any(not card.get("has_title_text", True) for card in cards):
            issues.append("存在没有大标题文字的候选")
        if issues:
            print(f"  未记录分割记忆: {'; '.join(issues)}")
            return None
        record = {
            "episode": stem,
            "source": result.get("source"),
            "fps": result.get("fps"),
            "duration": result.get("duration"),
            "intro_discarded": result.get("intro_discarded"),
            "cards": [
                {
                    "start": card.get("start"),
                    "end": card.get("end"),
                    "abrupt_start": card.get("abrupt_start"),
                    "abrupt_end": card.get("abrupt_end"),
                }
                for card in cards
            ],
            "episodes": [
                {
                    "name": ep.get("name"),
                    "start": ep.get("start"),
                    "end": ep.get("end"),
                    "end_source": ep.get("end_source"),
                    "end_ref": ep.get("end_ref"),
                    "end_sim": ep.get("end_sim"),
                }
                for ep in episodes
            ],
            "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        memory_dir.mkdir(parents=True, exist_ok=True)
        path = memory_dir / f"{stem}.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        (memory_dir / PATTERNS_NAME).write_text(
            json.dumps(summarize_split_memory(memory_dir), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path
    except (OSError, TypeError, ValueError, KeyError) as exc:
        print(f"  分割记忆写入失败: {exc}")
        return None


def _merged_cards(cards: list[Candidate]) -> list[Candidate]:
    """Candidates sorted by start, overlapping finds of one card merged."""
    merged: list[Candidate] = []
    for c in sorted(cards, key=lambda c: c.start):
        if merged and c.start < merged[-1].end:
            prev = merged[-1]
            if c.end > prev.end:
                prev.end = c.end
                prev.duration = prev.end - prev.start
            continue
        merged.append(c)
    return merged


def _cards_from_runs(
    cap: cv2.VideoCapture,
    fps: float,
    samples: list[Sample],
    runs: list[tuple[int, int, float]],
    min_duration: float,
    pad: float,
    text_filter: bool,
) -> list[Candidate]:
    """Refine + verify each stable run into a title-card candidate."""
    cards: list[Candidate] = []
    for a, b, min_sim in runs:
        if is_black_or_solid(samples, a, b):
            print(f"  跳过黑屏/纯色区间 {fmt_time(samples[a].t)} - {fmt_time(samples[b].t)}")
            continue
        cand = refine_candidate(cap, fps, samples, a, b, min_sim, pad, min_duration)
        if cand is None:
            print(f"  精修失败(边界异常) {fmt_time(samples[a].t)} - {fmt_time(samples[b].t)}")
            continue
        ok, frame = read_frame_at(cap, int((cand.start + cand.end) / 2 * fps))
        cand.has_title_text = bool(ok and frame is not None and has_title_text(frame))
        if not cand.has_title_text:
            print(f"  无大标题文字 {fmt_time(cand.start)} - {fmt_time(cand.end)}", end="")
            if text_filter:
                print(" -> 丢弃 (--no-text-filter 可关闭)")
                continue
            print(" -> 保留 (text_filter off)")
        cards.append(cand)
    return cards


def _scan_cards(
    cap: cv2.VideoCapture,
    fps: float,
    t0: float,
    t1: float,
    interval: float,
    anchor_sim: float,
    min_duration: float,
    pad: float,
    text_filter: bool,
    stop_when_found: bool = False,
) -> tuple[list[Candidate], float]:
    """Decode ``[t0, t1]`` and return ``(cards, video seconds actually decoded)``.

    With ``stop_when_found`` the window is decoded in SCAN_CHUNK slices and
    abandoned as soon as one card is completely visible in the samples: a
    window that is only meant to hold the NEXT card then costs nothing beyond
    that card, instead of the whole predicted span. Already-checked runs are
    not re-refined when a later slice re-runs the run finding.
    """
    samples: list[Sample] = []
    cards: list[Candidate] = []
    checked: list[int] = []
    cursor = t0
    reached = t0
    while cursor < t1:
        chunk_end = min(t1, cursor + SCAN_CHUNK)
        samples += scan_samples(cap, fps, interval, cursor, chunk_end)
        if not samples:
            break
        reached = samples[-1].t
        runs = find_stable_runs(samples, anchor_sim, min_duration)
        # a run touching the last sample may still be growing (its exit cut has
        # not been seen yet), so only closed runs are worth refining
        closed = [r for r in runs if r[1] < len(samples) - 1 and r[0] not in checked]
        if closed:
            checked.extend(r[0] for r in closed)
            found = _cards_from_runs(cap, fps, samples, closed, min_duration, pad, text_filter)
            cards += found
            if found and stop_when_found:
                return cards, reached
        cursor = chunk_end
    pending = [r for r in find_stable_runs(samples, anchor_sim, min_duration) if r[0] not in checked]
    cards += _cards_from_runs(cap, fps, samples, pending, min_duration, pad, text_filter)
    return _merged_cards(cards), reached


def detect_title_cards(
    video: Path,
    interval: float,
    anchor_sim: float,
    min_duration: float,
    pad: float,
    text_filter: bool = True,
    prior: SplitPrior | None = None,
    use_prior: bool = True,
) -> tuple[float, float, list[Candidate]]:
    """Detect title cards, searching the memory's windows unless told otherwise.

    The prior says where cards usually sit; every window is still decoded and
    every candidate refined on the frames themselves, so accuracy is unchanged
    and only the scanned span shrinks. A window that holds no card falls back
    to a scan from there to the video end, and stops when the episode already
    has as many cards as the memory expects.
    """
    cap = open_capture(video)
    if not cap.isOpened():
        raise SystemExit(f"无法打开视频: {video}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = frames / fps if frames else 0.0

    print(f"视频: {video.name}  fps={fps:.3f}  帧数={frames}  时长={fmt_time(duration)}")
    prior = prior or SplitPrior()
    cards: list[Candidate] = []
    scanned = 0.0
    if not use_prior:
        print("分割记忆: 已关闭 (--no-prior), 整片扫描")
        cards, reached = _scan_cards(cap, fps, 0.0, duration, interval, anchor_sim, min_duration, pad, text_filter)
        scanned = max(0.0, reached)
    else:
        if prior.samples:
            print(
                f"分割记忆: {prior.samples} 集 (每集 {prior.card_target} 张标题卡, "
                f"首卡 {fmt_time(prior.first_card[0])}-{fmt_time(prior.first_card[1])}, "
                f"卡间隔 {prior.card_gap[0] / 60:.1f}-{prior.card_gap[1] / 60:.1f} 分钟)"
            )
        else:
            print(f"分割记忆: 空 (按节目固定结构搜索, 记满 {PRIOR_MIN_SAMPLES} 集后自动收窄")
        window = prior.first_card_window(duration)
        while window is not None:
            t0, t1 = window
            print(f"  搜索窗口 {fmt_time(t0)} - {fmt_time(t1)}")
            found, reached = _scan_cards(
                cap, fps, t0, t1, interval, anchor_sim, min_duration, pad, text_filter, stop_when_found=True
            )
            cards += found
            scanned += max(0.0, reached - t0)
            if found:
                window = prior.next_card_window(max(c.start for c in found), duration)
                continue
            if len(_merged_cards(cards)) >= prior.card_target:
                print("  该窗口无标题卡, 已有预期集数, 停止搜索")
                break
            print("  该窗口无标题卡, 回退: 从窗口起点扫描到片尾")
            more, reached = _scan_cards(cap, fps, t0, duration, interval, anchor_sim, min_duration, pad, text_filter)
            cards += more
            scanned += max(0.0, reached - t0)
            break

    merged = _merged_cards(cards)
    cap.release()
    print(f"扫描 {scanned:.0f}s / 全片 {duration:.0f}s ({scanned / duration:.0%}) -> 候选标题卡 {len(merged)} 个")
    return fps, duration, merged


def pick_split_cards(cards: list[Candidate], n_splits: int | None) -> list[Candidate]:
    """Cards that open a NEW story. Split points = their start times.

    Without --episodes: every candidate card splits. With n_splits=N: keep
    exactly N split cards, preferring long cards with abrupt boundaries.
    """
    if n_splits is None:
        return cards
    if len(cards) < n_splits:
        raise SystemExit(f"期望 {n_splits} 个分割点，但只检测到 {len(cards)} 个候选标题卡。请先 --preview 检查。")
    chosen = sorted(cards, key=lambda c: c.score, reverse=True)[:n_splits]
    return sorted(chosen, key=lambda c: c.start)


def parse_episode_titles(stem: str) -> list[str]:
    """Episode titles embedded in the filename: ドラえもん 「A」「B」 -> [A, B]."""
    return re.findall(r"「([^」]+)」", stem)


def episode_names(stem: str, n: int) -> list[str]:
    """Output basenames for n episodes, preferring the 「titles」 in the filename."""
    titles = parse_episode_titles(stem)
    if len(titles) == n:
        return [re.sub(r'[<>:"/\\|?*]', "_", t).strip() for t in titles]
    if titles:
        print(f"⚠️ 文件名含 {len(titles)} 个「标题」但切成 {n} 集，回退为 {stem}_N 命名", file=sys.stderr)
    return [f"{stem}_{i + 1}" for i in range(n)]


def _labelled_thumb(frame: np.ndarray, label: str) -> np.ndarray:
    thumb = cv2.resize(frame, (320, 180))
    # 0.45 fits ~40 chars in 320px; a reference end label uses "\n" for its
    # second line so the similarity and the time are not clipped off the edge
    lines = label.split("\n")
    bar = np.full((28 * len(lines), 320, 3), 32, np.uint8)
    for i, line in enumerate(lines):
        cv2.putText(bar, line, (6, 20 + 28 * i), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1, cv2.LINE_AA)
    return np.vstack([thumb, bar])


def _end_preview_frame(cap: cv2.VideoCapture, fps: float, frame_no: int) -> np.ndarray | None:
    """Preview image for an episode end: the last clearly visible content
    frame at or before ``frame_no`` (the frame right before the black run).

    Stories often FADE to black, so the literal frame before the run is a
    near-black fade tail; walk back up to END_PREVIEW_MAX_BACKTRACK seconds
    for the last frame at END_PREVIEW_MIN_MEAN or brighter. Falls back to the
    literal frame if everything nearby is dark.
    """
    f0 = max(0, frame_no - int(END_PREVIEW_MAX_BACKTRACK * fps))
    cap.set(cv2.CAP_PROP_POS_FRAMES, f0)
    best: np.ndarray | None = None
    for _f in range(f0, frame_no + 1):
        ok, frame = cap.read()
        if not ok or frame is None:
            break
        sig = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), SIG_SIZE, interpolation=cv2.INTER_AREA)
        if float(sig.mean()) >= END_PREVIEW_MIN_MEAN:
            best = frame
    if best is None:
        ok, best = read_frame_at(cap, frame_no)
        if not ok:
            best = None
    return best


def save_preview(
    video: Path, fps: float, cards: list[Candidate], preview_dir: Path, episodes: list[dict] | None = None
) -> None:
    """Contact sheet of candidate title cards (+ episode end frames when given).

    An end located by the reference card shows THAT card frame (the operator
    supplied still, ``end_XX.jpg`` in assets) plus its similarity, so the cut
    can be eyeballed against the reference. A black-located end shows the last
    non-black frame before the black run (the plain boundary when no black run
    was found).
    """
    preview_dir.mkdir(parents=True, exist_ok=True)
    cap = open_capture(video)
    thumbs: list[np.ndarray] = []
    for i, c in enumerate(cards, 1):
        ok, frame = read_frame_at(cap, int((c.start + c.end) / 2 * fps))
        if not ok or frame is None:
            continue
        out = preview_dir / f"candidate_{i:02d}.jpg"
        cv2.imwrite(str(out), frame)
        label = f"#{i} {fmt_time(c.start)}-{fmt_time(c.end)} ({c.duration:.2f}s){'' if c.has_title_text else ' NOTEXT'}"
        thumbs.append(_labelled_thumb(frame, label))
    n_ends = 0
    if episodes:
        for i, ep in enumerate(episodes, 1):
            if ep.get("end_source") == "ref":
                # the reference card itself = the expected hand-over still
                ok, frame = read_frame_at(cap, ep.get("end_frame", int(ep["end"] * fps)))
                label = (
                    f"END {ep['name']}: ref {ep.get('end_ref', '?')}\n"
                    f"sim {ep.get('end_sim', 0):.4f} @ {fmt_time(ep['end'])}"
                )
            else:
                # the frame right BEFORE the boundary = the story's last content
                # frame; end_frame is the exact index (no float-rounding drift),
                # falling back to the plain boundary when nothing was located
                frame_no = ep.get("end_frame", int(ep["end"] * fps)) - 1
                frame = _end_preview_frame(cap, fps, max(0, frame_no))
                ok = frame is not None
                label = f"END {ep['name']}: last frame @ {fmt_time(ep['end'])}"
            if not ok or frame is None:
                continue
            cv2.imwrite(str(preview_dir / f"end_{i:02d}.jpg"), frame)
            thumbs.append(_labelled_thumb(frame, label))
            n_ends += 1
    cap.release()
    if thumbs:
        # a two-line label makes a taller bar; pad shorter thumbs at the bottom
        # so the grid stacks (rows keep their own height)
        height = max(t.shape[0] for t in thumbs)
        thumbs = [
            t if t.shape[0] == height else np.vstack([t, np.full((height - t.shape[0], t.shape[1], 3), 32, np.uint8)])
            for t in thumbs
        ]
        cols = min(3, len(thumbs))
        rows_n = math.ceil(len(thumbs) / cols)
        blank = np.full_like(thumbs[0], 16)
        grid = [thumbs[i] if i < len(thumbs) else blank for i in range(rows_n * cols)]
        rows = [np.hstack(grid[r * cols : (r + 1) * cols]) for r in range(rows_n)]
        cv2.imwrite(str(preview_dir / "contact_sheet.jpg"), np.vstack(rows))
    print(f"预览图已写入 {preview_dir}/ ({len(cards)} 张候选 + {n_ends} 张结尾 + contact_sheet.jpg)")


def _open_in_shell(path: Path) -> None:
    """Open a file/dir with the OS shell (image viewer / file manager)."""
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as e:
        print(f"  无法自动打开 {path}: {e}")


def find_ffmpeg() -> str | None:
    """ffmpeg on PATH, else the one configured for ASR in settings.yaml."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        from creator_agent.config import load_settings

        path = Path(load_settings().asr.ffmpeg_path)
        if path.exists():
            return str(path)
    except Exception:
        pass
    return None


# GPU encoders tried in order; the first whose probe encode actually runs
# (driver + GPU present) wins. Quality settings roughly match libx264 crf 18.
HW_ENCODERS: list[tuple[str, list[str]]] = [
    ("h264_nvenc", ["-rc:v", "vbr", "-cq:v", "20", "-b:v", "0"]),  # NVIDIA
    ("h264_qsv", ["-global_quality", "20"]),  # Intel
    ("h264_amf", ["-quality", "balanced", "-rc", "cqp", "-qp_i", "20", "-qp_p", "20"]),  # AMD
    ("h264_videotoolbox", ["-q:v", "65"]),  # Apple
]
CPU_VARGS = ["-c:v", "libx264", "-crf", "18", "-preset", "medium"]


def probe_encoder(ffmpeg: str, name: str, vargs: list[str]) -> bool:
    """True if a tiny test encode with ``name`` actually runs on this machine.

    ``ffmpeg -encoders`` listing an encoder doesn't mean it works (e.g. nvenc
    is compiled in but there's no NVIDIA GPU), so we really encode 5 frames.
    """
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x240:rate=10:duration=0.5",
        "-c:v",
        name,
        *vargs,
        "-pix_fmt",
        "yuv420p",
        "-frames:v",
        "5",
        "-f",
        "null",
        "-",
    ]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=60).returncode == 0
    except Exception:
        return False


def choose_video_args(ffmpeg: str, force_cpu: bool) -> tuple[str, list[str]]:
    if not force_cpu:
        for name, vargs in HW_ENCODERS:
            if probe_encoder(ffmpeg, name, vargs):
                return f"{name} (GPU)", ["-c:v", name, *vargs, "-pix_fmt", "yuv420p"]
        print("未检测到可用的 GPU 编码器, 回退 CPU libx264")
    return "libx264 (CPU)", [*CPU_VARGS, "-pix_fmt", "yuv420p"]


MIN_CLIP_BYTES = 10 * 1024 * 1024  # a real 9~13min 1080p clip is ~250~350 MB


def existing_split(out_dir: Path, stem: str) -> list[Path] | None:
    """Clips of an already-finished split, or ``None`` when work remains.

    Launchers get re-run by hand after a later stage fails (download, split,
    upscale are separate steps), and title-card detection scans the whole video
    for minutes. When ``<stem>_split.json`` and every clip it names are on disk
    the split is done, so the caller can skip it; ``--force`` re-cuts.
    """
    json_path = out_dir / f"{stem}_split.json"
    if not json_path.is_file():
        return None
    try:
        episodes = json.loads(json_path.read_text(encoding="utf-8")).get("episodes") or []
    except (OSError, ValueError):
        return None
    if not episodes:
        return None
    clips: list[Path] = []
    for ep in episodes:
        name = ep.get("name")
        if not name:
            return None
        clip = out_dir / f"{name}.mp4"
        if not clip.is_file() or clip.stat().st_size < MIN_CLIP_BYTES:
            return None
        clips.append(clip)
    return clips


def cut_episodes(
    video: Path,
    episodes: list[dict],
    out_dir: Path,
    copy: bool,
    force_cpu: bool = False,
    force: bool = False,
    fps: float | None = None,
) -> None:
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise SystemExit("找不到 ffmpeg：PATH 上没有，settings.yaml 的 asr.ffmpeg_path 也未配置。请先安装 ffmpeg。")
    if copy:
        label, vargs = "stream copy", []
    else:
        label, vargs = choose_video_args(ffmpeg, force_cpu)
    print(f"切割编码器: {label}")
    for ep in episodes:
        out = out_dir / f"{ep['name']}.mp4"
        if not force and out.is_file() and out.stat().st_size >= MIN_CLIP_BYTES:
            print(f"  跳过 {ep['name']}: 已存在 {out.name} (--force 重切)")
            continue
        length = ep["end"] - ep["start"]
        if fps:
            # The boundary frame is the hand-over card (or the black run's first
            # frame) and must NOT survive: a -t that lands exactly on a frame
            # time keeps that frame, so story #1 ended on one frame of the
            # 次回予告 card. One frame of margin makes the last frame the story's
            # real last picture.
            length = max(0.0, length - 1.0 / fps)
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{ep['start']:.3f}", "-i", str(video)]
        if copy:
            cmd += ["-t", f"{length:.3f}", "-c", "copy"]
        else:
            cmd += ["-t", f"{length:.3f}", *vargs, "-c:a", "aac", "-b:a", "192k"]
        cmd += [str(out)]
        print(f"  切割 {ep['name']}: {fmt_time(ep['start'])} -> {fmt_time(ep['end'])}")
        subprocess.run(cmd, check=True)


def main() -> int:
    p = argparse.ArgumentParser(description="检测标题卡并把多故事视频切成单集")
    p.add_argument("video", type=Path, help="输入视频, 如 input/935.mp4")
    p.add_argument("-o", "--output-dir", type=Path, default=Path("output"), help="输出目录 (默认 output/)")
    p.add_argument("--preview", action="store_true", help="只检测并生成预览图/报告, 不切割")
    p.add_argument("--episodes", type=int, default=None, help="期望集数 (默认: 自动, 每个标题卡开新一集)")
    p.add_argument("--interval", type=float, default=0.5, help="低频扫描间隔秒 (默认 0.5)")
    p.add_argument(
        "--sim", type=float, default=ANCHOR_SIM, help=f"锚定相似度: 每帧与区间首帧的最低相似度 (默认 {ANCHOR_SIM})"
    )
    p.add_argument(
        "--min-duration", type=float, default=MIN_CARD_DURATION, help=f"标题卡最短持续秒 (默认 {MIN_CARD_DURATION})"
    )
    p.add_argument("--pad", type=float, default=REFINE_PAD, help=f"精修扫描前后扩展秒 (默认 {REFINE_PAD})")
    p.add_argument("--copy", action="store_true", help="ffmpeg 流拷贝切割 (快, 但按关键帧对齐, 不精确)")
    p.add_argument("--cpu", action="store_true", help="强制 CPU (libx264) 重编码切割, 不尝试 GPU 编码器")
    p.add_argument("--keep-intro", action="store_true", help="第一集从 0:00 开始 (保留第一个标题卡前的 OP/引子)")
    p.add_argument(
        "--no-text-filter",
        action="store_true",
        help="关闭大标题文字校验 (默认丢弃没有标题文字的静态候选; --preview 下始终只标注不丢弃)",
    )
    p.add_argument(
        "--confirm",
        action="store_true",
        help="切割前打开标题卡联系表并在控制台等待 y/n 确认 (取消时退出码 2 并打开预览目录)",
    )
    p.add_argument(
        "--confirm-anomaly",
        action="store_true",
        help="无异常时直接切割不询问; 仅当检测到异常 (标题卡数量非 2 / 有集结尾未对齐黑帧 / "
        "单集时长不在 8~13 分钟) 时弹出联系表等待 y/n (取消时退出码 2 并打开预览目录); "
        "y/N 之外也可输入最后一集的新结尾时间 (如 22:49.95) 修正硬切进 ED 的结尾",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="即使 <输出目录>/<文件名>_split.json 与所有片段都已存在也重新检测并重切 (默认跳过已完成的分割)",
    )
    p.add_argument(
        "--end-ref-dir",
        type=Path,
        default=END_REF_DIR,
        help=f"结尾参考图目录, 其中的 end1.jpg / end2.jpg ... 对应第 1 / 2 ... 集的结尾卡 (默认 {END_REF_DIR})",
    )
    p.add_argument(
        "--end-ref-sim",
        type=float,
        default=END_REF_MIN_SIM,
        help=f"帧与参考结尾图的最低相似度, 低于它就不算命中 (默认 {END_REF_MIN_SIM})",
    )
    p.add_argument(
        "--no-end-ref",
        action="store_true",
        help="关闭参考结尾图, 只用黑帧对齐结尾 (参考图命中的时间优先于黑帧, 本参数可退回旧行为)",
    )
    p.add_argument(
        "--memory-dir",
        type=Path,
        default=MEMORY_DIR,
        help=f"分割记忆目录, 每个健康分割写一条 <集号>.json + patterns.json (默认 {MEMORY_DIR})",
    )
    p.add_argument(
        "--no-prior",
        action="store_true",
        help="忽略分割记忆的先验窗口, 整片扫描 (旧行为; 先验只决定在哪找, 不影响精确边界)",
    )
    p.add_argument(
        "--no-memory",
        action="store_true",
        help="不把本次分割结果写入分割记忆 (默认健康分割会记录, 供后续集数收窄搜索窗口)",
    )
    args = p.parse_args()

    if not args.video.is_file():
        raise SystemExit(f"文件不存在: {args.video}")

    # Re-running a launcher after a later stage failed must not re-detect (a
    # full scan costs minutes) nor re-encode existing clips.
    if not args.force:
        done = existing_split(args.output_dir, args.video.stem)
        if done is not None:
            print(f"已分割完成, 跳过 ({len(done)} 个片段已在 {args.output_dir}):")
            for clip in done:
                print(f"  {clip.name}  {clip.stat().st_size / 1024 / 1024:.1f} MiB")
            print("重新分割请加 --force。")
            return 0

    prior = load_split_prior(args.memory_dir)
    # Preview keeps NOTEXT candidates (labelled) so nothing is hidden; cut
    # mode drops them unless --no-text-filter.
    text_filter = not args.no_text_filter and not args.preview
    fps, duration, cards = detect_title_cards(
        args.video,
        args.interval,
        args.sim,
        args.min_duration,
        args.pad,
        text_filter=text_filter,
        prior=prior,
        use_prior=not args.no_prior,
    )

    print("\n检测到候选:")
    for i, c in enumerate(cards, 1):
        flags = []
        if c.abrupt_start:
            flags.append("硬切入场")
        if c.abrupt_end:
            flags.append("硬切出场")
        print(f"\n[{i}] {fmt_time(c.start)} - {fmt_time(c.end)}")
        print(f"    相似度: {c.similarity}")
        print(f"    持续: {c.duration:.3f}s   {' / '.join(flags)}")
        if not c.has_title_text:
            print("    ⚠️ 未检测到大标题文字")

    if not cards:
        print("\n⚠️ 没有检测到标题卡, 无法分割。可降低 --sim / --min-duration 后用 --preview 重试。")
        print("   例如: --sim 0.997 或 --min-duration 4")
        if text_filter:
            print("   若候选都因无大标题文字被丢弃，可用 --no-text-filter 关闭该校验再试。")
        return 1

    # Default: every card opens a new story, story #1 starts at the first card
    # and the OP/intro before it is discarded. --keep-intro keeps story #1
    # from 0:00 and splits only at cards[1:].
    if args.keep_intro:
        n_splits = None if args.episodes is None else args.episodes - 1
        split_cards = pick_split_cards(cards[1:], n_splits)
        bounds = [0.0] + [c.start for c in split_cards] + [duration]
    else:
        split_cards = pick_split_cards(cards, args.episodes)
        bounds = [c.start for c in split_cards] + [duration]

    n_ep = len(bounds) - 1
    names = episode_names(args.video.stem, n_ep)
    episodes = [{"name": names[i], "start": round(bounds[i], 3), "end": round(bounds[i + 1], 3)} for i in range(n_ep)]

    print("\n结尾对齐 (参考图优先, 未命中再按黑帧):")
    end_refs: list[tuple[str, np.ndarray] | None] = []
    if not args.no_end_ref:
        end_refs = load_end_refs(args.end_ref_dir)
        if any(end_refs):
            listing = ", ".join(f"第{i + 1}集={ref[0]}" for i, ref in enumerate(end_refs) if ref)
            print(f"  参考结尾图: {listing} (阈值 {args.end_ref_sim:.2f})")
        else:
            print(f"  ⚠️ {args.end_ref_dir} 下没有可用的 end1.jpg / end2.jpg, 只用黑帧对齐")
    adjust_episode_ends(args.video, fps, episodes, end_refs or None, args.end_ref_sim)

    print("\n建议分割方案:")
    for ep in episodes:
        print(f"  {ep['name']}: {fmt_time(ep['start'])} -> {fmt_time(ep['end'])}")
    if not args.keep_intro and split_cards:
        print(f"(已舍弃 {fmt_time(split_cards[0].start)} 之前的 OP/引子部分)")
    print(f"将切成 {n_ep} 集" + (" (检测到 >2 个标题卡, 注意确认是否真有 3 个故事)" if n_ep > 2 else ""))

    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.preview:
        save_preview(args.video, fps, cards, args.output_dir / "preview", episodes)

    result = {
        "source": args.video.name,
        "fps": round(fps, 3),
        "duration": round(duration, 3),
        "intro_discarded": (not args.keep_intro and bool(split_cards)),
        "episodes": episodes,
        "title_cards": [
            {
                "start": round(c.start, 3),
                "end": round(c.end, 3),
                "similarity": c.similarity,
                "abrupt_start": c.abrupt_start,
                "abrupt_end": c.abrupt_end,
                "has_title_text": c.has_title_text,
            }
            for c in cards
        ],
    }
    json_path = args.output_dir / f"{args.video.stem}_split.json"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n检测结果已写入 {json_path}")

    if args.preview:
        print("预览模式, 未切割。确认候选无误后去掉 --preview 重新运行。")
        return 0

    # Cut mode: refresh the preview so the contact sheet on disk always matches
    # what is actually cut (END rows show the reference card for a ref-located
    # end), not a stale 3-candidate sheet from an earlier preview run.
    preview_dir = args.output_dir / "preview"
    save_preview(args.video, fps, cards, preview_dir, episodes)

    if n_ep > 3 and not (args.confirm or args.confirm_anomaly):
        # Refusing to cut without evidence is only useful if the user can
        # inspect the candidates NOW — detection takes minutes, so the preview
        # frames are already saved above instead of making them re-run.
        print("⚠️ 集数超过 3, 很可能是误检。已跳过切割。")
        print(f"   请查看 {args.output_dir / 'preview'}/ 下的候选预览图确认。")
        print("   确认确实有多故事后，用 --episodes N 指定集数重跑切割。")
        return 1

    # --confirm: always ask. --confirm-anomaly: ask only on anomalies (the
    # user sees the contact sheet and decides even when >3 episodes, so the
    # hard refusal above is skipped in both confirm modes).
    issues: list[str] = []
    if args.confirm_anomaly:
        issues = split_anomalies(split_cards, episodes)
        if issues:
            print("\n⚠️ 检测到异常, 需人工确认:")
            for issue in issues:
                print(f"   - {issue}")

    # A last story left un-snapped usually means the story hard-cuts into the
    # ED with no black frame. Show the operator where that boundary most likely
    # is so they can type it at the prompt below instead of re-cutting by hand.
    if episodes and "end_frame" not in episodes[-1]:
        hint = suggest_tail_cut(args.video, fps, episodes[-1]["end"])
        if hint is not None:
            print(f"\n   提示: {fmt_time(hint)} 附近是最强的硬切, 且这里没有任何黑帧 —")
            print("         若那就是 ED 起点, 可在下面的确认里直接输入该时间作为最后一集的结尾。")

    if args.confirm or issues:
        _open_in_shell(preview_dir / "contact_sheet.jpg")
        while True:
            try:
                ans = input("\n按以上方案分割? [y/N] (也可输入最后一集的新结尾时间, 如 22:49.95): ")
            except EOFError:
                ans = ""
            override = parse_time_spec(ans)
            if override is not None:
                last = episodes[-1]
                floor = last["start"] + STORY_MIN_MINUTES * 60.0
                if not floor < override < last["end"]:
                    print(f"   无效: 最后一集结尾需在 {fmt_time(floor)} 与 {fmt_time(last['end'])} 之间。")
                    continue
                print(f"   最后一集结尾: {fmt_time(last['end'])} -> {fmt_time(override)}")
                last["end"] = round(override, 3)
                last.pop("end_frame", None)
                result["episodes"] = episodes
                json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"   (已更新 {json_path.name}; 联系表的 END 行仍是旧的结尾)")
                print("\n建议分割方案:")
                for ep in episodes:
                    print(f"  {ep['name']}: {fmt_time(ep['start'])} -> {fmt_time(ep['end'])}")
                continue
            if ans.strip().lower() in ("y", "yes"):
                break
            _open_in_shell(preview_dir)
            print(f"已取消。候选预览图在 {preview_dir}/，调整后重跑即可。")
            return 2

    cut_episodes(args.video, episodes, args.output_dir, args.copy, force_cpu=args.cpu, force=args.force, fps=fps)
    if args.no_memory:
        print("完成。")
        return 0
    # A healthy split is worth remembering: later runs then decode only the
    # windows it predicts instead of the whole broadcast.
    record = remember_split(args.memory_dir, result)
    if record is not None:
        print(f"分割记忆已更新: {record} (patterns.json 汇总同目录)")
    print("完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
