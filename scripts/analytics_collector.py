#!/usr/bin/env python3
"""Shadow-mode YouTube Shorts Analytics Collector & Comment Intelligence.

Collects YouTube Data API v3 metrics, optional YouTube Analytics API retention/swipe
metrics, and comment sentiment (gated behind comment_count >= 5), joining them with
/files/outputs/published_history.json and /files/outputs/scoreboard.csv.

Safety Guards:
1. Only `pipeline_version == "v2"` clips may feed `channel_learnings.json`
   (legacy `v1` clips are strictly read-only in `analytics_report.md`).
2. Analytics lag guard: if `data_api_views > 50` and `analytics_api_views == 0`,
   skip grading (`pending_analytics_lag`) and retry on the next cron run.
3. Comment intelligence gate: only fetch/classify comments when `comment_count >= 5`.
"""

from __future__ import annotations

import argparse
import base64
import csv
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from typing import Any


DEFAULT_HISTORY = "/files/outputs/published_history.json"
DEFAULT_SCOREBOARD = "/files/outputs/scoreboard.csv"
DEFAULT_ARCHIVE_DIR = "/files/outputs/archive"
DEFAULT_SNAPSHOTS = "/files/outputs/analytics_snapshots.json"
DEFAULT_LEARNINGS = "/files/outputs/channel_learnings.json"
DEFAULT_REPORT = "/files/outputs/analytics_report.md"


def _parse_iso(ts: str | None) -> dt.datetime | None:
    if not ts:
        return None
    s = str(ts).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except Exception:
        return None


def _extract_streamer_from_entry(entry: dict, sb_row: dict | None = None) -> str:
    if sb_row and sb_row.get("creator_credit"):
        cc = str(sb_row["creator_credit"]).strip().lstrip("@")
        if cc:
            return cc
    src = str(entry.get("source_stream_id") or (sb_row or {}).get("vod_file") or "").strip()
    if src:
        # e.g. "Wynnsanity_C3f_Z2hmP20_chunk1" or "IShowSpeed_qSyo5d-dVzA_chunk1.processing.mp4"
        head = src.split("_")[0].strip()
        if head and head.lower() not in ("raw", "vod", "chunk", "video"):
            return head
    return "unknown"


def _load_scoreboard(path: str) -> dict[str, dict]:
    by_title: dict[str, dict] = {}
    if not path or not os.path.exists(path):
        return by_title
    try:
        with open(path, "r", encoding="utf-8", errors="ignore", newline="") as f:
            for row in csv.DictReader(f):
                t = str(row.get("clip_title") or "").strip().lower()
                mp4 = str(row.get("output_mp4") or "").strip().lower()
                if t:
                    by_title[t] = row
                if mp4:
                    by_title[os.path.basename(mp4)] = row
    except Exception:
        pass
    return by_title


def _load_sidecar_meta(filename: str, outputs_dir: str, archive_dir: str) -> dict:
    if not filename:
        return {}
    stem = os.path.splitext(os.path.basename(filename))[0]
    for d in (outputs_dir, archive_dir):
        if not d or not os.path.isdir(d):
            continue
        exact = os.path.join(d, f"{stem}.json")
        if os.path.exists(exact):
            try:
                with open(exact, "r", encoding="utf-8", errors="ignore") as f:
                    return json.load(f)
            except Exception:
                pass
    return {}


def _get_youtube_access_token_from_n8n(
    cred_id: str = "uZZfE7BMA1T5wyqf",
    db_path: str = "/root/.n8n/database.sqlite",
    cfg_path: str = "/root/.n8n/config",
) -> tuple[str | None, list[str], str]:
    """Decrypt n8n YouTube OAuth2 credential and refresh an access token in memory only."""
    if not (os.path.exists(db_path) and os.path.exists(cfg_path)):
        return None, [], "n8n credential files not found"
    try:
        # Use Node's built-in crypto so AES-256-CBC EVP_BytesToKey matches n8n cleanly
        js = (
            "const sqlite3=require('/usr/local/lib/node_modules/n8n/node_modules/sqlite3');\n"
            "const crypto=require('crypto'),fs=require('fs'),https=require('https');\n"
            f"const cfg=JSON.parse(fs.readFileSync({json.dumps(cfg_path)},'utf8'));\n"
            "const encKey=cfg.encryptionKey;\n"
            f"const db=new sqlite3.Database({json.dumps(db_path)});\n"
            f"db.get('SELECT data FROM credentials_entity WHERE id=?',[{json.dumps(cred_id)}],(e,r)=>{{\n"
            "  if(e||!r){console.log(JSON.stringify({error:'cred_not_found'}));process.exit(0);}\n"
            "  const b=Buffer.from(r.data,'base64'),salt=b.slice(8,16),ct=b.slice(16);\n"
            "  let d=Buffer.alloc(0),p=Buffer.alloc(0);\n"
            "  while(d.length<48){p=crypto.createHash('md5').update(Buffer.concat([p,Buffer.from(encKey),salt])).digest();d=Buffer.concat([d,p]);}\n"
            "  const dec=crypto.createDecipheriv('aes-256-cbc',d.slice(0,32),d.slice(32,48));\n"
            "  const c=JSON.parse(Buffer.concat([dec.update(ct),dec.final()]).toString('utf8'));\n"
            "  const td=c.oauthTokenData||{};\n"
            "  const post=new URLSearchParams({client_id:c.clientId||'',client_secret:c.clientSecret||'',refresh_token:td.refresh_token||'',grant_type:'refresh_token'}).toString();\n"
            "  const req=https.request('https://oauth2.googleapis.com/token',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded','Content-Length':Buffer.byteLength(post)}},res=>{\n"
            "    let body='';res.on('data',x=>body+=x);res.on('end',()=>{console.log(body);process.exit(0);});\n"
            "  });\n"
            "  req.on('error',err=>{console.log(JSON.stringify({error:String(err)}));process.exit(0);});\n"
            "  req.write(post);req.end();\n"
            "});\n"
        )
        proc = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, timeout=20)
        lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
        if not lines:
            return None, [], f"node empty stdout (rc={proc.returncode}): {(proc.stderr or '')[:200]}"
        data = json.loads("\n".join(lines))
        tok = data.get("access_token")
        scopes = str(data.get("scope") or "").split()
        if tok:
            return tok, scopes, "ok"
        return None, scopes, str(data.get("error_description") or data.get("error") or "refresh_failed")
    except Exception as exc:
        return None, [], str(exc)


def _http_get_json(url: str, access_token: str | None = None, timeout: int = 20) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8", errors="ignore"))
    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read().decode("utf-8", errors="ignore"))
        except Exception:
            err_body = {"error": {"message": str(e)}}
        return e.code, err_body
    except Exception as e:
        return 0, {"error": {"message": str(e)}}


def fetch_youtube_data_stats(video_ids: list[str], access_token: str) -> dict[str, dict]:
    """Batch-fetch viewCount, likeCount, commentCount via YouTube Data API v3 (50 IDs/req)."""
    out: dict[str, dict] = {}
    clean_ids = [vid for vid in dict.fromkeys(video_ids) if vid]
    for i in range(0, len(clean_ids), 50):
        batch = clean_ids[i : i + 50]
        qs = urllib.parse.urlencode({"part": "statistics,snippet", "id": ",".join(batch)})
        code, body = _http_get_json(f"https://www.googleapis.com/youtube/v3/videos?{qs}", access_token)
        if code != 200:
            continue
        for item in body.get("items") or []:
            vid = str(item.get("id") or "")
            st = item.get("statistics") or {}
            sn = item.get("snippet") or {}
            out[vid] = {
                "data_api_views": int(st.get("viewCount") or 0),
                "likes": int(st.get("likeCount") or 0),
                "comment_count": int(st.get("commentCount") or 0),
                "yt_published_at": sn.get("publishedAt") or "",
            }
    return out


def fetch_youtube_analytics_stats(
    video_ids: list[str],
    start_date: str,
    end_date: str,
    access_token: str,
) -> tuple[bool, dict[str, dict], str]:
    """Fetch views, engagedViews, averageViewDuration, averageViewPercentage, subscribersGained."""
    if not video_ids:
        return True, {}, "no_videos"
    out: dict[str, dict] = {}
    clean_ids = [vid for vid in dict.fromkeys(video_ids) if vid]
    for i in range(0, len(clean_ids), 50):
        batch = clean_ids[i : i + 50]
        qs = urllib.parse.urlencode({
            "ids": "channel==MINE",
            "startDate": start_date,
            "endDate": end_date,
            "dimensions": "video",
            "filters": f"video=={','.join(batch)}",
            "metrics": "views,engagedViews,averageViewDuration,averageViewPercentage,subscribersGained",
        })
        code, body = _http_get_json(f"https://youtubeanalytics.googleapis.com/v2/reports?{qs}", access_token)
        if code in (401, 403):
            msg = str(((body.get("error") or {}).get("message")) or f"HTTP {code}")
            return False, {}, msg
        if code != 200:
            msg = str(((body.get("error") or {}).get("message")) or f"HTTP {code}")
            return False, {}, msg
        col_names = [c.get("name") for c in (body.get("columnHeaders") or [])]
        for row in body.get("rows") or []:
            rmap = dict(zip(col_names, row))
            vid = str(rmap.get("video") or "")
            if not vid:
                continue
            v = int(rmap.get("views") or 0)
            ev = int(rmap.get("engagedViews") or 0)
            out[vid] = {
                "analytics_api_views": v,
                "engaged_views": ev,
                "viewed_rate": round(ev / v, 4) if v > 0 else None,
                "avg_view_duration": float(rmap.get("averageViewDuration") or 0.0),
                "avg_view_pct": float(rmap.get("averageViewPercentage") or 0.0),
                "subs_gained": int(rmap.get("subscribersGained") or 0),
            }
    return True, out, "ok"


def fetch_video_comments(video_id: str, access_token: str, max_results: int = 30) -> list[str]:
    qs = urllib.parse.urlencode({
        "part": "snippet",
        "videoId": video_id,
        "maxResults": max_results,
        "order": "relevance",
        "textFormat": "plainText",
    })
    code, body = _http_get_json(f"https://www.googleapis.com/youtube/v3/commentThreads?{qs}", access_token)
    if code != 200:
        return []
    comments = []
    for item in body.get("items") or []:
        txt = (
            ((item.get("snippet") or {}).get("topLevelComment") or {})
            .get("snippet", {})
            .get("textDisplay", "")
        )
        txt = re.sub(r"\s+", " ", str(txt or "")).strip()
        if txt:
            comments.append(txt[:280])
    return comments


def classify_comments_heuristic_or_llm(comments: list[str], gemini_key: str | None = None) -> dict:
    """Classify comments into debate, pipeline_complaints, and tos_risk (only called when comment_count >= 5)."""
    if not comments:
        return {"debate_count": 0, "complaint_count": 0, "tos_risk_count": 0, "summary": "none"}
    complaint_re = re.compile(r"\b(cut\s*off|caption|subtitle|wrong\s*game|not\s*gta|clickbait|too\s*short|mid\s*sentence)\b", re.I)
    tos_re = re.compile(r"\b(pedophile|pedo|kys|kill\s*yourself|slur)\b", re.I)
    comp = sum(1 for c in comments if complaint_re.search(c))
    tos = sum(1 for c in comments if tos_re.search(c))
    debate = max(0, len(comments) - comp - tos)
    summary = f"{len(comments)} comments ({debate} debate/reaction, {comp} production complaints, {tos} tos_risk)"
    if gemini_key:
        try:
            prompt = (
                "Classify these YouTube Short comments JSON strictly with keys "
                '{"debate_count":int,"complaint_count":int,"tos_risk_count":int,"summary":str} '
                "(where complaint_count = viewers complaining about cutoffs/captions/wrong game/pacing, "
                "tos_risk_count = severe policy/harassment/CSAM accusations, debate_count = normal engagement/roasting):\n"
                + "\n".join(f"- {c}" for c in comments[:25])
            )
            payload = json.dumps({
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
            }).encode("utf-8")
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent?key={gemini_key}",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                txt = body["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(txt)
                if isinstance(parsed, dict) and "summary" in parsed:
                    return parsed
        except Exception:
            pass
    return {"debate_count": debate, "complaint_count": comp, "tos_risk_count": tos, "summary": summary}


def grade_snapshots(
    snapshots: list[dict],
    analytics_api_ready: bool,
    now_utc: dt.datetime | None = None,
    min_age_hours: float = 48.0,
) -> tuple[list[dict], dict]:
    """Apply the 3 safety guards and build read-only channel_learnings (v2 only!)."""
    now = now_utc or dt.datetime.now(dt.timezone.utc)
    graded_out: list[dict] = []
    v2_eligible: list[dict] = []

    for snap in snapshots:
        s = dict(snap)
        pub_dt = _parse_iso(s.get("published_at_iso") or s.get("yt_published_at"))
        age_h = ((now - pub_dt).total_seconds() / 3600.0) if pub_dt else 0.0
        s["age_hours"] = round(age_h, 1)
        pver = str(s.get("pipeline_version") or "v1")
        s["pipeline_version"] = pver

        d_views = int(s.get("data_api_views") or 0)
        a_views = int(s.get("analytics_api_views") or 0)

        # Guard 2: 24-72h YouTube Analytics API lag guard
        if analytics_api_ready and d_views > 50 and a_views == 0:
            s["grade_status"] = "pending_analytics_lag"
            graded_out.append(s)
            continue

        if age_h < min_age_hours:
            s["grade_status"] = "too_young"
            graded_out.append(s)
            continue

        # Classify failure mode
        if d_views < 100:
            s["failure_bucket"] = "distribution_or_low_seed"
        elif analytics_api_ready and (s.get("avg_view_pct") or 0.0) < 60.0:
            s["failure_bucket"] = "hook_or_retention_drop"
        else:
            s["failure_bucket"] = "healthy_or_pending_retention"

        s["grade_status"] = "graded"
        graded_out.append(s)

        # Guard 1: ONLY v2 clips may feed channel_learnings.json
        if pver == "v2":
            v2_eligible.append(s)

    # Build v2-only learnings
    by_streamer: dict[str, list[dict]] = defaultdict(list)
    by_game_arch: dict[str, list[dict]] = defaultdict(list)
    for s in v2_eligible:
        by_streamer[str(s.get("streamer") or "unknown")].append(s)
        key = f"{s.get('detected_game') or 'Unknown'}::{s.get('archetype') or 'UNKNOWN'}"
        by_game_arch[key].append(s)

    streamer_cooldowns = []
    for streamer, items in sorted(by_streamer.items()):
        if len(items) < 5:
            continue
        sorted_items = sorted(items, key=lambda x: str(x.get("published_at_iso") or ""))
        oldest = _parse_iso(sorted_items[0].get("published_at_iso"))
        newest = _parse_iso(sorted_items[-1].get("published_at_iso"))
        span_days = ((newest - oldest).total_seconds() / 86400.0) if (oldest and newest) else 0.0
        if span_days < 7.0:
            continue
        low_perf = [x for x in sorted_items[-5:] if int(x.get("data_api_views") or 0) < 100 or (analytics_api_ready and (x.get("avg_view_pct") or 0.0) < 55.0)]
        if len(low_perf) >= 5:
            streamer_cooldowns.append({
                "streamer": streamer,
                "cooldown_days": 14,
                "reason": "5+ consecutive v2 Shorts underperforming over >=7 days",
            })

    top_v2 = sorted(
        [x for x in v2_eligible if int(x.get("data_api_views") or 0) >= 300],
        key=lambda x: (float(x.get("avg_view_pct") or 0.0), int(x.get("data_api_views") or 0)),
        reverse=True,
    )[:3]

    learnings = {
        "schema_version": 1,
        "mode": "shadow",
        "generated_at_iso": now.isoformat(),
        "analytics_api_ready": analytics_api_ready,
        "v2_graded_count": len(v2_eligible),
        "v1_ignored_for_learnings": sum(1 for x in graded_out if x.get("pipeline_version") != "v2"),
        "streamer_cooldowns": streamer_cooldowns,
        "top_v2_video_ids": [x.get("videoId") for x in top_v2],
        "game_archetype_stats": {
            k: {
                "count": len(v),
                "avg_views": round(sum(int(i.get("data_api_views") or 0) for i in v) / len(v), 1),
                "avg_likes": round(sum(int(i.get("likes") or 0) for i in v) / len(v), 1),
            }
            for k, v in sorted(by_game_arch.items())
        },
    }
    return graded_out, learnings


def render_report_md(
    snapshots: list[dict],
    learnings: dict,
    analytics_api_msg: str,
    scopes: list[str],
) -> str:
    v1 = [s for s in snapshots if s.get("pipeline_version") != "v2"]
    v2 = [s for s in snapshots if s.get("pipeline_version") == "v2"]

    lines = [
        "# YouTube Shorts Shadow Analytics Report",
        "",
        f"- **Generated (UTC)**: `{learnings.get('generated_at_iso')}`",
        f"- **Mode**: `SHADOW (read-only; v1 clips excluded from channel_learnings.json)`",
        f"- **YouTube Analytics API Ready**: `{learnings.get('analytics_api_ready')}` ({analytics_api_msg})",
        f"- **Active OAuth Scopes**: `{', '.join(scopes) if scopes else 'none'}`",
        f"- **Published Shorts Tracked**: `{len(snapshots)}` total (`{len(v2)}` v2, `{len(v1)}` legacy v1)",
        "",
    ]

    if not learnings.get("analytics_api_ready"):
        lines += [
            "> [!IMPORTANT]",
            "> YouTube Data API v3 is working (views, likes, comments), but **YouTube Analytics API** (`engagedViews`, `averageViewDuration`, `averageViewPercentage`) is not enabled/consented yet.",
            "> Enable `youtubeanalytics.googleapis.com` in Google Cloud Console (`project 259959645486`) and add `https://www.googleapis.com/auth/yt-analytics.readonly` to your n8n YouTube OAuth2 credential to unlock retention & swipe-away metrics.",
            "",
        ]

    # Top performers overall (read-only benchmark)
    top_all = sorted(snapshots, key=lambda x: int(x.get("data_api_views") or 0), reverse=True)[:10]
    lines += [
        "## Top 10 Shorts by Views (Historical Benchmark)",
        "",
        "| Ver | Views | Likes | Comments | Streamer | Archetype | Title |",
        "| :--- | ---: | ---: | ---: | :--- | :--- | :--- |",
    ]
    for s in top_all:
        lines.append(
            f"| {s.get('pipeline_version')} | {s.get('data_api_views', 0)} | {s.get('likes', 0)} | "
            f"{s.get('comment_count', 0)} | {s.get('streamer')} | {s.get('archetype')} | "
            f"{str(s.get('title') or '')[:52]} |"
        )

    # Streamer summary
    by_str: dict[str, list[dict]] = defaultdict(list)
    for s in snapshots:
        by_str[str(s.get("streamer") or "unknown")].append(s)
    lines += [
        "",
        "## Streamer Summary (All Historical Clips — Read-Only)",
        "",
        "| Streamer | Clips | Total Views | Avg Views | Total Likes | Total Comments |",
        "| :--- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for st_name, items in sorted(by_str.items(), key=lambda kv: sum(int(i.get("data_api_views") or 0) for i in kv[1]), reverse=True):
        tv = sum(int(i.get("data_api_views") or 0) for i in items)
        tl = sum(int(i.get("likes") or 0) for i in items)
        tc = sum(int(i.get("comment_count") or 0) for i in items)
        lines.append(f"| {st_name} | {len(items)} | {tv} | {round(tv / len(items), 1)} | {tl} | {tc} |")

    # Archetype summary
    by_arch: dict[str, list[dict]] = defaultdict(list)
    for s in snapshots:
        by_arch[str(s.get("archetype") or "UNKNOWN")].append(s)
    lines += [
        "",
        "## Archetype Summary (All Historical Clips — Read-Only)",
        "",
        "| Archetype | Clips | Total Views | Avg Views | Avg Likes |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for arch, items in sorted(by_arch.items(), key=lambda kv: sum(int(i.get("data_api_views") or 0) for i in kv[1]), reverse=True):
        tv = sum(int(i.get("data_api_views") or 0) for i in items)
        tl = sum(int(i.get("likes") or 0) for i in items)
        lines.append(f"| {arch} | {len(items)} | {tv} | {round(tv / len(items), 1)} | {round(tl / len(items), 1)} |")

    lines.append("")
    return "\n".join(lines)


def run_collector(
    history_path: str = DEFAULT_HISTORY,
    scoreboard_path: str = DEFAULT_SCOREBOARD,
    archive_dir: str = DEFAULT_ARCHIVE_DIR,
    snapshots_out: str = DEFAULT_SNAPSHOTS,
    learnings_out: str = DEFAULT_LEARNINGS,
    report_out: str = DEFAULT_REPORT,
    min_age_hours: float = 48.0,
) -> dict:
    if not os.path.exists(history_path):
        raise FileNotFoundError(f"Missing published history: {history_path}")
    with open(history_path, "r", encoding="utf-8", errors="ignore") as f:
        history = json.load(f)
    if not isinstance(history, list):
        history = []

    sb_map = _load_scoreboard(scoreboard_path)
    outputs_dir = os.path.dirname(history_path)
    token, scopes, tok_status = _get_youtube_access_token_from_n8n()
    if not token:
        raise RuntimeError(f"Unable to obtain YouTube OAuth token: {tok_status}")

    video_ids = [str(e.get("videoId") or "").strip() for e in history if e.get("videoId")]
    data_stats = fetch_youtube_data_stats(video_ids, token)

    now_utc = dt.datetime.now(dt.timezone.utc)
    start_date = (now_utc - dt.timedelta(days=90)).strftime("%Y-%m-%d")
    end_date = now_utc.strftime("%Y-%m-%d")
    analytics_ready, analytics_stats, analytics_msg = fetch_youtube_analytics_stats(
        video_ids, start_date, end_date, token
    )

    gemini_key = os.environ.get("GEMINI_API_KEY") or None
    raw_snapshots: list[dict] = []
    comments_fetched = 0
    for e in history:
        vid = str(e.get("videoId") or "").strip()
        if not vid:
            continue
        fn = str(e.get("filename") or "")
        sb_row = sb_map.get(fn.lower()) or sb_map.get(str(e.get("title") or "").strip().lower())
        sidecar = _load_sidecar_meta(fn, outputs_dir, archive_dir)
        d_stat = data_stats.get(vid, {})
        a_stat = analytics_stats.get(vid, {})
        c_count = int(d_stat.get("comment_count") or 0)

        # Guard 3: Gate comment fetching & Gemini classification behind comment_count >= 5
        comment_analysis = None
        if c_count >= 5:
            comments = fetch_video_comments(vid, token)
            comments_fetched += 1
            if comments:
                comment_analysis = classify_comments_heuristic_or_llm(comments, gemini_key=gemini_key)

        raw_snapshots.append({
            "videoId": vid,
            "url": e.get("url") or f"https://www.youtube.com/shorts/{vid}",
            "title": e.get("title") or "",
            "filename": fn,
            "pipeline_version": str(e.get("pipeline_version") or "v1"),
            "published_at_iso": e.get("published_at_iso") or d_stat.get("yt_published_at") or "",
            "streamer": _extract_streamer_from_entry(e, sb_row),
            "detected_game": sidecar.get("detected_game") or "Unknown",
            "archetype": e.get("archetype") or sidecar.get("narrative_archetype") or "UNKNOWN",
            "virality_score": float(e.get("virality_score") or 0.0),
            "duration_sec": float(sidecar.get("total_duration_sec") or (sb_row or {}).get("duration_sec") or 0.0),
            "data_api_views": int(d_stat.get("data_api_views") or 0),
            "likes": int(d_stat.get("likes") or 0),
            "comment_count": c_count,
            "analytics_api_views": int(a_stat.get("analytics_api_views") or 0),
            "engaged_views": a_stat.get("engaged_views"),
            "viewed_rate": a_stat.get("viewed_rate"),
            "avg_view_duration": a_stat.get("avg_view_duration"),
            "avg_view_pct": a_stat.get("avg_view_pct"),
            "subs_gained": a_stat.get("subs_gained"),
            "comment_analysis": comment_analysis,
        })

    graded, learnings = grade_snapshots(raw_snapshots, analytics_ready, now_utc=now_utc, min_age_hours=min_age_hours)
    report_md = render_report_md(graded, learnings, analytics_msg, scopes)

    for p, content in (
        (snapshots_out, json.dumps(graded, indent=2)),
        (learnings_out, json.dumps(learnings, indent=2)),
        (report_out, report_md),
    ):
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)

    return {
        "status": "ok",
        "videos_tracked": len(graded),
        "v2_graded": learnings["v2_graded_count"],
        "v1_excluded_from_learnings": learnings["v1_ignored_for_learnings"],
        "analytics_api_ready": analytics_ready,
        "analytics_msg": analytics_msg,
        "comments_analyzed_videos": comments_fetched,
        "report_out": report_out,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Shadow-mode YouTube Shorts analytics collector.")
    parser.add_argument("--history", default=DEFAULT_HISTORY)
    parser.add_argument("--scoreboard", default=DEFAULT_SCOREBOARD)
    parser.add_argument("--archive-dir", default=DEFAULT_ARCHIVE_DIR)
    parser.add_argument("--snapshots-out", default=DEFAULT_SNAPSHOTS)
    parser.add_argument("--learnings-out", default=DEFAULT_LEARNINGS)
    parser.add_argument("--report-out", default=DEFAULT_REPORT)
    parser.add_argument("--min-age-hours", type=float, default=48.0)
    args = parser.parse_args()
    res = run_collector(
        history_path=args.history,
        scoreboard_path=args.scoreboard,
        archive_dir=args.archive_dir,
        snapshots_out=args.snapshots_out,
        learnings_out=args.learnings_out,
        report_out=args.report_out,
        min_age_hours=args.min_age_hours,
    )
    print(json.dumps(res))


if __name__ == "__main__":
    main()
