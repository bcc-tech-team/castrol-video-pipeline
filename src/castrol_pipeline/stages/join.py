"""Joining the two halves of a spoken video so the join cannot be seen.

The video model speaks a script reliably in takes of about 15 seconds and not in
one of 29 (invariant 36), so a video is made as part 1 and a continuation of it.
Three things show at the join, each measured on real pairs on 2026-12-31:

  * The continuation comes back ~1.2% narrower than the clip it continues, every
    time, so the whole picture steps sideways by a few pixels. Part 1 is resized
    to match for its WHOLE length: a constant change nobody can see happen.
  * The man is not quite where he was - usually 3-4 px, up to 33. Part 2 starts
    bent to where part 1 ended and relaxes to its own shape over 20 frames. A
    plain cross-fade ghosts the logo and hands instead.
  * Fine texture refreshes, which a 5-frame fade of what is left hides.

Now and then his hands are somewhere else entirely. No blending hides that;
`Join.jumped` says so, and the video stage remakes part 2.

Frames are streamed. Holding a part in memory is ~900 MB and the worker has 4 GB.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from ..common.errors import StageErrorCode, StageFailure

RELAX_FRAMES = 20
FADE_FRAMES = 5
#: How far the most-moved half a percent of the picture may jump. Real joins
#: that looked right measured 3 to 33; the one with a hand jump, 60 and up.
MAX_MOVE_PX = 45.0
#: How much of the picture may still be wrong once part 2 is bent to fit. Hands
#: that moved too far to follow come out small in `moved_px` (31 and 34 on two
#: joins with melting hands, 2026-12-31) and large here: 3.4% and 3.8%, where
#: twelve good joins were 0.6% or less.
MAX_MISMATCH = 0.015
#: A pixel is wrong when a colour is off by more than this, of 255.
MISMATCH_LEVEL = 40


def frames(path: Path) -> Iterator[np.ndarray]:
    cap = cv2.VideoCapture(str(path))
    try:
        while True:
            ok, frame = cap.read()
            if not ok:
                return
            yield frame
    finally:
        cap.release()


def _grey(x: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(x, cv2.COLOR_BGR2GRAY)


def _ease(t: float) -> float:
    """1 at 0, 0 at 1, flat at both ends."""
    return float(0.5 + 0.5 * np.cos(np.pi * min(max(t, 0.0), 1.0)))


@dataclass
class Join:
    #: Applied to every frame of part 1.
    match: np.ndarray
    #: Per-pixel movement from part 2's first frame to part 1's (matched) last.
    flow: np.ndarray
    left_over: np.ndarray

    @property
    def moved_px(self) -> float:
        return float(np.percentile(np.hypot(self.flow[..., 0], self.flow[..., 1]), 99.5))

    @property
    def mismatch(self) -> float:
        return float((np.abs(self.left_over).max(axis=-1) > MISMATCH_LEVEL).mean())

    @property
    def jumped(self) -> bool:
        return self.moved_px > MAX_MOVE_PX or self.mismatch > MAX_MISMATCH

    def part1(self, frame: np.ndarray) -> np.ndarray:
        h, w = frame.shape[:2]
        return cv2.warpAffine(
            frame, self.match, (w, h),
            flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE,
        )

    def part2(self, frame: np.ndarray, i: int) -> np.ndarray:
        if i < RELAX_FRAMES:
            frame = _bend(frame, self.flow, _ease((i + 1) / (RELAX_FRAMES + 1)))
        if i < FADE_FRAMES:
            fade = self.left_over * _ease((i + 1) / (FADE_FRAMES + 1))
            frame = np.clip(frame.astype(np.float32) + fade, 0, 255).astype(np.uint8)
        return frame


def _bend(frame: np.ndarray, flow: np.ndarray, amount: float) -> np.ndarray:
    h, w = frame.shape[:2]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    return cv2.remap(
        frame,
        (xx + flow[..., 0] * amount).astype(np.float32),
        (yy + flow[..., 1] * amount).astype(np.float32),
        cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE,
    )


def plan(last: np.ndarray, first: np.ndarray) -> Join:
    """How to join part 1, ending on `last`, to part 2, starting on `first`."""
    if last.shape != first.shape:
        raise StageFailure(
            f"the two parts differ in size: {last.shape} and {first.shape}",
            code=StageErrorCode.FFMPEG_FAILED,
        )
    warp = np.eye(2, 3, dtype=np.float32)
    try:
        _, warp = cv2.findTransformECC(
            _grey(last), _grey(first), warp, cv2.MOTION_AFFINE, (3, 200, 1e-6), None, 5
        )
    except cv2.error:
        # Too different to line up. Leave part 1 as it is; `jumped` will say so.
        warp = np.eye(2, 3, dtype=np.float32)
    out = Join(cv2.invertAffineTransform(warp), np.zeros((1, 1, 2)), np.zeros(1))
    matched = out.part1(last)
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    out.flow = cv2.GaussianBlur(dis.calc(_grey(matched), _grey(first), None), (0, 0), 6)
    diff = matched.astype(np.float32) - _bend(first, out.flow, 1.0).astype(np.float32)
    out.left_over = cv2.GaussianBlur(diff, (0, 0), 1.2)
    return out


def plan_files(part1: Path, part2: Path) -> Join:
    last = None
    for frame in frames(part1):
        last = frame
    first = next(frames(part2), None)
    if last is None or first is None:
        raise StageFailure("a video part has no frames", code=StageErrorCode.FFMPEG_FAILED)
    return plan(last, first)


def joined(part1: Path, part2: Path, *, part2_frames: int) -> Iterator[np.ndarray]:
    j = plan_files(part1, part2)
    for frame in frames(part1):
        yield j.part1(frame)
    for i, frame in enumerate(frames(part2)):
        if i >= part2_frames:
            return
        yield j.part2(frame, i)
