#!/usr/bin/env python3
"""
zoom_choreographer.py
---------------------
Situational, high-retention dynamic zoom director for GTA 6 / gaming Shorts.
Analyzes a jump-cut clip using:
  - /files/temp/layout_timeline.json (SPLIT_PIP / FULLSCREEN_CAM / FULLSCREEN_GAME)
  - /files/temp/screams.json
  - /files/temp/speech_rms.json
  - /files/temp/zoom_context.json (7d word timestamps, climax_quote, reaction_triggers)
  - Fast 2 fps (480x270) FFmpeg pipe dual-region optical-flow + frame-diff + YuNet face tracker

Emits 2 to 5 non-overlapping, cooldown-spaced (>=3.5s) zoom events to zoom_events.json:
  - HOOK_PUSH (0.0s-1.5s, 1.08x)
  - FACE_PUNCH (1.18x-1.30x on top cam only, eyes/mouth centered)
  - GAMEPLAY_PUNCH (1.16x-1.28x on bottom gameplay / FULLSCREEN_GAME only)
  - FULLSCREEN_REACTION_PUNCH (1.15x-1.22x centered on face_cx during FULLSCREEN_CAM)
"""

import argparse
import json
import math
import os
import re
import subprocess
import sys
import time
import cv2
import numpy as np

SAMPLE_W = 320
SAMPLE_H = 180
SAMPLE_FPS = 2.0

YUNET_PATHS = [
    "/files/face_detection_yunet.onnx",
    "/app/face_detection_yunet.onnx",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "face_detection_yunet.onnx"),
]

SHOCK_WORDS = {
    "WHAT", "WHY", "HOW", "BRO", "OMG", "WAIT", "NO", "NOO", "NOOO", "HAHA",
    "LOL", "LMAO", "INSANE", "CRAZY", "DEAD", "DIED", "WASTED", "BUSTED",
    "HELP", "STOP", "AYO", "WTH", "WTF", "SERIOUSLY", "LITERAL", "LITERALLY",
}

ACTION_WORDS = {
    "CRASH", "BOOM", "EXPLODE", "EXPLODED", "COPS", "POLICE", "SWAT",
    "CHOPPER", "BIKE", "CAR", "JUMP", "FLIP", "SHOT", "SHOOT", "RUN",
    "ESCAPE", "CHASE", "HIT", "SMASH", "FLY", "FLYING", "DRIVE", "KILL",
}


def _load_json(path: str, default=None):
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _load_yunet():
    for yp in YUNET_PATHS:
        if os.path.exists(yp):
            try:
                return cv2.FaceDetectorYN.create(yp, "", (SAMPLE_W, SAMPLE_H), 0.50, 0.3, 5000)
            except Exception:
                pass
    return None


def _probe_video(video_path: str) -> tuple[float, int, int]:
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,duration:format=duration",
                "-of", "json", video_path,
            ],
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).decode("utf-8", errors="ignore")
        doc = json.loads(out)
        streams = doc.get("streams") or [{}]
        fmt = doc.get("format") or {}
        w = int(streams[0].get("width") or 1920)
        h = int(streams[0].get("height") or 1080)
        dur = float(fmt.get("duration") or streams[0].get("duration") or 0.0)
        if dur > 0:
            return dur, w, h
    except Exception:
        pass
    cap = cv2.VideoCapture(video_path)
    if cap.isOpened():
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        n = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1920)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 1080)
        cap.release()
        return max(0.5, float(n) / max(1.0, fps)), w, h
    return 25.0, 1920, 1080


def _zscores(vals: list[float]) -> list[float]:
    if not vals:
        return []
    arr = np.asarray(vals, dtype=np.float32)
    med = float(np.median(arr))
    mad = float(np.median(np.abs(arr - med)))
    std = max(float(np.std(arr)), mad * 1.4826, 1e-3)
    return [float((v - med) / std) for v in arr]


def _seg_at_time(segments: list[dict], t: float) -> dict:
    for s in segments:
        if float(s.get("start", 0.0)) - 1e-4 <= t <= float(s.get("end", 0.0)) + 1e-4:
            return s
    return segments[-1] if segments else {"start": 0.0, "end": 999.0, "mode": "SPLIT_PIP", "cam_box": None, "face_cx": 0.5}


def _extract_visual_signals(
    video_path: str,
    segments: list[dict],
    src_w: int,
    src_h: int,
    clip_dur: float,
) -> tuple[list[dict], list[tuple[float, np.ndarray, tuple | None, str]]]:
    """
    2 fps sequential FFmpeg pipe scanning cam_box motion + gameplay optical-flow/frame-diff.
    Returns (samples, frame_cache) so YuNet only runs on <=6 selected zoom frames (< 0.1s).
    """
    frame_bytes = SAMPLE_W * SAMPLE_H * 3
    dt = 1.0 / SAMPLE_FPS

    samples = []
    frame_cache = []
    prev_gray = None
    prev_flow_small = None

    try:
        proc = subprocess.Popen(
            [
                "ffmpeg", "-loglevel", "error", "-threads", "0", "-an", "-sn", "-dn", "-i", video_path,
                "-vf", f"fps={SAMPLE_FPS},scale={SAMPLE_W}:{SAMPLE_H}:flags=fast_bilinear",
                "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        idx = 0
        while True:
            raw = proc.stdout.read(frame_bytes)
            if not raw or len(raw) < frame_bytes:
                break
            t = round(idx * dt, 3)
            if t > clip_dur + 0.25:
                break
            bgr = np.frombuffer(raw, dtype=np.uint8).reshape((SAMPLE_H, SAMPLE_W, 3)).copy()
            gray = cv2.GaussianBlur(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), (3, 3), 0)
            flow_small = cv2.resize(gray, (120, 68), interpolation=cv2.INTER_AREA)

            seg = _seg_at_time(segments, t)
            mode = str(seg.get("mode") or "FULLSCREEN_GAME")
            cam_box = seg.get("cam_box")

            # Compute scaled cam ROI and gameplay crop ROI in SAMPLE_W x SAMPLE_H space
            cam_roi = None
            if mode == "SPLIT_PIP" and isinstance(cam_box, (list, tuple)) and len(cam_box) == 4:
                bx, by, bw, bh = [float(v) for v in cam_box]
                sx = max(0, min(SAMPLE_W - 8, int(round(bx / max(1, src_w) * SAMPLE_W))))
                sy = max(0, min(SAMPLE_H - 8, int(round(by / max(1, src_h) * SAMPLE_H))))
                sw = max(8, min(SAMPLE_W - sx, int(round(bw / max(1, src_w) * SAMPLE_W))))
                sh = max(8, min(SAMPLE_H - sy, int(round(bh / max(1, src_h) * SAMPLE_H))))
                cam_roi = (sx, sy, sw, sh)

            # Gameplay 9:16 central band inside source frame
            gx1 = int(round(SAMPLE_W * 0.24))
            gx2 = int(round(SAMPLE_W * 0.76))
            gy1 = int(round(SAMPLE_H * 0.10))
            gy2 = int(round(SAMPLE_H * 0.92))

            cam_diff = 0.0
            game_diff = 0.0
            flow_mag = 0.0
            hot_x = 0.5
            hot_y = 0.5

            if prev_gray is not None:
                abs_diff = cv2.absdiff(gray, prev_gray).astype(np.float32)

                # Light optical flow on 120x68 downscale (~0.5ms/frame)
                try:
                    flow = cv2.calcOpticalFlowFarneback(
                        prev_flow_small, flow_small, None, 0.5, 2, 9, 1, 5, 1.1, 0
                    )
                    mag = np.sqrt(flow[..., 0] ** 2 + flow[..., 1] ** 2)
                    fgx1 = int(round(120 * 0.24))
                    fgx2 = int(round(120 * 0.76))
                    fgy1 = int(round(68 * 0.10))
                    fgy2 = int(round(68 * 0.92))
                    game_flow = mag[fgy1:fgy2, fgx1:fgx2]
                    if game_flow.size > 0:
                        flow_mag = float(np.percentile(game_flow, 85))
                except Exception:
                    flow_mag = 0.0

                if cam_roi is not None:
                    sx, sy, sw, sh = cam_roi
                    cam_patch = abs_diff[sy:sy + sh, sx:sx + sw]
                    cam_diff = float(np.mean(cam_patch)) if cam_patch.size else 0.0
                    # Zero out cam box from gameplay diff map so streamer waving doesn't trigger GAMEPLAY_PUNCH
                    game_map = abs_diff.copy()
                    game_map[sy:sy + sh, sx:sx + sw] = 0.0
                    g_sub = game_map[gy1:gy2, gx1:gx2]
                    game_diff = float(np.mean(g_sub)) if g_sub.size else 0.0
                elif mode == "FULLSCREEN_CAM":
                    cam_diff = float(np.mean(abs_diff))
                    g_sub = None
                else:
                    g_sub = abs_diff[gy1:gy2, gx1:gx2]
                    game_diff = float(np.mean(g_sub)) if g_sub.size else 0.0

                if g_sub is not None and g_sub.size > 0:
                    gh_s, gw_s = g_sub.shape
                    weights = np.maximum(0.0, g_sub - float(np.mean(g_sub)))
                    tot_w = float(np.sum(weights))
                    if tot_w > 1e-3:
                        ys, xs = np.mgrid[0:gh_s, 0:gw_s]
                        cx_raw = float(np.sum(xs * weights) / tot_w) / max(1, gw_s - 1)
                        cy_raw = float(np.sum(ys * weights) / tot_w) / max(1, gh_s - 1)
                        hot_x = round(max(0.28, min(0.72, 0.55 * cx_raw + 0.45 * 0.5)), 4)
                        hot_y = round(max(0.28, min(0.72, 0.55 * cy_raw + 0.45 * 0.5)), 4)

            face_cx_rel = 0.5
            if cam_roi is None:
                face_cx_rel = float(seg.get("face_cx", 0.5) or 0.5)
            else:
                sx, sy, sw, sh = cam_roi
                fc_px = float(seg.get("face_cx", 0.5) or 0.5) * SAMPLE_W
                if sx <= fc_px <= sx + sw:
                    face_cx_rel = round(max(0.25, min(0.75, (fc_px - sx) / max(1.0, sw))), 4)

            samples.append({
                "t": t,
                "mode": mode,
                "cam_diff": round(cam_diff, 4),
                "game_diff": round(game_diff, 4),
                "flow_mag": round(flow_mag, 4),
                "face_cx_rel": face_cx_rel,
                "face_cy_rel": 0.42,
                "hot_x": hot_x,
                "hot_y": hot_y,
            })
            frame_cache.append((t, bgr, cam_roi, mode))
            prev_gray = gray
            prev_flow_small = flow_small
            idx += 1
        proc.wait(timeout=5)
    except Exception:
        pass

    return samples, frame_cache


def _refine_face_focus_for_events(events: list[dict], frame_cache: list) -> None:
    """Run YuNet only on frames inside chosen FACE_PUNCH / HOOK_PUSH / FULLSCREEN_REACTION_PUNCH events."""
    if not frame_cache:
        return
    yunet = _load_yunet()
    if yunet is None:
        return
    for ev in events:
        if ev.get("target") not in ("CAM", "BOTH", "FULL"):
            continue
        st, en = float(ev["start"]), float(ev["end"])
        ev_frames = [fc for fc in frame_cache if st - 0.15 <= fc[0] <= en + 0.15][:3]
        if not ev_frames:
            mid = 0.5 * (st + en)
            ev_frames = [min(frame_cache, key=lambda fc: abs(fc[0] - mid))]
        xs, ys = [], []
        for _, bgr, cam_roi, mode in ev_frames:
            if mode not in ("SPLIT_PIP", "FULLSCREEN_CAM"):
                continue
            try:
                yunet.setInputSize((SAMPLE_W, SAMPLE_H))
                _, raw_faces = yunet.detect(bgr)
                if raw_faces is None or len(raw_faces) == 0:
                    continue
                best = None
                for row in raw_faces:
                    fx, fy, fw, fh, sc = float(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[-1])
                    if fw < 8 or fh < 8 or sc < 0.45:
                        continue
                    fcx_f = fx + fw * 0.5
                    fcy_f = fy + fh * 0.45
                    if cam_roi is not None:
                        sx, sy, sw, sh = cam_roi
                        if sx - 10 <= fcx_f <= sx + sw + 10 and sy - 10 <= fcy_f <= sy + sh + 10:
                            cand = (fw * fh, (fcx_f - sx) / max(1.0, sw), (fcy_f - sy) / max(1.0, sh))
                            if best is None or cand[0] > best[0]:
                                best = cand
                    else:
                        cand = (fw * fh, fcx_f / SAMPLE_W, fcy_f / SAMPLE_H)
                        if best is None or cand[0] > best[0]:
                            best = cand
                if best is not None:
                    xs.append(max(0.25, min(0.75, best[1])))
                    ys.append(max(0.26, min(0.58, best[2])))
            except Exception:
                pass
        if xs:
            ev["focus_x"] = round(float(np.median(xs)), 4)
            ev["focus_y"] = round(float(np.median(ys)), 4)


def _rms_energy_at(rms_doc: dict | None, t0: float, t1: float) -> tuple[float, float]:
    """Return (peak_above_thresh_db, mean_above_thresh_db) in [t0, t1]."""
    if not rms_doc or not isinstance(rms_doc.get("rms_db"), list):
        return 0.0, 0.0
    rms_arr = rms_doc["rms_db"]
    frame_s = float(rms_doc.get("frame_ms") or 20.0) / 1000.0
    thresh = float(rms_doc.get("threshold_db") or -34.0)
    i0 = max(0, int(math.floor(t0 / max(1e-4, frame_s))))
    i1 = min(len(rms_arr), int(math.ceil(t1 / max(1e-4, frame_s))))
    if i1 <= i0:
        return 0.0, 0.0
    sl = [float(x) for x in rms_arr[i0:i1]]
    above = [max(0.0, x - thresh) for x in sl]
    return max(above), sum(above) / len(above)


def _split_event_across_layouts(ev: dict, segments: list[dict], clip_dur: float) -> list[dict]:
    """Split a zoom event at layout_timeline boundaries so no FFmpeg trim crosses a layout mode transition."""
    st = max(0.0, float(ev["start"]))
    en = min(clip_dur, float(ev["end"]))
    if en - st < 0.3:
        return []
    cuts = [st, en]
    for s in segments:
        bs = float(s.get("start", 0.0))
        be = float(s.get("end", clip_dur))
        if st + 0.25 < bs < en - 0.25:
            cuts.append(bs)
        if st + 0.25 < be < en - 0.25:
            cuts.append(be)
    cuts = sorted(set(round(c, 3) for c in cuts))
    out = []
    for a, b in zip(cuts[:-1], cuts[1:]):
        if b - a < 0.35:
            continue
        mid = 0.5 * (a + b)
        seg = _seg_at_time(segments, mid)
        mode = str(seg.get("mode") or "SPLIT_PIP")
        item = dict(ev)
        item["start"] = a
        item["end"] = b
        item["mode"] = mode
        if mode == "FULLSCREEN_CAM" and item["type"] == "GAMEPLAY_PUNCH":
            item["type"] = "FULLSCREEN_REACTION_PUNCH"
            item["target"] = "FULL"
            item["factor"] = round(max(1.15, min(1.22, float(item["factor"]))), 3)
        elif mode == "FULLSCREEN_GAME" and item["type"] in ("FACE_PUNCH", "FULLSCREEN_REACTION_PUNCH"):
            item["type"] = "GAMEPLAY_PUNCH"
            item["target"] = "GAME"
            item["factor"] = round(max(1.16, min(1.28, float(item["factor"]))), 3)
        elif mode == "FULLSCREEN_CAM" and item["type"] == "FACE_PUNCH":
            item["type"] = "FULLSCREEN_REACTION_PUNCH"
            item["target"] = "FULL"
            item["factor"] = round(max(1.15, min(1.22, float(item["factor"]))), 3)
        out.append(item)
    return out


def plan_zoom_events(
    video_path: str,
    layout_doc: dict | None = None,
    screams_list: list | None = None,
    rms_doc: dict | None = None,
    context_doc: dict | None = None,
) -> dict:
    t_wall0 = time.time()
    clip_dur, src_w, src_h = _probe_video(video_path)
    if layout_doc and float(layout_doc.get("clip_duration") or 0) > 1.0:
        clip_dur = min(clip_dur, float(layout_doc["clip_duration"])) if abs(clip_dur - float(layout_doc["clip_duration"])) > 0.5 else clip_dur
        src_w = int(layout_doc.get("width") or src_w)
        src_h = int(layout_doc.get("height") or src_h)

    segments = (layout_doc or {}).get("segments") or [
        {"start": 0.0, "end": round(clip_dur, 3), "mode": "SPLIT_PIP", "cam_box": None, "face_cx": 0.5}
    ]
    samples, frame_cache = _extract_visual_signals(video_path, segments, src_w, src_h, clip_dur)

    screams = []
    for s in (screams_list or []):
        if isinstance(s, (list, tuple)) and len(s) >= 2:
            screams.append((float(s[0]), float(s[1])))

    words = (context_doc or {}).get("words") or []
    climax_quote = str((context_doc or {}).get("climax_quote") or "").strip().lower()
    climax_tokens = [w for w in re.findall(r"[a-z0-9']+", climax_quote) if len(w) >= 3]
    reaction_triggers = (context_doc or {}).get("reaction_triggers") or []

    # Compute climax span from matching words if present
    climax_spans = []
    if climax_tokens and words:
        w_clean = [re.sub(r"[^a-z0-9']", "", str(w.get("word") or "").lower()) for w in words]
        best_i, best_m = -1, 0
        win = max(2, len(climax_tokens))
        for i in range(max(1, len(w_clean) - 1)):
            sub = set(w_clean[i:min(len(w_clean), i + win + 2)])
            m = sum(1 for tok in climax_tokens if tok in sub)
            if m > best_m:
                best_m = m
                best_i = i
        if best_i >= 0 and best_m >= min(2, len(climax_tokens)):
            c_st = float(words[best_i].get("start") or 0.0)
            c_en = min(clip_dur, c_st + 2.4)
            climax_spans.append((c_st, c_en))

    for rt in reaction_triggers:
        if isinstance(rt, dict) and "start" in rt:
            rs = float(rt.get("start") or 0.0)
            re_t = float(rt.get("end") or (rs + 2.0))
            if re_t > rs:
                climax_spans.append((rs, re_t))

    cam_z = _zscores([s["cam_diff"] for s in samples])
    game_z = _zscores([s["game_diff"] + 2.2 * s["flow_mag"] for s in samples])

    # 1. Always schedule HOOK_PUSH (0.0s - 1.5s, 1.08x) snapped to 0.1s frames
    seg0 = _seg_at_time(segments, 0.4)
    hook_end = round(min(1.5, max(1.2, float(seg0.get("end") or 1.5))), 1)
    s0_slice = [s for s in samples if s["t"] <= hook_end] or samples[:2]
    hook_fcx = round(float(np.median([s["face_cx_rel"] for s in s0_slice])), 4) if s0_slice else 0.5
    hook_fcy = round(float(np.median([s["face_cy_rel"] for s in s0_slice])), 4) if s0_slice else 0.42
    hook_hx = round(float(np.median([s["hot_x"] for s in s0_slice])), 4) if s0_slice else 0.5
    hook_hy = round(float(np.median([s["hot_y"] for s in s0_slice])), 4) if s0_slice else 0.5

    hook_rms_pk, _ = _rms_energy_at(rms_doc, 0.0, hook_end)
    if seg0.get("mode") == "FULLSCREEN_CAM":
        hook_target, hook_fx, hook_fy = "FULL", hook_fcx, hook_fcy
    elif seg0.get("mode") == "FULLSCREEN_GAME":
        hook_target, hook_fx, hook_fy = "GAME", hook_hx, hook_hy
    elif hook_rms_pk >= 5.0 or any(sc0 <= hook_end and sc1 >= 0.0 for sc0, sc1 in screams):
        hook_target, hook_fx, hook_fy = "CAM", hook_fcx, hook_fcy
    else:
        hook_target, hook_fx, hook_fy = "BOTH", hook_fcx, hook_fcy

    chosen = [{
        "start": 0.0,
        "end": hook_end,
        "type": "HOOK_PUSH",
        "target": hook_target,
        "factor": 1.08,
        "focus_x": hook_fx,
        "focus_y": hook_fy,
        "reason": "opening_hook",
        "score": 9.9,
    }]

    # 2. Score sliding candidate windows (t >= hook_end + 3.5s cooldown)
    COOLDOWN = 3.5
    MIN_START = hook_end + COOLDOWN
    MAX_END = max(MIN_START + 1.2, clip_dur - 0.5)

    candidates = []
    dur_choices = (1.6, 2.0) if clip_dur < 28.0 else (1.8, 2.3)
    t_cur = round(MIN_START, 2)
    while t_cur + 1.4 <= MAX_END:
        for dur_cand in dur_choices:
            w0 = t_cur
            w1 = min(clip_dur - 0.3, w0 + dur_cand)
            if w1 - w0 < 1.25:
                continue
            mid = 0.5 * (w0 + w1)
            seg_m = _seg_at_time(segments, mid)
            mode_m = str(seg_m.get("mode") or "SPLIT_PIP")

            win_indices = [i for i, s in enumerate(samples) if w0 - 0.25 <= s["t"] <= w1 + 0.25]
            if not win_indices:
                continue

            c_peak_z = max(cam_z[i] for i in win_indices)
            g_peak_z = max(game_z[i] for i in win_indices)
            c_mean_diff = sum(samples[i]["cam_diff"] for i in win_indices) / len(win_indices)
            g_mean_diff = sum(samples[i]["game_diff"] for i in win_indices) / len(win_indices)
            g_mean_flow = sum(samples[i]["flow_mag"] for i in win_indices) / len(win_indices)

            rms_pk, rms_mean = _rms_energy_at(rms_doc, w0, w1)
            has_scream = any(max(w0, sc0) < min(w1, sc1) for sc0, sc1 in screams)
            has_climax = any(max(w0, cs0) < min(w1, cs1) for cs0, cs1 in climax_spans)

            # Word semantics in [w0, w1]
            shock_hits = 0
            action_hits = 0
            for wd in words:
                ws = float(wd.get("start") or 0.0)
                if w0 - 0.2 <= ws <= w1 + 0.2:
                    up = re.sub(r"[^A-Z0-9]", "", str(wd.get("word") or "").upper())
                    if up in SHOCK_WORDS:
                        shock_hits += 1
                    if up in ACTION_WORDS:
                        action_hits += 1

            face_score = (
                (2.4 if has_scream else 0.0)
                + (2.2 if has_climax else 0.0)
                + min(2.2, max(0.0, rms_pk / 7.5))
                + min(1.8, max(0.0, c_peak_z * 0.9))
                + min(1.5, shock_hits * 0.75)
            )
            game_score = (
                min(2.8, max(0.0, g_peak_z * 1.15))
                + min(1.4, g_mean_flow * 0.55)
                + min(1.2, action_hits * 0.65)
                + (1.2 if mode_m == "FULLSCREEN_GAME" else 0.0)
            )

            fcx_w = round(float(np.median([samples[i]["face_cx_rel"] for i in win_indices])), 4)
            fcy_w = round(float(np.median([samples[i]["face_cy_rel"] for i in win_indices])), 4)
            hx_w = round(float(np.median([samples[i]["hot_x"] for i in win_indices])), 4)
            hy_w = round(float(np.median([samples[i]["hot_y"] for i in win_indices])), 4)

            if mode_m == "FULLSCREEN_CAM":
                z_type = "FULLSCREEN_REACTION_PUNCH"
                z_target = "FULL"
                z_factor = round(max(1.15, min(1.22, 1.15 + 0.07 * min(1.0, max(0.0, (face_score - 1.0) / 6.0)))), 3)
                fx, fy = fcx_w, fcy_w
                best_sc = face_score + 0.8
                reason = "fullscreen_reaction"
            elif mode_m == "FULLSCREEN_GAME":
                z_type = "GAMEPLAY_PUNCH"
                z_target = "GAME"
                z_factor = round(max(1.16, min(1.28, 1.16 + 0.12 * min(1.0, max(0.0, (game_score - 0.8) / 5.2)))), 3)
                fx, fy = hx_w, hy_w
                best_sc = game_score + 0.8
                reason = "fullscreen_gameplay_action"
            else:
                # SPLIT_PIP: decide situational winner (FACE_PUNCH vs GAMEPLAY_PUNCH)
                f_factor = round(max(1.18, min(1.30, 1.18 + 0.12 * min(1.0, max(0.0, (face_score - 1.5) / 7.5)))), 3)
                g_factor = round(max(1.16, min(1.28, 1.16 + 0.12 * min(1.0, max(0.0, (game_score - 0.8) / 5.2)))), 3)
                w0_q = round(w0, 1)
                w1_q = round(w1, 1)
                candidates.append({
                    "start": w0_q,
                    "end": w1_q,
                    "type": "FACE_PUNCH",
                    "target": "CAM",
                    "factor": f_factor,
                    "focus_x": fcx_w,
                    "focus_y": fcy_w,
                    "reason": "climax_scream_face" if (has_scream or has_climax) else "vocal_face_spike",
                    "score": round(face_score, 3),
                    "alt_game_score": round(game_score, 3),
                })
                candidates.append({
                    "start": w0_q,
                    "end": w1_q,
                    "type": "GAMEPLAY_PUNCH",
                    "target": "GAME",
                    "factor": g_factor,
                    "focus_x": hx_w,
                    "focus_y": hy_w,
                    "reason": "gameplay_motion_flow_spike",
                    "score": round(game_score, 3),
                    "alt_face_score": round(face_score, 3),
                })
                continue

            candidates.append({
                "start": round(w0, 1),
                "end": round(w1, 1),
                "type": z_type,
                "target": z_target,
                "factor": z_factor,
                "focus_x": fx,
                "focus_y": fy,
                "reason": reason,
                "score": round(best_sc, 3),
            })
        t_cur = round(t_cur + 0.5, 2)

    def _fits_cooldown(cand: dict, existing: list[dict]) -> bool:
        for ex in existing:
            if cand["start"] < ex["end"] + COOLDOWN and cand["end"] + COOLDOWN > ex["start"]:
                return False
        return True

    # Determine target zoom count based on clip duration (2 to 5 total including HOOK_PUSH)
    max_total = 3 if clip_dur < 18.0 else (4 if clip_dur < 25.0 else 5)

    # First guarantee top-scoring event across types, plus encourage both FACE_PUNCH and GAMEPLAY_PUNCH
    # in SPLIT_PIP clips when valid peaks exist for each!
    candidates.sort(key=lambda c: c["score"], reverse=True)

    has_pip = any(str(s.get("mode")) == "SPLIT_PIP" for s in segments)
    if has_pip and max_total >= 3:
        # Pick strongest FACE_PUNCH first, then strongest non-colliding GAMEPLAY_PUNCH (or vice-versa depending on peak)
        best_face = next((c for c in candidates if c["type"] == "FACE_PUNCH" and _fits_cooldown(c, chosen)), None)
        best_game = next((c for c in candidates if c["type"] == "GAMEPLAY_PUNCH" and _fits_cooldown(c, chosen)), None)
        if best_face and best_game:
            if best_face["score"] >= best_game["score"]:
                chosen.append(best_face)
                g2 = next((c for c in candidates if c["type"] == "GAMEPLAY_PUNCH" and _fits_cooldown(c, chosen)), None)
                if g2:
                    chosen.append(g2)
            else:
                chosen.append(best_game)
                f2 = next((c for c in candidates if c["type"] == "FACE_PUNCH" and _fits_cooldown(c, chosen)), None)
                if f2:
                    chosen.append(f2)

    for c in candidates:
        if len(chosen) >= max_total:
            break
        if _fits_cooldown(c, chosen):
            # Prefer alternating target slightly if tied/close
            chosen.append(c)

    # Guarantee at least 2 zoom events if clip_dur >= 8s even on fallback calm clip
    if len(chosen) < 2 and clip_dur >= 8.0:
        f_start = round(max(hook_end + COOLDOWN, min(clip_dur - 2.0, clip_dur * 0.52)), 3)
        f_end = round(min(clip_dur - 0.3, f_start + 1.8), 3)
        if f_end - f_start >= 1.2:
            seg_f = _seg_at_time(segments, 0.5 * (f_start + f_end))
            mode_f = str(seg_f.get("mode") or "SPLIT_PIP")
            chosen.append({
                "start": f_start,
                "end": f_end,
                "type": "FULLSCREEN_REACTION_PUNCH" if mode_f == "FULLSCREEN_CAM" else ("GAMEPLAY_PUNCH" if mode_f == "FULLSCREEN_GAME" else "FACE_PUNCH"),
                "target": "FULL" if mode_f == "FULLSCREEN_CAM" else ("GAME" if mode_f == "FULLSCREEN_GAME" else "CAM"),
                "factor": 1.18,
                "focus_x": 0.5,
                "focus_y": 0.42 if mode_f != "FULLSCREEN_GAME" else 0.5,
                "reason": "fallback_midpoint_retention",
                "score": 0.5,
            })

    chosen.sort(key=lambda e: e["start"])
    _refine_face_focus_for_events(chosen, frame_cache)

    # Clean up internal helper keys and split across layout transitions safely
    split_events = []
    for ev in chosen:
        clean_ev = {
            "start": round(float(ev["start"]), 3),
            "end": round(float(ev["end"]), 3),
            "type": ev["type"],
            "target": ev["target"],
            "factor": round(float(ev["factor"]), 3),
            "focus_x": round(float(ev["focus_x"]), 4),
            "focus_y": round(float(ev["focus_y"]), 4),
            "reason": ev["reason"],
            "score": round(float(ev["score"]), 3),
        }
        split_events.extend(_split_event_across_layouts(clean_ev, segments, clip_dur))

    return {
        "clip_duration": round(clip_dur, 3),
        "width": src_w,
        "height": src_h,
        "analysis_time_sec": round(time.time() - t_wall0, 3),
        "event_count": len(split_events),
        "events": split_events,
    }


def main():
    parser = argparse.ArgumentParser(description="Situational dynamic zoom choreographer")
    parser.add_argument("video", help="Path to concatenated jump-cut clip mp4")
    parser.add_argument("output", nargs="?", default="/files/temp/zoom_events.json", help="Output zoom_events.json path")
    parser.add_argument("--layout", default="/files/temp/layout_timeline.json", help="Path to layout_timeline.json")
    parser.add_argument("--screams", default="/files/temp/screams.json", help="Path to screams.json")
    parser.add_argument("--rms", default="/files/temp/speech_rms.json", help="Path to speech_rms.json")
    parser.add_argument("--context", default="/files/temp/zoom_context.json", help="Path to zoom_context.json")
    args = parser.parse_args()

    layout_doc = _load_json(args.layout)
    screams_list = _load_json(args.screams, [])
    rms_doc = _load_json(args.rms)
    context_doc = _load_json(args.context)

    res = plan_zoom_events(
        args.video,
        layout_doc=layout_doc,
        screams_list=screams_list,
        rms_doc=rms_doc,
        context_doc=context_doc,
    )
    out_dir = os.path.dirname(os.path.abspath(args.output))
    if out_dir and not os.path.exists(out_dir):
        os.makedirs(out_dir, exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=2)
    print(json.dumps({"ok": True, "output": args.output, "event_count": res["event_count"], "analysis_time_sec": res["analysis_time_sec"]}))


if __name__ == "__main__":
    main()
