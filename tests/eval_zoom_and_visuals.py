#!/usr/bin/env python3
"""
eval_zoom_and_visuals.py
------------------------
End-to-end benchmark and visual regression suite for:
  1. /files/zoom_choreographer.py (2-5 cooldown-spaced zooms, HOOK_PUSH, FACE_PUNCH, GAMEPLAY_PUNCH, FULLSCREEN_REACTION_PUNCH)
  2. Create Subtitle Binary timeline-segmented FFmpeg render (workflows/gta6_vision_shorts_workflow.json)
  3. CPU render speed (<= 26.0s on 35s 1080p60 clip), 720x1280 layout, zero black bars,
     pixel-diff verification (top cam zooms on FACE_PUNCH while bottom steady; bottom zooms on GAMEPLAY_PUNCH while top steady),
     A/V sync <= 40ms, zero audio clipping, and ASS placement at y=420/175 and y=1040.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import cv2
import numpy as np

WF_DEFAULT = "/files/workflows/gta6_vision_shorts_workflow.json"
FRAMES_DIR = "/files/temp/eval_zoom_frames"
CONCAT_PATH = "/files/temp/concatenated_clip.mp4"


def _probe_streams(path: str) -> dict:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "stream=codec_type,width,height,duration:format=duration",
            "-of", "json", path,
        ],
        timeout=10,
    ).decode("utf-8", errors="ignore")
    doc = json.loads(out)
    v_stream = next((s for s in doc.get("streams", []) if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in doc.get("streams", []) if s.get("codec_type") == "audio"), {})
    v_dur = float(v_stream.get("duration") or doc.get("format", {}).get("duration") or 0.0)
    a_dur = float(a_stream.get("duration") or doc.get("format", {}).get("duration") or 0.0)
    return {
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "v_dur": v_dur,
        "a_dur": a_dur,
        "av_sync_diff_ms": round(abs(v_dur - a_dur) * 1000.0, 2),
    }


def _extract_png(video_path: str, t_sec: float, out_png: str) -> bool:
    subprocess.run(
        [
            "ffmpeg", "-loglevel", "error", "-y", "-ss", f"{t_sec:.3f}",
            "-i", video_path, "-vframes", "1", out_png,
        ],
        check=True,
        timeout=15,
    )
    return os.path.exists(out_png)


def _volumedetect(video_path: str) -> float:
    res = subprocess.run(
        ["ffmpeg", "-i", video_path, "-vn", "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    m = re.search(r"max_volume:\s*([-\d\.]+)\s*dB", res.stderr)
    return float(m.group(1)) if m else -99.0


def _run_create_subtitle_binary(
    wf_path: str,
    clip_dur: float,
    words: list,
    screams: list,
    climax_quote: str = "",
    memes: list | None = None,
    skip_zoom: bool = False,
) -> dict:
    wf = json.load(open(wf_path, encoding="utf-8"))
    csb_js = next(n["parameters"]["jsCode"] for n in wf["nodes"] if n["name"] == "Create Subtitle Binary")

    clip_json = {
        "title": "Zoom Eval Test Clip",
        "viral_caption": "That crash came out of nowhere",
        "start_time": 0.0,
        "end_time": clip_dur,
        "climax_quote": climax_quote,
        "screams": screams,
        "memes": memes or [],
        "reaction_triggers": [{"start": s[0], "end": s[1]} for s in screams[:1]],
        "archetype": "Comedy/Shock",
    }
    sub_json = {"words": words}

    harness = f"""
const clipObj = {json.dumps(clip_json)};
const subObj = {json.dumps(sub_json)};
const $input = {{ first: () => ({{ json: clipObj }}), all: () => [{{ json: clipObj }}] }};
function $(name) {{
  if (name === '7d. Get Subtitles (SRT)') return {{ item: {{ json: subObj }}, last: () => ({{ json: subObj }}), first: () => ({{ json: subObj }}) }};
  if (name === 'Loop Clips') return {{ item: {{ json: clipObj }}, last: () => ({{ json: clipObj }}), first: () => ({{ json: clipObj }}) }};
  if (name === 'Parse Cam Config') return {{ last: () => ({{ json: {{ ai_found: true, cam_x: 26, cam_y: 285, cam_w: 286, cam_h: 166 }} }}) }};
  if (name === 'Get Meme List') return {{ item: {{ json: {{ stdout: "vine-boom-sound-effect_KT89XIq.mp3\\nhuh_37bAoRo.mp3\\n---DIMENSIONS---\\n1920x1080" }} }}, last: () => ({{ json: {{ stdout: "vine-boom-sound-effect_KT89XIq.mp3\\nhuh_37bAoRo.mp3\\n---DIMENSIONS---\\n1920x1080" }} }}) }};
  return {{ item: {{ json: {{}} }}, last: () => ({{ json: {{}} }}) }};
}}
{csb_js}
"""
    tmp_js = "/files/temp/_eval_csb_harness.js"
    open(tmp_js, "w", encoding="utf-8").write(harness)
    # Wrap JS main body cleanly inside async IIFE since top-level return is used by n8n Code node
    wrapped = "const res = (function() {\n" + harness + "\n})();\nconsole.log(JSON.stringify(res[0].json));\n"
    open(tmp_js, "w", encoding="utf-8").write(wrapped)
    env = dict(os.environ)
    if skip_zoom:
        env["SKIP_ZOOM_CHOREOGRAPHER"] = "1"
    else:
        env.pop("SKIP_ZOOM_CHOREOGRAPHER", None)
    out = subprocess.check_output(["node", tmp_js], env=env, timeout=20).decode("utf-8", errors="ignore").strip()
    return json.loads(out.splitlines()[-1])


def _synth_words(dur: float) -> list:
    tokens = ["BRO", "WATCH", "THIS", "RIGHT", "HERE", "WHAT", "IS", "HAPPENING", "OH", "MY", "GOD", "CRASH", "NO", "WAY", "COPS", "ARE", "EVERYWHERE", "RUN"]
    words = []
    t = 0.25
    idx = 0
    while t < dur - 0.5:
        w = tokens[idx % len(tokens)]
        words.append({"word": w, "start": round(t, 2), "end": round(t + 0.26, 2)})
        t += 0.42
        idx += 1
    return words


def _panel_mae(png_a: str, png_b: str, y0: int, y1: int) -> float:
    a = cv2.imread(png_a)
    b = cv2.imread(png_b)
    if a is None or b is None:
        return -1.0
    pa = a[y0:y1, :, :].astype(np.float32)
    pb = b[y0:y1, :, :].astype(np.float32)
    return float(np.mean(np.abs(pa - pb)))


def _check_no_black_bars(png_path: str) -> dict:
    img = cv2.imread(png_path)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    top_mean = float(np.mean(gray[0:14, 40:680]))
    bot_mean = float(np.mean(gray[1264:1278, 40:680]))
    # Also check vertical side strips in bottom gameplay
    left_mean = float(np.mean(gray[500:950, 0:10]))
    right_mean = float(np.mean(gray[500:950, 710:720]))
    return {
        "top_mean": round(top_mean, 2),
        "bot_mean": round(bot_mean, 2),
        "left_mean": round(left_mean, 2),
        "right_mean": round(right_mean, 2),
        "zero_black_bars": min(top_mean, bot_mean, left_mean, right_mean) > 4.0,
    }


def evaluate_all(wf_path: str = WF_DEFAULT, json_out: str | None = None) -> dict:
    os.makedirs(FRAMES_DIR, exist_ok=True)
    backup_concat = "/files/temp/_backup_concat_eval_zoom.mp4"
    backup_lt = "/files/temp/_backup_lt_eval_zoom.json"
    backup_sc = "/files/temp/_backup_sc_eval_zoom.json"
    backup_rms = "/files/temp/_backup_rms_eval_zoom.json"

    for src, dst in [
        (CONCAT_PATH, backup_concat),
        ("/files/temp/layout_timeline.json", backup_lt),
        ("/files/temp/screams.json", backup_sc),
        ("/files/temp/speech_rms.json", backup_rms),
    ]:
        if os.path.exists(src):
            shutil.copy2(src, dst)

    report = {}
    try:
        # ─────────────────────────────────────────────────────────────
        # TEST A: 35s 1080p60 CPU Render Speed + Audio + Resolution
        # ─────────────────────────────────────────────────────────────
        src_1080 = "/files/temp/test_concat_1.mp4"
        if os.path.exists(src_1080):
            subprocess.run(
                ["ffmpeg", "-loglevel", "error", "-y", "-i", src_1080, "-t", "35.0", "-c", "copy", CONCAT_PATH],
                check=True,
                timeout=20,
            )
            subprocess.run(
                ["python3", "/files/clip_layout_timeline.py", CONCAT_PATH, "/files/temp/layout_timeline.json"],
                check=True,
                timeout=15,
            )
            subprocess.run(
                ["ffmpeg", "-loglevel", "error", "-y", "-i", CONCAT_PATH, "-vn", "-acodec", "libmp3lame", "-q:a", "5", "/files/temp/temp_audio.mp3"],
                check=True,
                timeout=15,
            )
            if os.path.exists("/files/scream_detector.py"):
                subprocess.run(["python3", "/files/scream_detector.py", "/files/temp/temp_audio.mp3", "/files/temp/screams.json"], check=True, timeout=15)
            # Extract RMS bandpass for 35s clip
            pcm = subprocess.check_output(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", CONCAT_PATH, "-vn", "-af", "highpass=f=300,lowpass=f=3400", "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1"], timeout=15)
            import struct, math
            step = 320
            samples_i = struct.unpack("<" + str(len(pcm) // 2) + "h", pcm)
            rms = [round(20 * math.log10(max(1e-5, math.sqrt(sum(s * s for s in samples_i[i:i + step]) / max(1, len(samples_i[i:i + step]))) / 32768.0)), 2) for i in range(0, len(samples_i), step)]
            p25 = sorted(rms)[len(rms) // 4] if rms else -55.0
            open("/files/temp/speech_rms.json", "w").write(json.dumps({"frame_ms": 20, "threshold_db": round(max(-40.0, min(-26.0, p25 + 6.5)), 2), "p25_db": round(p25, 2), "rms_db": rms}))

            screams_35 = json.load(open("/files/temp/screams.json")) if os.path.exists("/files/temp/screams.json") else [[6.2, 8.1]]
            csb_out = _run_create_subtitle_binary(
                wf_path, 35.0, _synth_words(35.0), screams_35,
                climax_quote="oh my god crash", memes=[{"file": "vine-boom", "timestamp": 6.5, "volume": 0.28}],
                skip_zoom=False,
            )
            z_doc_35 = json.load(open("/files/temp/zoom_events.json"))
            cmd_35 = csb_out["command"]
            out_35 = re.findall(r'"([^"]+\.render\.mp4)"', cmd_35)[-1]
            t0 = time.time()
            subprocess.run(cmd_35, shell=True, check=True, timeout=60)
            render_35_s = round(time.time() - t0, 2)
            probe_35 = _probe_streams(out_35)
            max_vol_35 = _volumedetect(out_35)
            seam_png_35 = os.path.join(FRAMES_DIR, "seam_35s_1080p.png")
            _extract_png(out_35, 1.0, seam_png_35)
            f35_ev = next((e for e in z_doc_35.get("events", []) if e.get("type") == "FACE_PUNCH"), None)
            g35_ev = next((e for e in z_doc_35.get("events", []) if e.get("type") == "GAMEPLAY_PUNCH"), None)
            if f35_ev:
                _extract_png(out_35, round(0.5 * (f35_ev["start"] + f35_ev["end"]), 2), os.path.join(FRAMES_DIR, "during_face_35s.png"))
            if g35_ev:
                _extract_png(out_35, round(0.5 * (g35_ev["start"] + g35_ev["end"]), 2), os.path.join(FRAMES_DIR, "during_game_35s.png"))
            bar_35 = _check_no_black_bars(seam_png_35)
            ass_txt_35 = open("/files/temp/subs.ass", encoding="utf-8").read()

            report["speed_35s_1080p60"] = {
                "render_time_sec": render_35_s,
                "zoom_analysis_time_sec": z_doc_35.get("analysis_time_sec"),
                "zoom_events": z_doc_35.get("events"),
                "probe": probe_35,
                "max_volume_db": max_vol_35,
                "zero_audio_clipping": max_vol_35 <= -0.5,
                "black_bars": bar_35,
                "has_viral_caption_pos": ("pos(360,420)" in ass_txt_35 or "pos(360,175)" in ass_txt_35),
                "has_viral_subs_pos": "pos(360,1040)" in ass_txt_35,
                "seam_png": seam_png_35,
            }

        # ─────────────────────────────────────────────────────────────
        # TEST B: Dual Pixel-Diff Verification (FACE_PUNCH vs GAMEPLAY_PUNCH) on 1080p60 SPLIT_PIP clip
        # ─────────────────────────────────────────────────────────────
        src_b = "/files/temp/test_concat_1.mp4"
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", src_b, "-t", "26.0", "-c", "copy", CONCAT_PATH], check=True, timeout=20)
        subprocess.run(["python3", "/files/clip_layout_timeline.py", CONCAT_PATH, "/files/temp/layout_timeline.json"], check=True, timeout=15)
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", CONCAT_PATH, "-vn", "-acodec", "libmp3lame", "-q:a", "5", "/files/temp/temp_audio.mp3"], check=True, timeout=15)
        if os.path.exists("/files/scream_detector.py"):
            subprocess.run(["python3", "/files/scream_detector.py", "/files/temp/temp_audio.mp3", "/files/temp/screams.json"], check=True, timeout=15)

        screams_b = json.load(open("/files/temp/screams.json")) if os.path.exists("/files/temp/screams.json") else []
        lt_b = json.load(open("/files/temp/layout_timeline.json"))
        dur_b = float(lt_b.get("clip_duration") or 26.0)
        words_b = _synth_words(dur_b)

        # Render zoomed version cleanly via workflow Create Subtitle Binary
        csb_zoom = _run_create_subtitle_binary(wf_path, dur_b, words_b, screams_b, climax_quote="", memes=[], skip_zoom=False)
        z_doc_b = json.load(open("/files/temp/zoom_events.json"))
        out_zoom_b = re.findall(r'"([^"]+\.render\.mp4)"', csb_zoom["command"])[-1]
        t_zb = time.time()
        subprocess.run(csb_zoom["command"], shell=True, check=True, timeout=60)
        render_b_s = round(time.time() - t_zb, 2)

        # Render unzoomed baseline for exact per-panel pixel-diff comparison
        open("/files/temp/zoom_events.json", "w").write(json.dumps({"events": []}))
        csb_base = _run_create_subtitle_binary(wf_path, dur_b, words_b, screams_b, climax_quote="", memes=[], skip_zoom=True)
        out_base_b = "/files/temp/_eval_unzoomed_base.mp4"
        cmd_base = csb_base["command"].replace(re.findall(r'"([^"]+\.render\.mp4)"', csb_base["command"])[-1], out_base_b)
        subprocess.run(cmd_base, shell=True, check=True, timeout=60)

        events_b = z_doc_b.get("events", [])
        face_ev = next((e for e in events_b if e.get("type") == "FACE_PUNCH"), None)
        game_ev = next((e for e in events_b if e.get("type") == "GAMEPLAY_PUNCH"), None)

        face_check = {"tested": False}
        if face_ev:
            t_mid = round(0.5 * (face_ev["start"] + face_ev["end"]), 2)
            t_pre = round(max(0.2, face_ev["start"] - 0.5), 2)
            z_png = os.path.join(FRAMES_DIR, "during_face_punch.png")
            u_png = os.path.join(FRAMES_DIR, "unzoomed_at_face.png")
            b_png = os.path.join(FRAMES_DIR, "before_face_punch.png")
            _extract_png(out_zoom_b, t_mid, z_png)
            _extract_png(out_base_b, t_mid, u_png)
            _extract_png(out_zoom_b, t_pre, b_png)
            # Exclude y=380..450 seam & y=1000..1120 sub strip; compare cam y=20..360 and game y=470..960
            top_mae = _panel_mae(z_png, u_png, 20, 360)
            bot_mae = _panel_mae(z_png, u_png, 470, 960)
            face_check = {
                "tested": True,
                "event": face_ev,
                "t_mid": t_mid,
                "top_cam_diff_mae": round(top_mae, 3),
                "bottom_game_diff_mae": round(bot_mae, 3),
                "pass": top_mae >= 8.0 and bot_mae <= 2.5,
                "png": z_png,
            }

        game_check = {"tested": False}
        if game_ev:
            t_mid = round(0.5 * (game_ev["start"] + game_ev["end"]), 2)
            t_pre = round(max(0.2, game_ev["start"] - 0.5), 2)
            z_png = os.path.join(FRAMES_DIR, "during_gameplay_punch.png")
            u_png = os.path.join(FRAMES_DIR, "unzoomed_at_gameplay.png")
            b_png = os.path.join(FRAMES_DIR, "before_gameplay_punch.png")
            _extract_png(out_zoom_b, t_mid, z_png)
            _extract_png(out_base_b, t_mid, u_png)
            _extract_png(out_zoom_b, t_pre, b_png)
            top_mae = _panel_mae(z_png, u_png, 20, 360)
            bot_mae = _panel_mae(z_png, u_png, 470, 960)
            game_check = {
                "tested": True,
                "event": game_ev,
                "t_mid": t_mid,
                "top_cam_diff_mae": round(top_mae, 3),
                "bottom_game_diff_mae": round(bot_mae, 3),
                "pass": bot_mae >= 6.0 and top_mae <= 2.5,
                "png": z_png,
            }

        # Verify cooldown spacing and count invariants across all events
        gaps_b = [round(events_b[i]["start"] - events_b[i - 1]["end"], 3) for i in range(1, len(events_b))]
        probe_b = _probe_streams(out_zoom_b)
        max_vol_b = _volumedetect(out_zoom_b)
        seam_png_b = os.path.join(FRAMES_DIR, "seam_live_hook_sub.png")
        _extract_png(out_zoom_b, 1.1, seam_png_b)

        report["live_pip_eval"] = {
            "render_time_sec": render_b_s,
            "event_count": len(events_b),
            "min_cooldown_gap_s": min(gaps_b) if gaps_b else 99.0,
            "events": events_b,
            "probe": probe_b,
            "max_volume_db": max_vol_b,
            "black_bars": _check_no_black_bars(seam_png_b),
            "face_punch_pixel_check": face_check,
            "gameplay_punch_pixel_check": game_check,
            "seam_png": seam_png_b,
        }

        # ─────────────────────────────────────────────────────────────
        # TEST C: Calm vs Confirmed SFX Gating & FULLSCREEN_CAM Transition
        # ─────────────────────────────────────────────────────────────
        # C1: Calm clip MUST receive 0 forced SFX even when memes list is non-empty
        open("/files/temp/screams.json", "w").write("[]")
        calm_zoom = [{"start": 0.0, "end": 1.5, "type": "HOOK_PUSH", "target": "BOTH", "factor": 1.08, "focus_x": 0.5, "focus_y": 0.45, "reason": "opening_hook", "score": 9.9},
                     {"start": 8.0, "end": 9.8, "type": "FACE_PUNCH", "target": "CAM", "factor": 1.18, "focus_x": 0.5, "focus_y": 0.42, "reason": "fallback_midpoint_retention", "score": 0.5}]
        open("/files/temp/zoom_events.json", "w").write(json.dumps({"events": calm_zoom}))
        # override _run_create_subtitle_binary inline with calm archetype
        wf_doc = json.load(open(wf_path, encoding="utf-8"))
        csb_src = next(n["parameters"]["jsCode"] for n in wf_doc["nodes"] if n["name"] == "Create Subtitle Binary")
        calm_js = """
const clipObj = {title:"Calm Cruise", viral_caption:"Cruising Vice City", start_time:0, end_time:22, climax_quote:"", screams:[], reaction_triggers:[], archetype:"Calm Exploration", memes:[{file:"vine-boom",timestamp:5.0,volume:0.95},{file:"huh",timestamp:12.0,volume:0.95}]};
const subObj = {words: """ + json.dumps(_synth_words(22.0)) + """};
const $input = { first: () => ({ json: clipObj }), all: () => [{ json: clipObj }] };
function $(name) {
  if (name === '7d. Get Subtitles (SRT)') return { item: { json: subObj }, last: () => ({ json: subObj }), first: () => ({ json: subObj }) };
  if (name === 'Loop Clips') return { item: { json: clipObj }, last: () => ({ json: clipObj }), first: () => ({ json: clipObj }) };
  if (name === 'Parse Cam Config') return { last: () => ({ json: { ai_found: true, cam_x: 26, cam_y: 285, cam_w: 286, cam_h: 166 } }) };
  if (name === 'Get Meme List') return { item: { json: { stdout: "vine-boom-sound-effect_KT89XIq.mp3\\nhuh_37bAoRo.mp3\\n---DIMENSIONS---\\n1920x1080" } }, last: () => ({ json: { stdout: "vine-boom-sound-effect_KT89XIq.mp3\\nhuh_37bAoRo.mp3\\n---DIMENSIONS---\\n1920x1080" } }) };
  return { item: { json: {} }, last: () => ({ json: {} }) };
}
const res = (function() { """ + csb_src + """ })();
console.log(JSON.stringify(res[0].json));
"""
        env_skip = dict(os.environ)
        env_skip["SKIP_ZOOM_CHOREOGRAPHER"] = "1"
        open("/files/temp/_eval_calm.js", "w").write(calm_js)
        calm_cmd = json.loads(subprocess.check_output(["node", "/files/temp/_eval_calm.js"], env=env_skip, timeout=15).decode().splitlines()[-1])["command"]
        calm_sfx_count = calm_cmd.count("/files/memes/")

        # C2: Confirmed shock clip with 4 overloaded SFX -> capped at <=2, volume in 0.25..0.30, >=4s apart
        loud_memes = [
            {"file": "vine-boom", "timestamp": 4.0, "volume": 0.90},
            {"file": "huh", "timestamp": 5.5, "volume": 0.10},
            {"file": "vine-boom", "timestamp": 9.5, "volume": 0.85},
            {"file": "huh", "timestamp": 15.0, "volume": 0.28},
        ]
        loud_res = _run_create_subtitle_binary(wf_path, 22.0, _synth_words(22.0), [[4.0, 6.2]], climax_quote="what happened", memes=loud_memes, skip_zoom=True)
        loud_cmd = loud_res["command"]
        loud_sfx_count = loud_cmd.count("/files/memes/")
        loud_vols = [float(v) for v in re.findall(r"volume=([\d\.]+),adelay=", loud_cmd)]

        # C3: Real Multi-Layout FULLSCREEN_GAME -> FULLSCREEN_CAM transition (/files/temp/raw_concatenated_clip.mp4)
        fs_src = "/files/temp/raw_concatenated_clip.mp4" if os.path.exists("/files/temp/raw_concatenated_clip.mp4") else src_b
        shutil.copy2(fs_src, CONCAT_PATH)
        subprocess.run(["python3", "/files/clip_layout_timeline.py", CONCAT_PATH, "/files/temp/layout_timeline.json"], check=True, timeout=15)
        lt_fs = json.load(open("/files/temp/layout_timeline.json"))
        dur_fs = float(lt_fs.get("clip_duration") or 15.78)
        fs_screams = [[5.2, 7.6]]
        open("/files/temp/screams.json", "w").write(json.dumps(fs_screams))
        subprocess.check_output(["python3", "/files/zoom_choreographer.py", CONCAT_PATH, "/files/temp/_eval_fs_zoom.json", "--layout", "/files/temp/layout_timeline.json", "--screams", "/files/temp/screams.json"], timeout=15)
        fs_doc = json.load(open("/files/temp/_eval_fs_zoom.json"))
        shutil.copy2("/files/temp/_eval_fs_zoom.json", "/files/temp/zoom_events.json")
        fs_csb = _run_create_subtitle_binary(wf_path, dur_fs, _synth_words(dur_fs), fs_screams, skip_zoom=True)
        fs_ass = open("/files/temp/subs.ass", encoding="utf-8").read()
        fs_cmd = fs_csb["command"]
        fs_out = "/files/temp/_eval_fs_cam.mp4"
        fs_cmd_ren = fs_cmd.replace(re.findall(r'"([^"]+\.render\.mp4)"', fs_cmd)[-1], fs_out)
        subprocess.run(fs_cmd_ren, shell=True, check=True, timeout=60)
        fs_png = os.path.join(FRAMES_DIR, "fullscreen_reaction_175.png")
        fs_ev = next((e for e in fs_doc.get("events", []) if e.get("type") == "FULLSCREEN_REACTION_PUNCH"), None)
        _extract_png(fs_out, round(0.5 * (fs_ev["start"] + fs_ev["end"]), 2) if fs_ev else 6.5, fs_png)
        has_fs_reaction = fs_ev is not None and 1.15 <= fs_ev.get("factor", 0) <= 1.22
        has_mixed_captions = ("pos(360,175)" in fs_ass)

        report["sfx_and_transition_gates"] = {
            "calm_sfx_count": calm_sfx_count,
            "loud_sfx_count": loud_sfx_count,
            "loud_sfx_vols": loud_vols,
            "has_fullscreen_reaction_punch": has_fs_reaction,
            "has_mixed_layout_captions_420_and_175": has_mixed_captions,
            "fullscreen_png": fs_png,
            "pass": (
                calm_sfx_count == 0
                and 1 <= loud_sfx_count <= 2
                and all(0.25 <= v <= 0.30 for v in loud_vols)
                and has_fs_reaction
                and has_mixed_captions
            ),
        }

        s35 = report.get("speed_35s_1080p60", {})
        lb = report.get("live_pip_eval", {})
        tc = report.get("sfx_and_transition_gates", {})
        report["exit_criteria_passed"] = bool(
            s35.get("render_time_sec", 999) <= 26.0
            and s35.get("probe", {}).get("width") == 720
            and s35.get("probe", {}).get("height") == 1280
            and s35.get("probe", {}).get("av_sync_diff_ms", 999) <= 40.0
            and s35.get("zero_audio_clipping")
            and s35.get("black_bars", {}).get("zero_black_bars")
            and s35.get("has_viral_caption_pos")
            and s35.get("has_viral_subs_pos")
            and 2 <= lb.get("event_count", 0) <= 5
            and lb.get("min_cooldown_gap_s", 0) >= 3.49
            and lb.get("probe", {}).get("av_sync_diff_ms", 999) <= 40.0
            and lb.get("face_punch_pixel_check", {}).get("pass")
            and lb.get("gameplay_punch_pixel_check", {}).get("pass")
            and tc.get("pass")
        )
    finally:
        for dst, src in [
            (CONCAT_PATH, backup_concat),
            ("/files/temp/layout_timeline.json", backup_lt),
            ("/files/temp/screams.json", backup_sc),
            ("/files/temp/speech_rms.json", backup_rms),
        ]:
            if os.path.exists(src):
                shutil.move(src, dst)

    if json_out:
        open(json_out, "w", encoding="utf-8").write(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--wf", default=WF_DEFAULT)
    p.add_argument("--json-out", default="/files/temp/zoom_eval_report.json")
    args = p.parse_args()
    evaluate_all(wf_path=args.wf, json_out=args.json_out)
