#!/usr/bin/env python3
"""
gta6_vision_director.py
-----------------------
Multimodal Vision Director for GTA 6 Viral Shorts Engine.

Reads /files/temp/gta6_candidates.json (Top 8 empirical peaks + 3x3 JPEG grids)
and /files/temp/global_summary.json, calls Gemini Vision (with multi-key/model
and deterministic fallback), and outputs rich clip objects directly compatible
with `5. Split Clips` and `Create Subtitle Binary` (eliminating Context Merge Agent).
"""

import argparse
import base64
from bisect import bisect_left
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request

GEMINI_KEY_FILES = [
    "/files/temp/n8n_gemini_key.txt",
    "/files/gemini_key.txt",
    "/files/temp/gemini_key.txt",
    "/files/temp/all_ai_creds.json",
]

SCOUT_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

EDITOR_MODELS = [
    "gemini-3-flash-preview",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
]

DEFAULT_MODELS = EDITOR_MODELS

GTA6_ARCHETYPES = [
    "OPEN_WORLD_CHAOS_OR_COP_CHASE",
    "LEONIDA_NPC_ENCOUNTER_OR_ROAST",
    "HOW_TO_TIP_OR_SECRET_DISCOVERY",
    "HUBRIS_WAGER_WASTED_KARMA",
    "COMEDIC_BANTER_OR_SARCASM",
    "STORY_CUTSCENE_OR_TWIST_REACTION",
]

# Part 1.3: Block ALL prepositions, articles, pronouns, auxiliaries, and transitive/perception verbs
TRANSITIVE_OR_DANGLING_WORDS = (
    "TO|A|AN|THE|OF|IN|ON|AT|FOR|WITH|FROM|BY|AND|OR|BUT|IF|IS|ARE|WAS|WERE|"
    "DO|DOES|DID|NOT|GOING|HAVE|HAS|MY|YOUR|OUR|THEIR|THIS|THAT|I|ME|HE|SHE|WE|THEY|"
    "WE'RE|I'M|IT'S|I'VE|WE'VE|YOU'VE|THEY'VE|HE'S|SHE'S|DON'T|DIDN'T|WASN'T|COULDN'T|WOULDN'T|SHOULDN'T|WON'T|CAN'T|"
    "LIKE|LOVE|HATE|DESPISE|WANT|NEED|KNOW|THINK|FEEL|SEE|SAW|LOOK|WATCH|GOT|GET|"
    "MAKE|MADE|TAKE|TOOK|GIVE|GAVE|PUT|SAY|SAID|TELL|TOLD|FIND|FOUND|LET|KEEP|TRY|TRIED|USE|USED|"
    "ACTUALLY|REALLY|JUST|VERY|TOO|TRULY|LITERALLY|DEFINITELY|TOTALLY|COMPLETELY|STILL|ALREADY|BEING|GETTING|COMING|TRYING"
)

DANGLING_HOOK_END_RE = re.compile(rf"\b({TRANSITIVE_OR_DANGLING_WORDS})\s*[.!?]*$", re.I)

CLICKBAIT_FORBIDDEN_IF_UNSPOKEN_RE = re.compile(
    r"\b(GLITCH(?:ES)?|HACK(?:S|ED|ING)?|EXPLOIT(?:S|ED)?|MOD(?:S|DED)?|SECRET\s+CODE|INFINITE\s+MONEY|INFINITE|BANNED|CHEAT(?:S|ING)?|ACID\s+LAB)\b",
    re.I,
)

BRAND_SAFE_BANNED_RE = re.compile(
    r"\b(COKE|COCAINE|HEROIN|METH(?:AMPHETAMINE)?|FENTANYL|SUICIDE|KILL\s+YOURSELF)\b",
    re.I,
)

WEAK_TAIL_FILLER_RE = re.compile(
    r"^(?:ok(?:ay)?|alright|anyway|yeah|yep|yup|no|uh+|um+|let'?s\s+see|hold\s+on|wait|one\s+sec(?:ond)?|hmm+)[.!?,\s]*$",
    re.I,
)

FILLER_OPENERS_RE = re.compile(r"^(and|so|but|then|or|because|though|uh+|um+)\b", re.I)

BANNED_HOOK_RE = re.compile(
    r"^(I CALLED TIME OUT|HE ACTUALLY FELL FOR IT|THAT DOES NOT COUNT|"
    r"MY WORST BLUNDER|MUST WATCH MOMENT|VIRAL MOMENT|NO WORDS|"
    r"NO AUDIO FOUND|NO TRANSCRIPT|UNDEFINED|NULL|ERROR|WATCH THIS CLIP)$",
    re.I,
)


RAW_INTERJECTION_START_RE = re.compile(
    r"^(?:whoa|woah|huh|yeah|yep|um+|uh+|wait|so|like|well|okay|ok|alright|i\s+mean)\b",
    re.I,
)
ROBOTIC_COPY_RE = re.compile(
    r"(?:^(?:the\s+)?(?:streamer|doc|creator|he|she|bro)\s+(?:reflects|tries|attempts|gets|experiences|reacts|breaks\s+down|explains|vents|discusses|shares|claims|declares|is\s+seen)\b|"
    r"\b(?:breaks\s+down|explains\s+(?:his|her|the)|vents\s+about|declares\s+himself)\b|"
    r"bro\s+really\s+said\s+[\"']|right\s+before\s+everything\s+went\s+sideways|"
    r"did\s+you\s+see\s+that\s+coming\s+at|fallback\s+offline\s+mode|watch\s+closely\s+around|"
    r"live\s+gameplay\s+(?:reaction\s+peak|moment(?:\s+at)?)|"
    r"^gta6_(?:peak_)?clip_\d+$|^crazy\s+leonida\s+moment\s+\d+$)",
    re.I,
)


def _extract_streamer_handle(cand_doc: dict | None = None, summary_doc: dict | None = None) -> str:
    """Resolve clean creator handle from cand_doc stream_file or sidecar .info.json."""
    if isinstance(cand_doc, dict):
        sf = str(cand_doc.get("stream_file") or os.path.basename(str(cand_doc.get("video_path") or ""))).strip()
        if sf:
            stem = re.sub(r"(\.processing)?\.mp4$", "", sf, flags=re.I)
            for base_dir in ("/files/inputs", os.path.dirname(str(cand_doc.get("video_path") or ""))):
                if not base_dir:
                    continue
                for suffix in (".processing.info.json", ".info.json"):
                    ip = os.path.join(base_dir, stem + suffix)
                    if os.path.isfile(ip):
                        info = _load_json(ip) or {}
                        uid = str(info.get("uploader_id") or "").strip().lstrip("@")
                        up = str(info.get("uploader") or info.get("channel") or "").strip().lstrip("@")
                        if re.match(r"^UC[A-Za-z0-9_-]{22}$", uid) and up:
                            uid = up
                        raw = uid or up
                        if raw:
                            return re.sub(r"\s+", "", raw)
            m = re.match(r"^([A-Za-z0-9_-]+?)_(?:vod_\d+|[A-Za-z0-9_-]{11})_chunk\d+", sf, re.I)
            if m:
                return m.group(1)
    if isinstance(summary_doc, dict):
        s_name = str(summary_doc.get("streamer_handle") or summary_doc.get("streamer_name") or "").strip().lstrip("@")
        if s_name and s_name.lower() not in {"streamer", "unknown"}:
            return s_name
    return ""


def _norm_alnum_tokens(text: str) -> list[str]:
    return [t.lower() for t in re.findall(r"[A-Za-z0-9']+", str(text or ""))]


def is_garbage_title_or_hook(text: str, transcript: str = "") -> bool:
    """Reject conversational interjection openers, verbatim first-6-word transcript copies, or robotic templates."""
    s = str(text or "").strip()
    if not s or len(s) < 6:
        return True
    if BANNED_HOOK_RE.match(s) or RAW_INTERJECTION_START_RE.match(s) or ROBOTIC_COPY_RE.search(s):
        return True
    toks = _norm_alnum_tokens(s)
    if len(toks) < 3:
        return True
    if transcript:
        first6 = _norm_alnum_tokens(transcript)[:6]
        if len(first6) >= 3:
            cand_norm = " ".join(toks)
            f6_norm = " ".join(first6)
            if cand_norm in f6_norm or (len(toks) >= 3 and f6_norm.startswith(cand_norm)):
                return True
            if len(first6) >= 4 and " ".join(first6[:4]) in cand_norm and cand_norm.startswith(" ".join(first6[:3])):
                return True
    return False


def _target_clip_range(candidates: list, cand_doc: dict | None = None) -> tuple[int, int]:
    if isinstance(cand_doc, dict) and cand_doc.get("recommended_max_clips"):
        return (
            int(cand_doc.get("recommended_min_clips") or 0),
            min(6, int(cand_doc.get("recommended_max_clips") or 4)),
        )
    max_t = max([float(c.get("window_end", 0.0)) for c in (candidates or [])] + [0.0])
    if max_t > 0.0 and max_t < 480.0 and len(candidates) <= 6:
        return 0, 2
    if max_t > 0.0 and max_t <= 1500.0 and len(candidates) <= 10:
        return 0, 3
    return 0, 4


def _load_json(path: str):
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def collect_gemini_keys() -> list:
    keys = []
    seen = set()

    def _add(k: str):
        k = str(k or "").strip()
        if len(k) > 20 and k not in seen:
            seen.add(k)
            keys.append(k)

    _add(os.environ.get("GEMINI_API_KEY", ""))
    for kp in GEMINI_KEY_FILES:
        if not os.path.exists(kp):
            continue
        try:
            raw = open(kp, "r", encoding="utf-8").read().strip()
            if kp.endswith(".json"):
                creds = json.loads(raw)
                if isinstance(creds, list):
                    for c in creds:
                        ctype = str(c.get("type", "")).lower()
                        if "gemini" in ctype or "palm" in ctype or "google" in ctype:
                            _add(c.get("apiKey", ""))
            else:
                _add(raw)
        except Exception:
            pass
    return keys


def list_meme_files(meme_dir: str = "/files/memes") -> list:
    if not os.path.isdir(meme_dir):
        return ["vine-boom-sound-effect_KT89XIq.mp3", "shocked-sound-effect.mp3"]
    files = sorted(
        f for f in os.listdir(meme_dir)
        if f.lower().endswith((".mp3", ".wav")) and os.path.isfile(os.path.join(meme_dir, f))
    )
    return files or ["vine-boom-sound-effect_KT89XIq.mp3"]


def build_prompt_text(summary_doc: dict, candidates: list, meme_files: list, min_clips: int = 4, max_clips: int = 10, streamer_handle: str = "") -> str:
    game = summary_doc.get("game") or "Gaming / GTA 6"
    vibe = summary_doc.get("vibe") or "Chaotic High-Energy"
    gs = summary_doc.get("global_summary") or "Live gaming stream."
    themes = ", ".join(summary_doc.get("key_themes") or [])
    creator_ctx = f"\n- Streamer: {streamer_handle}" if streamer_handle else ""

    cand_blocks = []
    for c in candidates:
        cid = c.get("candidate_id", f"cand_{c.get('rank')}")
        w0, w1 = c.get("window_start", 0.0), c.get("window_end", 0.0)
        tp = c.get("peak_time", 0.0)
        chats = " | ".join(str(m) for m in (c.get("chat_samples") or [])[:3])
        tx_lines = "\n    ".join((c.get("transcript_lines") or [])[:20]) or "(No clear speech in window)"
        has_grid = bool(c.get("grid_path") and os.path.exists(c["grid_path"]))
        flags = []
        if c.get("chat_question_cluster"):
            flags.append("[CHAT_QUESTION_CLUSTER]")
        if float(c.get("heatmap_value") or 0.0) >= 0.35:
            flags.append(f"[HEATMAP_PEAK:{float(c.get('heatmap_value')):.2f}][CROWD_REPLAY]")
        flag_str = (" | " + " ".join(flags)) if flags else ""
        sil_pct = int(round(float(c.get("streamer_silence_ratio") or 0.0) * 100))
        cand_blocks.append(
            f"### CANDIDATE {cid} (GridAttached={has_grid}{flag_str})\n"
            f"Window: [{w0:.2f}s - {w1:.2f}s] | Peak: t={tp:.1f}s | Virality={c.get('virality_score', 0):.2f} "
            f"| z_dB={c.get('z_db', 0):.1f} | z_chat={c.get('z_chat_lagged', 0):.1f} | hm={c.get('heatmap_value', 0):.2f} | z_face={c.get('z_face', 0):.1f} | streamer_silent={sil_pct}%\n"
            f"ChatSamples: {chats or 'None'}\n"
            f"Timestamps burned on grid tiles: {c.get('frame_timestamps', [])}\n"
            f"Transcript:\n    {tx_lines}"
        )

    memes_str = ", ".join(meme_files[:20])
    return (
        "You are the Lead Multimodal Vision Director for a viral GTA 6 & Gaming Shorts channel.\n"
        f"You are given {len(candidates)} empirically detected Peak Candidates, each with a 3x3 JPEG storyboard grid\n"
        "(9 frames labeled `t=XXX.Xs` at the top-left of each tile), crowd signals (`[HEATMAP_PEAK]` / `[CHAT_BURST]`),\n"
        "and speaker-tagged transcript (`[NPC_OR_OTHER_VOICE]` vs `[STREAMER]`).\n\n"
        f"GLOBAL CONTEXT:\n- Game: {game}{creator_ctx}\n- Vibe: {vibe}\n- Summary: {gs}\n- Themes: {themes}\n\n"
        f"AVAILABLE SFX MEME FILES: {memes_str}\n\n"
        "STRICT SELECTION & EDITING RULES:\n"
        "1. M-RATED / NSFW & MENU VISION SHIELD:\n"
        "   Inspect EVERY 3x3 grid first! Immediately REJECT (or set `is_nsfw_or_unsafe: true`) any candidate showing:\n"
        "   - Nudity, strip clubs, sexually explicit M-rated scenes, or graphic TOS-violating gore.\n"
        "   - Chrome/Edge browsers, Twitch/YouTube chat dashboards, Discord, pause/ESC/settings menus, or static non-gameplay screens.\n"
        "   - Passive story cutscenes where the streamer is silent >40% of the window.\n"
        f"2. SINGLE-SCENE CONTIGUITY & TIGHT VIRAL PACING (15s-34s): Pick the BEST {min_clips} to {max_clips} distinct candidates.\n"
        "   Each clip MUST stay strictly inside ONE candidate's [window_start, window_end]. NEVER pad clips with boring pre-joke walking!\n"
        "   Target 16.0s to 34.0s total duration (hard floor 14.0s, hard cap 40.0s). Start RIGHT on the setup line and end 1.5s-3.0s after the payoff.\n"
        "3. BOUNDARY INTEGRITY & ANTI-MUMBLE ENDINGS: Snap start and end cleanly to complete sentences. NEVER end on weak filler ('Okay.', 'Alright.', 'Anyway.') or trailing silence > 1.2s.\n"
        "4. GTA 6 ARCHETYPE PRIORITY (Strongly prioritize high-replay streamer reactions & gameplay chaos):\n"
        "   - PRIORITY: `OPEN_WORLD_CHAOS_OR_COP_CHASE`, `LEONIDA_NPC_ENCOUNTER_OR_ROAST`, `HUBRIS_WAGER_WASTED_KARMA`, `COMEDIC_BANTER_OR_SARCASM`, `HOW_TO_TIP_OR_SECRET_DISCOVERY`.\n"
        "   - PENALIZE `STORY_CUTSCENE_OR_TWIST_REACTION` if `streamer_silent > 40%` (only pick cutscenes with huge vocal+face shock; MUST set `is_story_spoiler: true` and NEVER spoil in `hook_caption`).\n"
        "   - Prioritize candidates carrying `[HEATMAP_PEAK]` / `[CROWD_REPLAY]` combined with streamer face/vocal spikes.\n"
        "5. PUNCHY HUMAN CLIP-EDITOR COPYWRITING RUBRIC (CRITICAL — NEVER USE RAW TRANSCRIPT OPENINGS AS TITLES!):\n"
        "   - HARD BAN on titles/hooks starting with conversational fillers: 'Whoa', 'Huh', 'Yeah', 'Um', 'Uh', 'Wait', 'So', 'Like', 'Well', 'Okay', 'Alright', 'I mean'.\n"
        "   - HARD BAN on copying the first 4-6 spoken words verbatim as a title or hook!\n"
        "   - BAD EXAMPLES (NEVER OUTPUT):\n"
        "     * BAD title/hook: 'Whoa Baps Are Pushing In Shit' (raw transcript filler!)\n"
        "     * BAD title/hook: 'Huh Yeah I Mean If It Gets' (raw transcript nonsense!)\n"
        "     * BAD description: 'Bro really said \"...\" right before everything went sideways.' or 'Streamer reflects on...'\n"
        "     * BAD comment bait: 'Did you see that coming at \"...\"?' or 'What would you have done here?'\n"
        "   - GOOD EXAMPLES (MATCH THIS EXACT ENERGY & SPECIFICITY):\n"
        "     * GOOD `hook_caption` (4-7 words, Sentence case, <=38 chars): \"Speed wasn't ready for this NPC\", \"Bro got launched across Vice City\", \"GTA 6 cops have zero chill\"\n"
        "     * GOOD `yt_title` / `youtube_title` (<=68 chars): \"IShowSpeed couldn't believe what this GTA 6 NPC just did\", \"DrDisRespect got humbled by Vice City cops in 2 seconds\"\n"
        "     * GOOD `desc_line` / `short_description` (1 deadpan reaction line): \"Bro talked crazy for two seconds and immediately got boxed in by six cruisers.\"\n"
        "     * GOOD `comment_hook` / `comment_bait_question`: \"nah how did that cop even make that turn\", \"scale of 1-10 how cooked was he here\"\n"
        "   - Anti-cringe banlist: skibidi, rizz, sigma, gyatt, ohio, fanum tax, no cap, bussin, slay, fam, yeet, epic gaming moment, must watch.\n"
        "   - `grounding_quote`: exact short verbatim quote from inside this candidate's transcript proving the moment.\n"
        "   - `visual_evidence`: 1 concrete sentence describing what happens on screen across the 3x3 grid tiles.\n\n"
        "CANDIDATES:\n" + "\n\n".join(cand_blocks) + "\n\n"
        "OUTPUT STRICT JSON ONLY (NO MARKDOWN FENCES):\n"
        "{\n"
        "  \"clips\": [\n"
        "    {\n"
        "      \"clip_number\": 1,\n"
        "      \"candidate_id\": \"cand_1\",\n"
        "      \"title\": \"Vice City Cops Boxed Him In\",\n"
        "      \"yt_title\": \"IShowSpeed got humbled by GTA 6 cops in 2 seconds\",\n"
        "      \"youtube_title\": \"IShowSpeed got humbled by GTA 6 cops in 2 seconds\",\n"
        "      \"narrative_archetype\": \"OPEN_WORLD_CHAOS_OR_COP_CHASE\",\n"
        "      \"hook_caption\": \"GTA 6 cops have zero chill\",\n"
        "      \"desc_line\": \"Bro talked crazy for two seconds and immediately got boxed in by six cruisers.\",\n"
        "      \"short_description\": \"Bro talked crazy for two seconds and immediately got boxed in by six cruisers.\",\n"
        "      \"visual_value_note\": \"Watch the police cruiser launch off the bridge right before the crash.\",\n"
        "      \"comment_hook\": \"scale of 1-10 how cooked was he here\",\n"
        "      \"comment_bait_question\": \"scale of 1-10 how cooked was he here\",\n"
        "      \"is_story_spoiler\": false,\n"
        "      \"is_nsfw_or_unsafe\": false,\n"
        "      \"grounding_quote\": \"exact short verbatim quote from transcript\",\n"
        "      \"climax_quote\": \"exact verbatim payoff words\",\n"
        "      \"reaction_triggers\": [{\"quote\": \"wait what\", \"sfx\": \"shocked-sound-effect.mp3\"}],\n"
        "      \"memes\": [{\"timestamp\": 14.5, \"file\": \"vine-boom-sound-effect_KT89XIq.mp3\", \"volume\": 0.30}],\n"
        "      \"visual_evidence\": \"What happens visually on the 3x3 tiles.\",\n"
        "      \"start_time\": 120.4,\n"
        "      \"end_time\": 146.2,\n"
        "      \"payoff_time\": 143.0,\n"
        "      \"segments\": [{\"start\": 120.4, \"end\": 146.2, \"role\": \"CONTINUOUS_ARC\"}],\n"
        "      \"virality_score\": 9.1,\n"
        "      \"cause_and_effect_setup\": \"Cocky getaway boast -> instant 6-star wreck payoff.\"\n"
        "    }\n"
        "  ]\n"
        "}\n"
    )


def _interleave_vision_parts(summary_doc: dict, candidates: list, meme_files: list, min_clips: int = 4, max_clips: int = 10, streamer_handle: str = "") -> tuple[list, int]:
    """Build multimodal Vision parts interleaving each candidate's transcript + its 3x3 JPEG grid."""
    game = summary_doc.get("game") or "Gaming / GTA 6"
    vibe = summary_doc.get("vibe") or "Chaotic High-Energy"
    gs = summary_doc.get("global_summary") or "Live gaming stream."
    themes = ", ".join(summary_doc.get("key_themes") or [])
    creator_ctx = f"\n- Streamer: {streamer_handle}" if streamer_handle else ""
    memes_str = ", ".join(meme_files[:20])

    header_text = (
        "You are the Lead Multimodal Vision Director for a viral GTA 6 & Gaming Shorts channel.\n"
        f"Below are {len(candidates)} empirically detected Peak Candidates. Each candidate is presented with its\n"
        "crowd signals (`[HEATMAP_PEAK]` / `[CHAT_BURST]`), speaker-tagged transcript (`[NPC_OR_OTHER_VOICE]` vs `[STREAMER]`),\n"
        "and its 960x540 `3x3` JPEG storyboard contact sheet (`t=XXX.Xs` burned on every tile).\n\n"
        f"GLOBAL CONTEXT:\n- Game: {game}{creator_ctx}\n- Vibe: {vibe}\n- Summary: {gs}\n- Themes: {themes}\n\n"
        f"AVAILABLE SFX MEME FILES: {memes_str}\n\n"
        "STRICT SELECTION & EDITING RULES:\n"
        "1. M-RATED / NSFW, BOOT/EULA & MENU VISION SHIELD:\n"
        "   Inspect EVERY 3x3 grid first! Immediately REJECT (or set `is_nsfw_or_unsafe: true`) any candidate showing:\n"
        "   - Nudity, strip clubs, sexually explicit M-rated scenes, or graphic TOS-violating gore.\n"
        "   - Game boot/splash screens, epilepsy warnings, EULA/calibration menus, loading screens, browsers, Discord, pause/map menus.\n"
        "   - Passive cutscenes or aimless walking/driving where `streamer_silent > 40%`.\n"
        f"2. SINGLE-SCENE CONTIGUITY & TIGHT VIRAL PACING (15s-34s): Pick the BEST {min_clips} to {max_clips} distinct candidates.\n"
        "   Each clip MUST stay strictly inside ONE candidate's [window_start, window_end].\n"
        "   Target 16.0s to 34.0s total duration (hard floor 14.0s, hard cap 40.0s). ZERO pre-joke walking bloat! Start tight on the setup and end 1.5s-3.0s after payoff.\n"
        "3. BOUNDARY INTEGRITY: Snap start and end to natural Whisper sentence/reaction boundaries, <=1.2s trailing silence.\n"
        "4. GTA 6 ARCHETYPE PRIORITY:\n"
        "   - PRIORITY: `OPEN_WORLD_CHAOS_OR_COP_CHASE`, `LEONIDA_NPC_ENCOUNTER_OR_ROAST`, `HUBRIS_WAGER_WASTED_KARMA`, `COMEDIC_BANTER_OR_SARCASM`, `HOW_TO_TIP_OR_SECRET_DISCOVERY`.\n"
        "   - PENALIZE `STORY_CUTSCENE_OR_TWIST_REACTION` when streamer is silent >40% of the window (if picked, MUST set `is_story_spoiler: true` and never spoil in `hook_caption`).\n"
        "   - Prioritize `[HEATMAP_PEAK]` / `[CROWD_REPLAY]` spikes paired with active webcam + vocal reaction.\n"
        "5. PUNCHY HUMAN CLIP-EDITOR COPYWRITING RUBRIC (HARD BAN ON RAW TRANSCRIPT FILLER TITLES!):\n"
        "   - NEVER start `title`, `yt_title`, or `hook_caption` with: 'Whoa', 'Huh', 'Yeah', 'Um', 'Uh', 'Wait', 'So', 'Like', 'Well', 'Okay', 'Alright', 'I mean'.\n"
        "   - NEVER copy the first 4-6 raw spoken Whisper words as a title or hook!\n"
        "   - BAD (FORBIDDEN): title='Whoa Baps Are Pushing In Shit', title='Huh Yeah I Mean If It Gets', desc='Bro really said \"...\" right before everything went sideways.', desc='Streamer reflects...'.\n"
        "   - GOOD (MATCH THIS): hook_caption=\"Speed wasn't ready for this NPC\" / \"Bro got launched across Vice City\" / \"GTA 6 cops have zero chill\"; yt_title=\"IShowSpeed couldn't believe what this GTA 6 NPC just did\"; desc_line=\"Bro talked crazy for two seconds and immediately got boxed in.\"; comment_hook=\"nah how did that cop even make that turn\".\n"
        "   - NEVER use skibidi/rizz/sigma/gyatt/ohio/fanum tax/no cap/bussin/slay/fam/lit/yeet/epic gaming moment/must watch or brand-unsafe drug/self-harm words.\n"
        "   - `grounding_quote`: exact short verbatim quote from inside this clip's transcript.\n"
        "   - `visual_evidence`: 1 concrete sentence citing what is actually seen across the 3x3 grid tiles.\n"
    )
    parts = [{"text": header_text}]
    attached = 0
    for c in candidates:
        cid = c.get("candidate_id", f"cand_{c.get('rank')}")
        w0, w1 = c.get("window_start", 0.0), c.get("window_end", 0.0)
        tp = c.get("peak_time", 0.0)
        chats = " | ".join(str(m) for m in (c.get("chat_samples") or [])[:3])
        tx_lines = "\n    ".join((c.get("transcript_lines") or [])[:20]) or "(No clear speech in window)"
        has_grid = bool(c.get("grid_path") and os.path.exists(c["grid_path"]))
        flags = []
        if c.get("chat_question_cluster"):
            flags.append("[CHAT_QUESTION_CLUSTER]")
        if float(c.get("heatmap_value") or 0.0) >= 0.35:
            flags.append(f"[HEATMAP_PEAK:{float(c.get('heatmap_value')):.2f}][CROWD_REPLAY]")
        flag_str = (" | " + " ".join(flags)) if flags else ""
        sil_pct = int(round(float(c.get("streamer_silence_ratio") or 0.0) * 100))
        block = (
            f"### CANDIDATE {cid} (GridAttached={has_grid}{flag_str})\n"
            f"Window: [{w0:.2f}s - {w1:.2f}s] | Peak: t={tp:.1f}s | Virality={c.get('virality_score', 0):.2f} "
            f"| z_dB={c.get('z_db', 0):.1f} | z_chat={c.get('z_chat_lagged', 0):.1f} | hm={c.get('heatmap_value', 0):.2f} | z_face={c.get('z_face', 0):.1f} | streamer_silent={sil_pct}%\n"
            f"ChatSamples: {chats or 'None'}\n"
            f"Timestamps burned on grid tiles: {c.get('frame_timestamps', [])}\n"
            f"Transcript:\n    {tx_lines}"
        )
        parts.append({"text": block})
        if has_grid:
            try:
                b64 = base64.b64encode(open(c["grid_path"], "rb").read()).decode("utf-8")
                parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
                attached += 1
            except Exception:
                pass

    parts.append({
        "text": (
            "\nOUTPUT STRICT JSON ONLY (NO MARKDOWN FENCES):\n"
            "{\n"
            "  \"clips\": [\n"
            "    {\n"
            "      \"clip_number\": 1,\n"
            "      \"candidate_id\": \"cand_1\",\n"
            "      \"title\": \"Vice City Cops Boxed Him In\",\n"
            "      \"yt_title\": \"IShowSpeed got humbled by GTA 6 cops in 2 seconds\",\n"
            "      \"youtube_title\": \"IShowSpeed got humbled by GTA 6 cops in 2 seconds\",\n"
            "      \"narrative_archetype\": \"OPEN_WORLD_CHAOS_OR_COP_CHASE\",\n"
            "      \"hook_caption\": \"GTA 6 cops have zero chill\",\n"
            "      \"desc_line\": \"Bro talked crazy for two seconds and immediately got boxed in on the bridge.\",\n"
            "      \"short_description\": \"Bro talked crazy for two seconds and immediately got boxed in on the bridge.\",\n"
            "      \"visual_value_note\": \"Watch the police cruiser launch off the bridge right before the crash.\",\n"
            "      \"comment_hook\": \"scale of 1-10 how cooked was he here\",\n"
            "      \"comment_bait_question\": \"scale of 1-10 how cooked was he here\",\n"
            "      \"is_story_spoiler\": false,\n"
            "      \"is_nsfw_or_unsafe\": false,\n"
            "      \"grounding_quote\": \"exact short verbatim quote from transcript\",\n"
            "      \"climax_quote\": \"exact verbatim payoff words\",\n"
            "      \"reaction_triggers\": [{\"quote\": \"wait what\", \"sfx\": \"shocked-sound-effect.mp3\"}],\n"
            "      \"memes\": [{\"timestamp\": 14.5, \"file\": \"vine-boom-sound-effect_KT89XIq.mp3\", \"volume\": 0.30}],\n"
            "      \"visual_evidence\": \"What happens visually on the 3x3 tiles.\",\n"
            "      \"start_time\": 120.4,\n"
            "      \"end_time\": 146.2,\n"
            "      \"payoff_time\": 143.0,\n"
            "      \"segments\": [{\"start\": 120.4, \"end\": 146.2, \"role\": \"CONTINUOUS_ARC\"}],\n"
            "      \"virality_score\": 9.1,\n"
            "      \"cause_and_effect_setup\": \"Cocky getaway boast -> instant 6-star wreck payoff.\"\n"
            "    }\n"
            "  ]\n"
            "}\n"
        )
    })
    return parts, attached


def collect_mistral_keys() -> list:
    keys = []
    seen = set()

    def _add(k: str):
        k = str(k or "").strip()
        if len(k) > 15 and k not in seen:
            seen.add(k)
            keys.append(k)

    _add(os.environ.get("MISTRAL_API_KEY", ""))
    for kp in GEMINI_KEY_FILES:
        if kp.endswith(".json") and os.path.exists(kp):
            try:
                creds = json.loads(open(kp, "r", encoding="utf-8").read())
                if isinstance(creds, list):
                    for c in creds:
                        if "mistral" in str(c.get("type", "")).lower():
                            _add(c.get("apiKey", ""))
            except Exception:
                pass
    # In-memory decrypt from n8n SQLite if CryptoJS/sqlite3 exist inside container
    if not keys and os.path.exists("/root/.n8n/database.sqlite") and os.path.exists("/root/.n8n/config"):
        try:
            import subprocess
            node_snippet = (
                "const C=require('/usr/local/lib/node_modules/n8n/node_modules/crypto-js');"
                "const S=require('/usr/local/lib/node_modules/n8n/node_modules/sqlite3');"
                "const enc=JSON.parse(require('fs').readFileSync('/root/.n8n/config','utf8')).encryptionKey;"
                "const db=new S.Database('/root/.n8n/database.sqlite');"
                "db.all(\"SELECT data FROM credentials_entity WHERE type='mistralCloudApi'\",(e,r)=>{"
                "if(r)r.forEach(x=>{try{const p=JSON.parse(C.AES.decrypt(x.data,enc).toString(C.enc.Utf8));if(p.apiKey)console.log(p.apiKey);}catch(_){}});db.close();});"
            )
            out = subprocess.check_output(["node", "-e", node_snippet], stderr=subprocess.DEVNULL, timeout=5).decode("utf-8", errors="replace")
            for ln in out.splitlines():
                _add(ln)
        except Exception:
            pass
    return keys


def call_mistral_fallback(prompt_text: str, mistral_keys: list, model: str = "mistral-large-latest"):
    payload = json.dumps({
        "model": model,
        "temperature": 0.25,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "user", "content": prompt_text}],
    }).encode("utf-8")
    last_err = None
    for k in mistral_keys:
        req = urllib.request.Request(
            "https://api.mistral.ai/v1/chat/completions",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {k}",
                "User-Agent": "Mozilla/5.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            txt = data["choices"][0]["message"]["content"]
            return txt, {"provider": "mistral_text_fallback", "model": model, "grids_attached": 0}
        except Exception as ex:
            last_err = str(ex)
    return None, {"provider": "none", "error": last_err or "no_mistral_key", "grids_attached": 0}


def _parse_json_payload(raw_txt: str):
    cleaned = str(raw_txt or "").replace("```json", "").replace("```", "").strip()
    if not cleaned:
        return None
    try:
        return json.loads(cleaned)
    except Exception:
        m_obj = re.search(r"\{[\s\S]*\}", cleaned)
        m_arr = re.search(r"\[[\s\S]*\]", cleaned)
        cand_str = (m_arr.group(0) if (cleaned.startswith("[") and m_arr) else (m_obj.group(0) if m_obj else (m_arr.group(0) if m_arr else cleaned)))
        try:
            return json.loads(cand_str)
        except Exception:
            return None


def _attach_candidate_grid(cand: dict, parts: list) -> int:
    gp = str((cand or {}).get("grid_path") or "")
    if gp and os.path.exists(gp):
        try:
            b64 = base64.b64encode(open(gp, "rb").read()).decode("utf-8")
            parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
            return 1
        except Exception:
            pass
    return 0


def _screenplay_block(cand: dict, max_lines: int = 80) -> str:
    sp = cand.get("screenplay_lines") or cand.get("transcript_lines") or []
    if not sp:
        return "(No clear speech in window)"
    return "\n    ".join(str(x) for x in sp[:max_lines])


def build_scout_parts(cand: dict, summary_doc: dict | None = None, streamer_handle: str = "") -> tuple[list, str, int]:
    """Build focused Pass 1 Scout prompt (1 candidate screenplay + its 3x3 JPEG grid)."""
    cid = cand.get("candidate_id", f"cand_{cand.get('rank', 1)}")
    w0, w1 = float(cand.get("window_start", 0.0)), float(cand.get("window_end", 0.0))
    tp = float(cand.get("peak_time", 0.0))
    chats = " | ".join(str(m) for m in (cand.get("chat_samples") or [])[:4])
    tx_block = _screenplay_block(cand, max_lines=75)
    hint_game = (summary_doc or {}).get("game") or ""
    creator_ctx = f" | Streamer: {streamer_handle}" if streamer_handle else ""
    hint_ctx = f" | Stream hint: {hint_game}" if hint_game else ""

    prompt = (
        "You are the Pass-1 Shorts Scout. Inspect ONLY this single ~2.5-minute stream window\n"
        "(its enriched Screenplay transcript + its 3x3 JPEG storyboard grid).\n"
        "Your job is strict quality filtering—reject boring walking, silent cutscenes, intro montages,\n"
        "rolling credits, menus/browsers, and moments that make no sense without watching the whole stream.\n\n"
        f"WINDOW: {cid} [{w0:.1f}s - {w1:.1f}s] | Peak: t={tp:.1f}s{creator_ctx}{hint_ctx}\n"
        f"Signals: z_dB={cand.get('z_db', 0):.1f} | z_chat={cand.get('z_chat_lagged', 0):.1f} | hm={cand.get('heatmap_value', 0):.2f} | streamer_speech={int(round(float(cand.get('streamer_speech_ratio', 1.0 - float(cand.get('streamer_silence_ratio', 0.0)))) * 100))}%\n"
        f"ChatSamples: {chats or 'None'}\n"
        f"Timestamps burned on grid tiles: {cand.get('frame_timestamps', [])}\n"
        f"SCREENPLAY:\n    {tx_block}\n\n"
        "RULES:\n"
        "1. `detected_game`: Identify the EXACT game visible/spoken in THIS window ONLY (e.g. 'GTA 6', 'Fortnite', 'Valorant', 'Roblox', 'Minecraft', 'Just Chatting', 'Unknown'). Never assume GTA 6 if the grid/text shows another game.\n"
        "2. `footage_type`: Classify strictly as one of:\n"
        "   - `ACTIVE_GAMEPLAY`: Real gameplay with action, NPC interaction, chase, fight, clutch, or comedic banter.\n"
        "   - `CUTSCENE`: Non-interactive story cutscene.\n"
        "   - `INTRO_MONTAGE`: Stream starting soon, music montage, hype trailer, or intro reel.\n"
        "   - `CREDITS_OR_MENU`: Rolling end credits, settings/pause/EULA/loading screen.\n"
        "   - `JUST_CHATTING` or `BROWSER_OR_DASHBOARD`: Fullscreen webcam talking, Discord, Chrome/YouTube browsing.\n"
        "3. `is_nsfw_or_unsafe`: true if nudity, strip club, sexually explicit, or graphic TOS gore.\n"
        "4. Score 1-10 (`hook_score`, `completeness_score`, `payoff_score`, `overall_score`).\n"
        "   - Only give `overall_score >= 8` if there is a CLEAR setup + escalation + payoff that works standalone as a 25-45s Short.\n"
        "   - Give <= 5 for aimless driving/walking, routine lockpicking/looting, silent sightseeing, or music montages.\n"
        "5. `one_sentence_pitch`: 1 concrete sentence describing what actually happens in this window.\n\n"
        "OUTPUT STRICT JSON ONLY:\n"
        "{\n"
        f"  \"candidate_id\": \"{cid}\",\n"
        "  \"footage_type\": \"ACTIVE_GAMEPLAY\",\n"
        "  \"detected_game\": \"GTA 6\",\n"
        "  \"is_nsfw_or_unsafe\": false,\n"
        "  \"hook_score\": 8,\n"
        "  \"completeness_score\": 8,\n"
        "  \"payoff_score\": 9,\n"
        "  \"overall_score\": 8.5,\n"
        "  \"one_sentence_pitch\": \"...\",\n"
        "  \"reject_reason\": \"\"\n"
        "}"
    )
    parts = [{"text": prompt}]
    attached = _attach_candidate_grid(cand, parts)
    return parts, prompt, attached


def _scout_passes_gate(scout_res: dict, cand: dict) -> tuple[bool, str]:
    if not isinstance(scout_res, dict):
        return False, "invalid_scout_json"
    if scout_res.get("is_nsfw_or_unsafe") is True:
        return False, "nsfw_or_unsafe"
    ftype = str(scout_res.get("footage_type") or "").upper().strip()
    score = float(scout_res.get("overall_score") or 0.0)
    sp_ratio = float(cand.get("streamer_speech_ratio") if cand.get("streamer_speech_ratio") is not None else (1.0 - float(cand.get("streamer_silence_ratio") or 0.0)))
    if ftype in ("INTRO_MONTAGE", "CREDITS_OR_MENU", "JUST_CHATTING", "BROWSER_OR_DASHBOARD"):
        return False, f"rejected_footage_type:{ftype}"
    if ftype == "CUTSCENE":
        if sp_ratio < 0.45 or score < 8.5:
            return False, f"passive_cutscene:speech={sp_ratio:.2f},score={score:.1f}"
    elif ftype and ftype != "ACTIVE_GAMEPLAY":
        return False, f"unknown_footage_type:{ftype}"
    if score < 8.0:
        return False, f"score_below_8:{score:.1f}"
    return True, ""


def run_scout_pass(
    candidates: list,
    summary_doc: dict,
    api_keys: list,
    mistral_keys: list,
    streamer_handle: str = "",
    workers: int = 2,
) -> tuple[list, list]:
    """Pass 1 (Scout): Score each 2.5m window independently with Flash-Lite & keep only 8+ ACTIVE_GAMEPLAY."""
    if not candidates:
        return [], []
    eff_workers = max(1, min(3, int(workers or 2)))

    def _eval_one(idx_c):
        idx, cand = idx_c
        if idx > 0:
            time.sleep(min(1.5, 0.45 * (idx % eff_workers)))
        parts, text_prompt, attached = build_scout_parts(cand, summary_doc=summary_doc, streamer_handle=streamer_handle)
        raw, meta = (None, {"provider": "none"})
        if api_keys:
            raw, meta = call_gemini_vision(parts, [cand], api_keys, SCOUT_MODELS, temperature=0.15)
        if not raw and mistral_keys:
            raw, meta = call_mistral_fallback(text_prompt, mistral_keys, model="mistral-small-latest")
        parsed = _parse_json_payload(raw) if raw else None
        ok, reason = _scout_passes_gate(parsed, cand)
        return idx, cand, parsed, ok, reason, meta, attached

    results = []
    with ThreadPoolExecutor(max_workers=eff_workers) as ex:
        results = list(ex.map(_eval_one, enumerate(candidates)))

    winners = []
    audit_log = []
    for _, cand, parsed, ok, reason, meta, _ in results:
        cid = cand.get("candidate_id")
        sc_score = float((parsed or {}).get("overall_score") or 0.0)
        audit_log.append({
            "candidate_id": cid,
            "passed": ok,
            "reason": reason or (parsed or {}).get("reject_reason") or "",
            "overall_score": sc_score,
            "footage_type": (parsed or {}).get("footage_type"),
            "detected_game": (parsed or {}).get("detected_game"),
            "pitch": (parsed or {}).get("one_sentence_pitch", ""),
            "provider": meta.get("provider"),
            "model": meta.get("model"),
        })
        if ok:
            enriched_cand = dict(cand)
            enriched_cand["scout"] = parsed
            enriched_cand["detected_game"] = str(parsed.get("detected_game") or (summary_doc or {}).get("game") or "Gaming").strip()
            enriched_cand["scout_pitch"] = str(parsed.get("one_sentence_pitch") or "").strip()
            enriched_cand["scout_score"] = sc_score
            winners.append(enriched_cand)

    winners.sort(key=lambda c: float(c.get("scout_score") or 0.0), reverse=True)
    return winners, audit_log


EDITOR_FEW_SHOT_EXAMPLES = """FEW-SHOT EXAMPLES (2.5-min Screenplay -> 25s-45s Setup/Payoff EDL):

Example 1 (Vehicle/Cop Chaos — skips 55s of aimless driving, cuts right on setup):
- Screenplay excerpt:
  [01:02.0 | STREAMER] (Audio: Normal | Chat: 1/s) "Okay we need to find a repair shop."
  [01:41.2 | STREAMER] (Audio: Normal | Chat: 2/s) "Wait, why is that police cruiser staring at me?"
  [01:48.6 | STREAMER] (Audio: Elevated +1.3σ | Chat: 5/s) "Bro I didn't even touch him, watch me thread this alley at 120."
  [02:04.1 | STREAMER] (Audio: SCREAM +3.8σ | WPM: 220 | Chat: 44/s "LMAO", "WASTED") "NO WAY HE BLOCKED BOTH ENDS! WE'RE BOXED IN!"
  [02:09.8 | STREAMER] (Audio: LOUD +2.1σ | Chat: 31/s "LMAO") "Alright, yeah, I deserved that ticket."
  [02:35.0 | STREAMER] (Audio: Normal | Chat: 2/s) "Anyway let's check the map."
- Winning EDL:
  start_time: 101.2 (01:41.2), end_time: 132.4 (02:12.4), payoff_time: 124.1 (dur = 31.2s)
  title: "Police Cruiser Boxed Him In", yt_title: "He tried threading an alley at 120 in GTA 6 and got instantly boxed in", hook_caption: "He thought he could thread that alley", desc_line: "Bro swore he had room at 120 mph before two cruisers sealed both exits.", comment_hook: "how did he even fit between those barriers"

Example 2 (NPC Encounter / Roast — NPC speaks most of setup, streamer laughs at payoff):
- Screenplay excerpt:
  [05:10.0 | STREAMER] (Audio: Normal | Chat: 1/s) "Let's walk down the boardwalk."
  [05:38.0 | NPC_OR_OTHER_VOICE] (Audio: Normal | Chat: 3/s) "Hey man, nice shirt. Did you lose a bet with a flamingo?"
  [05:44.5 | STREAMER] (Audio: Normal | Chat: 6/s) "Wait, is he talking to me?"
  [05:49.0 | NPC_OR_OTHER_VOICE] (Audio: Elevated +1.2σ | Chat: 12/s) "Yeah I'm talking to you, walk faster before your hairline runs away too."
  [06:01.2 | STREAMER] (Audio: SCREAM +3.2σ | Chat: 39/s "LMAO", "NO WAY") "BRO DID AN NPC JUST ROAST MY HAIRLINE?!"
  [06:06.8 | STREAMER] (Audio: LOUD +2.0σ | Chat: 28/s) "Nah that was personal."
- Winning EDL:
  start_time: 338.0 (05:38.0), end_time: 368.5 (06:08.5), payoff_time: 361.2 (dur = 30.5s)
  title: "NPC Roasted His Hairline Live", yt_title: "This GTA 6 boardwalk NPC violated him out of nowhere", hook_caption: "This NPC made it personal immediately", desc_line: "One casual walk down the boardwalk turned into an unprovoked hairline roast.", comment_hook: "that NPC woke up choosing violence"

Example 3 (Multi-Game Hubris Karma — respects detected_game='Fortnite', zero GTA 6 bleed):
- Screenplay excerpt:
  [12:15.0 | STREAMER] (Audio: Normal | Chat: 2/s) "Top three left, easy lobby."
  [12:22.4 | STREAMER] (Audio: Elevated +1.4σ | Chat: 8/s) "Watch this shockwave play, nobody in this lobby can track me mid-air."
  [12:38.1 | STREAMER] (Audio: Normal | Chat: 14/s) "Wait why am I still falling toward the storm edge—"
  [12:46.3 | STREAMER] (Audio: SCREAM +3.6σ | WPM: 210 | Chat: 52/s "L", "LMAO") "I BOUNCED OFF THE TREE INTO ZERO GRAVITY! NO!"
  [12:52.0 | STREAMER] (Audio: LOUD +2.2σ | Chat: 30/s) "I hate this game so much."
- Winning EDL:
  start_time: 742.4 (12:22.4), end_time: 774.2 (12:54.2), payoff_time: 766.3 (dur = 31.8s)
  title: "Shockwave Play Went Straight To Storm", yt_title: "He called an easy Fortnite win right before bouncing into the storm", hook_caption: "Famous last words before that shockwave", desc_line: "Bragged about nobody tracking him mid-air and immediately bounced off a tree.", comment_hook: "rate that tree bounce out of 10"
"""


def build_editor_parts(cand: dict, meme_files: list, streamer_handle: str = "") -> tuple[list, str, int]:
    """Build focused Pass 2 Editor prompt for ONE winning 8+ window."""
    cid = cand.get("candidate_id", "cand_1")
    w0, w1 = float(cand.get("window_start", 0.0)), float(cand.get("window_end", 0.0))
    tp = float(cand.get("peak_time", 0.0))
    scout = cand.get("scout") or {}
    game = str(cand.get("detected_game") or scout.get("detected_game") or "Gaming").strip()
    pitch = str(cand.get("scout_pitch") or scout.get("one_sentence_pitch") or "").strip()
    tx_block = _screenplay_block(cand, max_lines=90)
    memes_str = ", ".join(meme_files[:20])
    creator_ctx = f"- Streamer: {streamer_handle}\n" if streamer_handle else ""

    prompt = (
        "You are the Pass-2 Shorts Editor. Cut ONE tight, high-retention 25s-45s vertical Short\n"
        "from this single pre-vetted ~2.5-minute Screenplay window and its 3x3 JPEG grid.\n\n"
        f"WINDOW CONTEXT:\n"
        f"- Candidate: {cid} | Bounds: [{w0:.2f}s - {w1:.2f}s] | Peak: t={tp:.1f}s\n"
        f"{creator_ctx}"
        f"- Game (USE THIS EXACT GAME, DO NOT MIX OTHER GAMES): {game}\n"
        f"- Scout Pitch: {pitch}\n"
        f"- Available SFX Meme Files: {memes_str}\n"
        f"- Grid tile timestamps: {cand.get('frame_timestamps', [])}\n\n"
        f"{EDITOR_FEW_SHOT_EXAMPLES}\n"
        "SCREENPLAY TO EDIT:\n"
        f"    {tx_block}\n\n"
        "STRICT EDITING & COPYWRITING RULES:\n"
        "1. TARGET 25.0s TO 45.0s CONTINUOUS SINGLE-SCENE ARC (hard floor 20.0s, hard cap 45.0s).\n"
        "   - Stay strictly inside [window_start, window_end]. NEVER invent timestamps outside this window.\n"
        "   - Start RIGHT on the setup/hook sentence (cut boring pre-joke walking/looting).\n"
        "   - End cleanly on a complete sentence 1.5s-3.5s AFTER the payoff reaction.\n"
        "2. 100% GROUNDED TITLES & HOOKS (ZERO HALLUCINATIONS!):\n"
        "   - Every claim in `title`, `yt_title`, `hook_caption`, `desc_line`, `comment_hook` MUST reflect\n"
        "     what ACTUALLY happens in the Screenplay + 3x3 grid.\n"
        "   - NEVER invent cops, chases, helicopters, glitches, or physics crashes if they did not happen.\n"
        "   - NEVER start titles/hooks with raw filler ('Whoa', 'Huh', 'Yeah', 'Um', 'Uh', 'Wait', 'So', 'Like', 'Well', 'Okay', 'Alright', 'I mean').\n"
        "   - NEVER copy the first 4-6 raw spoken words verbatim.\n"
        "   - `hook_caption`: 4-7 punchy words in Sentence case (<=38 chars).\n"
        "   - `yt_title`: <=68 chars referencing the actual game (`" + game + "`) if natural.\n"
        "   - `grounding_quote`: exact short verbatim quote from inside [start_time, end_time].\n"
        "   - `visual_evidence`: 1 concrete sentence describing what is seen on the 3x3 grid tiles.\n\n"
        "OUTPUT STRICT JSON ONLY (NO MARKDOWN FENCES):\n"
        "{\n"
        f"  \"candidate_id\": \"{cid}\",\n"
        f"  \"detected_game\": \"{game}\",\n"
        "  \"title\": \"...\",\n"
        "  \"yt_title\": \"...\",\n"
        "  \"youtube_title\": \"...\",\n"
        "  \"narrative_archetype\": \"OPEN_WORLD_CHAOS_OR_COP_CHASE\",\n"
        "  \"hook_caption\": \"...\",\n"
        "  \"desc_line\": \"...\",\n"
        "  \"short_description\": \"...\",\n"
        "  \"visual_value_note\": \"...\",\n"
        "  \"comment_hook\": \"...\",\n"
        "  \"comment_bait_question\": \"...\",\n"
        "  \"is_story_spoiler\": false,\n"
        "  \"is_nsfw_or_unsafe\": false,\n"
        "  \"grounding_quote\": \"...\",\n"
        "  \"climax_quote\": \"...\",\n"
        "  \"reaction_triggers\": [],\n"
        "  \"memes\": [],\n"
        "  \"visual_evidence\": \"...\",\n"
        "  \"start_time\": 101.2,\n"
        "  \"end_time\": 132.4,\n"
        "  \"payoff_time\": 124.1,\n"
        "  \"segments\": [{\"start\": 101.2, \"end\": 132.4, \"role\": \"CONTINUOUS_ARC\"}],\n"
        "  \"virality_score\": 8.8,\n"
        "  \"cause_and_effect_setup\": \"...\"\n"
        "}"
    )
    parts = [{"text": prompt}]
    attached = _attach_candidate_grid(cand, parts)
    return parts, prompt, attached


def run_editor_pass(
    winners: list,
    meme_files: list,
    api_keys: list,
    mistral_keys: list,
    streamer_handle: str = "",
    max_clips: int = 4,
    workers: int = 2,
) -> tuple[list, list]:
    """Pass 2 (Editor): Cut winning 8+ windows into 25-45s grounded EDLs using Flash."""
    top_winners = list(winners or [])[:max(1, max_clips)]
    if not top_winners:
        return [], []
    eff_workers = max(1, min(3, int(workers or 2)))

    def _edit_one(idx_c):
        idx, cand = idx_c
        if idx > 0:
            time.sleep(min(1.5, 0.45 * (idx % eff_workers)))
        parts, text_prompt, _ = build_editor_parts(cand, meme_files, streamer_handle=streamer_handle)
        raw, meta = (None, {"provider": "none"})
        if api_keys:
            raw, meta = call_gemini_vision(parts, [cand], api_keys, EDITOR_MODELS, temperature=0.25)
        if not raw and mistral_keys:
            raw, meta = call_mistral_fallback(text_prompt, mistral_keys, model="mistral-large-latest")
        parsed = _parse_json_payload(raw) if raw else None
        if isinstance(parsed, dict) and isinstance(parsed.get("clips"), list) and parsed["clips"]:
            parsed = parsed["clips"][0]
        if isinstance(parsed, dict):
            parsed.setdefault("candidate_id", cand.get("candidate_id"))
            parsed.setdefault("detected_game", cand.get("detected_game", ""))
            if not parsed.get("virality_score") and cand.get("scout_score"):
                parsed["virality_score"] = cand["scout_score"]
        return parsed, meta

    with ThreadPoolExecutor(max_workers=eff_workers) as ex:
        res_list = list(ex.map(_edit_one, enumerate(top_winners)))

    clips_out = []
    editor_meta = []
    for parsed, meta in res_list:
        editor_meta.append(meta)
        if isinstance(parsed, dict) and (parsed.get("segments") or (parsed.get("start_time") is not None and parsed.get("end_time") is not None)):
            clips_out.append(parsed)
    return clips_out, editor_meta


def call_gemini_vision(parts_or_prompt, candidates: list, api_keys: list, models: list, temperature: float = 0.25):
    if isinstance(parts_or_prompt, list):
        parts = parts_or_prompt
        attached = sum(1 for p in parts if isinstance(p, dict) and "inline_data" in p)
    else:
        parts = [{"text": parts_or_prompt}]
        attached = 0
        for c in candidates:
            gp = c.get("grid_path", "")
            if gp and os.path.exists(gp):
                try:
                    b64 = base64.b64encode(open(gp, "rb").read()).decode("utf-8")
                    parts.append({"text": f"[STORYBOARD GRID FOR {c.get('candidate_id')}]"})
                    parts.append({"inline_data": {"mime_type": "image/jpeg", "data": b64}})
                    attached += 1
                except Exception:
                    pass

    payload = json.dumps({
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": temperature,
            "responseMimeType": "application/json",
        },
    }).encode("utf-8")

    last_err = None
    saw_rate_limit = False
    for attempt in range(3):
        if attempt > 0:
            if not saw_rate_limit:
                break
            time.sleep(min(20.0, 5.0 * attempt))
        saw_rate_limit = False
        for model in models:
            for key in api_keys:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
                req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    txt = data["candidates"][0]["content"]["parts"][0]["text"]
                    return txt, {"provider": "gemini_vision", "model": model, "grids_attached": attached}
                except urllib.error.HTTPError as e:
                    if e.code in (429, 503):
                        saw_rate_limit = True
                    last_err = f"{model}: HTTP {e.code}"
                    continue
                except Exception as ex:
                    last_err = f"{model}: {ex}"
                    continue
    return None, {"provider": "none", "error": last_err or "no_api_response", "grids_attached": attached}


def _strip_unspoken_clickbait(text: str, transcript_text: str) -> str:
    """Part 1.4: Remove unspoken clickbait (GLITCH/HACK/EXPLOIT/MOD/BANNED/ACID LAB) and brand-unsafe drug/self-harm terms."""
    src = str(text or "")
    t_low = str(transcript_text or "").lower()

    def _rep(m):
        tok = m.group(0).lower()
        if tok in t_low:
            return m.group(0)
        # Whisper frequently transcribes "banned" as "ban" or "band"
        if tok.startswith("ban") and re.search(r"\b(?:ban(?:ned|s|ning)?|band)\b", t_low):
            return m.group(0)
        return ""

    cleaned = CLICKBAIT_FORBIDDEN_IF_UNSPOKEN_RE.sub(_rep, src)
    cleaned = BRAND_SAFE_BANNED_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Never leave a broken verbless clause like "He a viewer..." after mid-sentence verb removal
    broken_re = r"\b(?:he|she|they|i|we|mods?|streamer)\s+(?:a|an|the|my|his|her|your)\b"
    if re.search(broken_re, cleaned, re.I) and not re.search(broken_re, src, re.I):
        return ""
    return cleaned


_HOOK_SPECIAL_CASE = {
    "gta": "GTA", "gta6": "GTA 6", "vi": "VI", "npc": "NPC", "npcs": "NPCs",
    "ishowspeed": "IShowSpeed", "caseoh": "CaseOh", "xqc": "xQc", "xqcow": "xQc",
    "kai": "Kai", "cenat": "Cenat", "jynxzi": "Jynxzi", "vice": "Vice", "city": "City",
    "leonida": "Leonida", "lucia": "Lucia", "jason": "Jason", "rockstar": "Rockstar",
    "florida": "Florida", "fbi": "FBI", "swat": "SWAT", "vip": "VIP", "ai": "AI", "fps": "FPS",
}
_CRINGE_BUZZWORDS_RE = re.compile(
    r"\b(skibidi|rizz|sigma|gyatt|ohio|fanum\s+tax|no\s+cap|bussin|slay|fam|yeet|epic\s+gaming\s+moment|must\s+watch)\b",
    re.I,
)


def _to_sentence_case_hook(words: list) -> str:
    out = []
    for idx, w in enumerate(words):
        low = w.lower()
        if low in _HOOK_SPECIAL_CASE:
            out.append(_HOOK_SPECIAL_CASE[low])
        elif idx == 0:
            out.append(low[0].upper() + low[1:] if len(low) > 1 else low.upper())
        else:
            out.append(low)
    return " ".join(out)


def _guard_and_format_hook(raw_hook: str, raw_text: str, title: str) -> str:
    """Punchy 4-7 word Sentence-case headline (<=38 chars), zero dangling endings, zero cringe/ungrounded clickbait."""
    de_baited = _strip_unspoken_clickbait(str(raw_hook or ""), raw_text)
    de_cringed = _CRINGE_BUZZWORDS_RE.sub("", de_baited)
    clean = re.sub(r"[^A-Za-z0-9'\s!?-]", " ", de_cringed)
    clean = re.sub(r"[-]+", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip()
    ctx = f"{title} {raw_text}".lower()
    if "coolest" in ctx:
        clean = re.sub(r"\bCOLDEST\b", "coolest", clean, flags=re.I)
    clean = re.sub(r"\bRAGE\s+BADER\b", "rage baiter", clean, flags=re.I)

    words = clean.split()
    while words and words[0].upper() in {"AND", "SO", "BUT", "BECAUSE", "THEN", "OR", "WELL"} and len(words) > 3:
        words.pop(0)
    if re.match(r"^(PEAK MOMENT|CLIP)\b", " ".join(words), re.I):
        words = []
    if len(words) > 7:
        words = words[:7]
    while words and len(" ".join(words)) > 38 and len(words) > 3:
        words.pop()
    while words and DANGLING_HOOK_END_RE.match(words[-1].upper()) and len(words) > 3:
        words.pop()
    while words and len(" ".join(words)) > 38 and len(words) > 1:
        words.pop()
    if (
        not words
        or len(words) < 3
        or len(words) > 7
        or len(" ".join(words)) > 38
        or DANGLING_HOOK_END_RE.match(words[-1].upper())
    ):
        fb = _safe_hook_from_text(raw_text, _strip_unspoken_clickbait(title, raw_text))
        return _to_sentence_case_hook(fb.split())
    return _to_sentence_case_hook(words)
    return " ".join(words)


def _safe_hook_from_text(text: str, title: str) -> str:
    """Synthesize a clean 3-7 word (<=38 char) grounded headline without mid-clause truncation or dangling verbs."""
    t_clean = _strip_unspoken_clickbait(title, text)
    # Try clean title words first if headline-like (not generic)
    t_words = [
        w.upper() for w in re.findall(r"[A-Za-z0-9']+", str(t_clean or ""))
        if not re.match(r"^(PEAK|CLIP|MOMENT|GAMING)$", w, re.I)
    ][:7]
    while t_words and DANGLING_HOOK_END_RE.match(t_words[-1]) and len(t_words) > 3:
        t_words.pop()
    while t_words and len(" ".join(t_words)) > 38 and len(t_words) > 3:
        t_words.pop()
    while t_words and DANGLING_HOOK_END_RE.match(t_words[-1]) and len(t_words) > 3:
        t_words.pop()
    if 3 <= len(t_words) <= 7 and len(" ".join(t_words)) <= 38 and not DANGLING_HOOK_END_RE.match(t_words[-1]):
        return " ".join(t_words)

    clean_words = re.findall(r"[A-Za-z0-9']+", _strip_unspoken_clickbait(text, text))
    stop = {
        "AND", "THE", "THIS", "THAT", "WITH", "JUST", "LIKE", "YEAH", "OKAY", "UH", "UM",
        "IF", "OR", "TO", "OF", "IN", "ON", "A", "AN", "FOR", "AT", "BECAUSE", "SO", "BUT",
        "IT", "ITS", "IT'S", "IS", "ARE", "WAS", "WERE", "BE", "BEEN", "I", "IM", "I'M", "YOU", "WE", "THEY", "HE", "SHE", "MY", "YOUR",
    }
    kept = []
    for w in clean_words:
        wu = w.upper()
        if wu in stop or len(wu) > 10:
            continue
        if wu not in kept:
            kept.append(wu)
        if len(kept) >= 6:
            break
    while kept and DANGLING_HOOK_END_RE.match(kept[-1]) and len(kept) > 3:
        kept.pop()
    while kept and len(" ".join(kept)) > 38 and len(kept) > 3:
        kept.pop()
    if 3 <= len(kept) <= 7 and len(" ".join(kept)) <= 38 and not DANGLING_HOOK_END_RE.match(kept[-1]):
        return " ".join(kept)
    return "LIVE STREAM CHAOS REACTION"


def _strip_speaker_prefix(line: str) -> str:
    s = re.sub(r"^\[[^\]]*\[[^\]]+\]\]\s*", "", str(line or ""))
    s = re.sub(r"^\[[^\]]+\]\s*", "", s)
    return s.lstrip("] ").strip()


def _extract_topic_phrase(raw_text: str) -> str:
    """Extract a crisp 2-3 content word phrase from transcript avoiding filler/profanity."""
    stop = {
        "the", "and", "that", "this", "with", "just", "like", "yeah", "okay", "what", "when", "where",
        "they", "them", "there", "their", "have", "from", "about", "right", "here", "really", "actually",
        "going", "gonna", "wanna", "bro", "dude", "guys", "wait", "whoa", "huh", "shit", "fuck", "fucking",
        "mean", "know", "think", "look", "see", "get", "got", "make", "said", "youre", "dont",
    }
    toks = [w for w in re.findall(r"[A-Za-z][A-Za-z']{2,12}", str(raw_text or "")) if w.lower() not in stop]
    seen = []
    for w in toks:
        wl = w.lower()
        if wl not in {x.lower() for x in seen}:
            seen.append(w.capitalize() if wl not in _HOOK_SPECIAL_CASE else _HOOK_SPECIAL_CASE[wl])
        if len(seen) >= 3:
            break
    return " ".join(seen)


def _grounded_literal_metadata(
    visual_ev: str = "",
    pitch: str = "",
    detected_game: str = "",
    streamer_handle: str = "",
    idx: int = 1,
    raw_text: str = "",
    used_titles: set | None = None,
) -> dict:
    """Grounded literal metadata builder (ZERO fake trope templates; only uses pitch/visual/transcript)."""
    creator = str(streamer_handle or "").strip().lstrip("@")
    short_creator = creator if (creator and creator.lower() not in {"streamer", "unknown"}) else "Streamer"
    game_lbl = str(detected_game or "").strip()
    if not game_lbl or game_lbl.lower() in {"unknown", "gaming"}:
        game_lbl = "stream"

    src_line = str(pitch or "").strip() or str(visual_ev or "").strip()
    is_generic_src = (
        not src_line
        or bool(ROBOTIC_COPY_RE.search(src_line))
        or bool(re.search(r"3x3\s+(?:grid|storyboard)|centered around reaction peak|active webcam reaction|\bt=\d+(?:\.\d+)?s\b", src_line, re.I))
    )
    topic_p = _extract_topic_phrase(raw_text)

    if not is_generic_src:
        clean_words = [w for w in re.findall(r"[A-Za-z0-9']+", src_line) if len(w) <= 14][:7]
        base_title = " ".join(w.capitalize() if w.lower() not in _HOOK_SPECIAL_CASE else _HOOK_SPECIAL_CASE[w.lower()] for w in clean_words[:6])
        base_desc = src_line.rstrip(".") + "."
    elif topic_p:
        base_title = f"{topic_p} Reaction" if len(topic_p.split()) >= 2 else f"{short_creator} {topic_p} Moment"
        base_desc = f"Live {game_lbl} moment centered on {topic_p.lower()}."
    else:
        base_title = f"{short_creator} {game_lbl} Moment {idx}"
        base_desc = f"Live {game_lbl} moment caught on stream."

    if is_garbage_title_or_hook(base_title, raw_text):
        base_title = f"{short_creator} {game_lbl} Moment {idx}"

    if used_titles is not None and base_title.lower() in used_titles:
        base_title = f"{base_title[:48]} ({idx})"
    if used_titles is not None:
        used_titles.add(base_title.lower())

    hook = _guard_and_format_hook(base_title, raw_text, base_title)
    if is_garbage_title_or_hook(hook, raw_text):
        hook = f"{short_creator} caught this live"
    yt_title = f"{short_creator}: {base_title}" if not base_title.lower().startswith(short_creator.lower()) else base_title

    return {
        "title": base_title[:58],
        "youtube_title": yt_title[:68],
        "hook_caption": hook[:38],
        "short_description": base_desc,
        "comment_bait_question": "what would you have done here",
    }


def _repair_bad_titles_with_llm(
    bad_clips: list,
    api_keys: list,
    mistral_keys: list,
    streamer_handle: str = "",
) -> dict:
    """Run 1 fast targeted text-only repair prompt for clips whose title/hook failed validation."""
    if not bad_clips or (not api_keys and not mistral_keys):
        return {}
    items_desc = []
    for item in bad_clips[:6]:
        items_desc.append(
            f"- candidate_id={item['candidate_id']} | game={item.get('game') or 'Gaming'} | streamer={streamer_handle or 'Streamer'}\n"
            f"  visual_event={item['visual_ev']}\n"
            f"  transcript_snippet={item['transcript'][:260]}"
        )
    repair_prompt = (
        "You are a viral YouTube Shorts title/hook editor.\n"
        "Rewrite ONLY the metadata for these clips because their prior titles copied raw Whisper filler.\n"
        "STRICT RULES:\n"
        "- Base EVERY word strictly on `game`, `visual_event`, and `transcript_snippet`. NEVER invent events.\n"
        "- NEVER start title/yt_title/hook_caption with: Whoa, Huh, Yeah, Um, Uh, Wait, So, Like, Well, Okay, Alright, I mean.\n"
        "- NEVER copy the first 6 spoken words verbatim.\n"
        "- `hook_caption`: 4-7 punchy words in Sentence case (<=38 chars).\n"
        "- `yt_title`: natural high-CTR clip title (<=68 chars) naming the actual game.\n"
        "- `desc_line`: 1 casual deadpan reaction line (NO 'Bro really said' or 'Streamer reflects').\n"
        "- `comment_hook`: 1 short natural Shorts comment prompt.\n\n"
        "CLIPS TO REPAIR:\n" + "\n".join(items_desc) + "\n\n"
        "OUTPUT STRICT JSON ONLY:\n"
        "{\"repairs\": [{\"candidate_id\": \"cand_1\", \"title\": \"...\", \"yt_title\": \"...\", \"hook_caption\": \"...\", \"desc_line\": \"...\", \"comment_hook\": \"...\"}]}"
    )
    raw = None
    if api_keys:
        raw, _ = call_gemini_vision(repair_prompt, [], api_keys[:2], EDITOR_MODELS[:2] + SCOUT_MODELS[:1])
    if not raw and mistral_keys:
        raw, _ = call_mistral_fallback(repair_prompt, mistral_keys[:1], model="mistral-small-latest")
    if not raw:
        return {}
    try:
        cleaned = raw.replace("```json", "").replace("```", "").strip()
        m = re.search(r"\{[\s\S]*\}", cleaned)
        parsed = json.loads(m.group(0) if m else cleaned)
        out = {}
        for r in (parsed.get("repairs") or []):
            if isinstance(r, dict) and r.get("candidate_id"):
                out[str(r["candidate_id"])] = r
        return out
    except Exception:
        return {}


def _smart_clip_title(hook: str, raw_txt: str, climax_q: str, arch: str, idx: int, visual_ev: str = "", streamer_handle: str = "") -> str:
    """Build a descriptive, non-generic Short title — NEVER slicing raw Whisper filler openings."""
    if hook and not is_garbage_title_or_hook(hook, raw_txt):
        h_words = [
            _HOOK_SPECIAL_CASE[w.lower()] if w.lower() in _HOOK_SPECIAL_CASE else w.capitalize()
            for w in re.findall(r"[A-Za-z0-9']+", hook)
        ]
        if len(h_words) >= 3:
            return " ".join(h_words)[:55].strip()
    return _grounded_literal_metadata(visual_ev=visual_ev, streamer_handle=streamer_handle, idx=idx, raw_text=raw_txt)["title"]


def _build_short_description(cl: dict, cand_raw_txt: str = "", climax_q: str = "", visual_note: str = "", arch: str = "", streamer_handle: str = "", idx: int = 1) -> str:
    """Guarantee a concrete, casual clip-editor description (zero robotic 3rd-person or timestamp slop)."""
    explicit = str(cl.get("desc_line") or cl.get("short_description") or "").strip()
    is_stale_vis = bool(re.search(r"\bt=\d+(?:\.\d+)?s\b|3x3\s+(?:grid|storyboard)|reaction peak", explicit, re.I))
    if explicit and len(explicit) >= 16 and not ROBOTIC_COPY_RE.search(explicit) and not is_stale_vis:
        return explicit
    return _grounded_literal_metadata(
        visual_ev=visual_note,
        detected_game=str(cl.get("detected_game") or ""),
        streamer_handle=streamer_handle,
        idx=idx,
        raw_text=cand_raw_txt,
    )["short_description"]


def _words_text(words: list, t0: float, t1: float) -> str:
    if not words:
        return ""
    picked = []
    for w in words:
        ws = float(w.get("start", 0.0))
        we = float(w.get("end", ws))
        mid = (ws + we) * 0.5
        if t0 <= mid <= t1:
            tok = str(w.get("word", "")).strip()
            if tok:
                picked.append((ws, we, tok))
    # Trim 1-3 dangling overlapping words leaked right after a terminal [.!?] within the closing 0.65s
    if len(picked) >= 4:
        for cut_idx in range(len(picked) - 1, max(-1, len(picked) - 5), -1):
            _, we_c, tok_c = picked[cut_idx]
            if cut_idx < len(picked) - 1 and we_c >= t1 - 0.65 and re.search(r"(?<!\.)[.!?][\"'\)]*$", tok_c):
                tail_toks = [p[2] for p in picked[cut_idx + 1 :]]
                if not re.search(r"[.!?][\"'\)]*$", tail_toks[-1]):
                    picked = picked[: cut_idx + 1]
                break
    return " ".join(p[2] for p in picked).strip()


def _trim_leading_dead_air(st: float, en: float, words: list, payoff_t: float, hi_bound: float | None = None) -> tuple[float, float]:
    """Advance clip start past >1.5s leading silent gaps (0-3s Hook Energy Check), extending end within hi_bound if needed."""
    if not words:
        return st, en
    max_hi = float(hi_bound) if hi_bound is not None else float(words[-1].get("end", en))
    seg_ws = [w for w in words if float(w.get("end", 0.0)) >= st and float(w.get("start", 0.0)) <= max(en, max_hi)]
    if len(seg_ws) < 2:
        return st, en
    # Hard 0-3s opening speech density check: if [st, st+3.0] has < 2 spoken words, advance start to real speech onset
    w_in_3s = [w for w in seg_ws if float(w.get("start", 0.0)) <= st + 3.0]
    if len(w_in_3s) < 2:
        for i in range(len(seg_ws) - 1):
            g = float(seg_ws[i + 1].get("start", 0.0)) - float(seg_ws[i].get("end", 0.0))
            nxt_st = float(seg_ws[i + 1].get("start", 0.0))
            if (g > 1.5 or nxt_st > st + 2.2) and nxt_st <= st + 12.0:
                after_start = max(st, nxt_st - 0.20)
                new_en = max(en, min(max_hi, after_start + 18.0))
                if (new_en - after_start) >= 14.0 and (payoff_t <= after_start or after_start <= payoff_t - 4.0):
                    return round(after_start, 2), round(new_en, 2)
    for i in range(min(4, len(seg_ws) - 1)):
        g = float(seg_ws[i + 1].get("start", 0.0)) - float(seg_ws[i].get("end", 0.0))
        if g > 2.2:
            after_start = float(seg_ws[i + 1].get("start", st)) - 0.20
            new_en = max(en, min(max_hi, after_start + 18.0))
            if (new_en - after_start) >= 14.0 and (payoff_t <= after_start or after_start <= payoff_t - 4.0):
                return round(after_start, 2), round(new_en, 2)
            before_end = float(seg_ws[i].get("end", en)) + 0.15
            if (before_end - st) >= 14.0 and payoff_t <= before_end + 1.0:
                return st, round(before_end, 2)
    return st, en


def _snap_boundary_with_words(
    st: float,
    en: float,
    words: list,
    w_starts: list,
    payoff_t: float,
    lo_bound: float,
    hi_bound: float,
    min_dur_floor: float = 20.0,
    target_max_dur: float = 45.0,
) -> tuple[float, float, str, str, str]:
    """
    Snap [st, en] cleanly to Whisper word/sentence boundaries targeting 25s-45s arcs (floor 20.0s, cap 45.5s):
    - Start on terminal punctuation [.!?] or pause >= 0.42s without leading filler/ellipsis.
    - End on terminal punctuation [.!?] preserving 1.5s-3.5s aftermath, <= 1.2s trailing silence, zero weak mumble tails.
    """
    if not words:
        return round(st, 2), round(en, 2), "", "", ""
    st, en = _trim_leading_dead_air(st, en, words, payoff_t, hi_bound=hi_bound)

    max_end = float(words[-1].get("end", hi_bound))
    lo = max(3.0, lo_bound - 2.0)
    hi = min(max_end, hi_bound + 3.0)
    if words:
        first_win_w = next((w for w in words if float(w.get("end", 0.0)) >= lo), None)
        last_win_w = next((w for w in reversed(words) if float(w.get("start", 0.0)) <= hi), None)
        if first_win_w and float(first_win_w.get("start", lo)) - lo > 2.0:
            lo = max(lo, float(first_win_w["start"]) - 0.15)
        if last_win_w and hi - float(last_win_w.get("end", hi)) > 2.0:
            hi = min(hi, float(last_win_w["end"]) + 0.35)
        st = max(lo, st)

    # Expand backward slightly only if clip fell below min_dur_floor (20.0s)
    if payoff_t > 0.0 and (en - st) < min_dur_floor:
        st = max(lo, min(st, payoff_t - max(22.0, min_dur_floor + 2.0)))

    # 1. Find clean start candidate near `st`
    clean_starts = []
    idx0 = max(0, bisect_left(w_starts, max(lo, st - 4.0)))
    for i in range(idx0, len(words)):
        ws = float(words[i].get("start", 0.0))
        if ws > st + 6.0:
            break
        if ws < lo - 0.1:
            continue
        tok = str(words[i].get("word", "")).strip()
        if "..." in tok or "…" in tok:
            continue
        if i == 0:
            clean_starts.append((abs(ws - st), max(lo, ws)))
            continue
        prev_tok = str(words[i - 1].get("word", "")).strip()
        prev_end = float(words[i - 1].get("end", ws))
        gap = max(0.0, ws - prev_end)
        ends_term = bool(re.search(r"(?<!\.)[.!?][\"'\)]*$", prev_tok)) and ("..." not in prev_tok and "…" not in prev_tok)
        if (ends_term or gap >= 0.42) and not FILLER_OPENERS_RE.match(tok) and not tok.startswith("..."):
            lookahead = " ".join(str(words[k].get("word", "")).strip() for k in range(i, min(len(words), i + 5)))
            ell_pen = 50.0 if ("..." in lookahead or "…" in lookahead) else 0.0
            span_ok = (hi - ws) >= min_dur_floor or ws <= lo + 3.0
            if span_ok:
                clean_starts.append((abs(ws - st) + (0.0 if ends_term else 2.5) + ell_pen, max(lo, max(3.0, ws - 0.08))))
    if clean_starts:
        clean_starts.sort(key=lambda x: x[0])
        st = round(clean_starts[0][1], 2)

    # 2. Ensure payoff aftermath (1.5s - 3.5s after payoff_t), duration 20.0s-45.0s, and strong terminal sentence
    min_dur_end = st + min_dur_floor
    pref_end = max(min_dur_end, min(st + target_max_dur - 2.0, (payoff_t + 2.8) if payoff_t > st else en))
    max_target_end = min(hi, st + target_max_dur)
    min_target_end = min(max_target_end, min_dur_end)

    clean_ends = []
    idx_e = max(0, bisect_left(w_starts, st + max(12.0, min_dur_floor - 3.0)))
    for i in range(idx_e, len(words)):
        we = float(words[i].get("end", words[i].get("start", 0.0)))
        if we > max_target_end:
            break
        if we < st + min_dur_floor - 1.0 and max_target_end >= min_dur_end:
            continue
        tok = str(words[i].get("word", "")).strip()
        sent_tail_words = []
        for k in range(i, max(-1, i - 4), -1):
            w_k = str(words[k].get("word", "")).strip()
            if k < i and re.search(r"[.!?]$", w_k):
                break
            sent_tail_words.insert(0, w_k)
        tail_phrase = " ".join(sent_tail_words).strip()
        is_weak_mumble = bool(WEAK_TAIL_FILLER_RE.match(tail_phrase))
        next_start = float(words[i + 1].get("start", we + 4.0)) if i + 1 < len(words) else (we + 4.0)
        gap_after = max(0.0, next_start - we)
        ends_term = bool(re.search(r"(?<!\.)[.!?][\"'\)]*$", tok)) and ("..." not in tok and "…" not in tok)
        dangling_end = bool(re.search(r"(?:--|—|,|:|\.\.\.|…|\b(?:and|but|so|or|to|the|a|an|if|that|with|for|of|in|on|at|like|want|know|see))$", tok, re.I))
        if (ends_term or gap_after >= 0.42) and not dangling_end:
            pen = (0.0 if ends_term else 3.0) + (18.0 if is_weak_mumble else 0.0) + (8.0 if (payoff_t > st and we < payoff_t + 1.5 and we < max_end - 2.0) else 0.0)
            tail_pad = min(0.28, max(0.03, next_start - we - 0.04)) if next_start > we + 0.04 else 0.04
            clean_ends.append((abs(we - min(max_target_end, pref_end)) + pen, min(hi, we + tail_pad)))
    if clean_ends:
        clean_ends.sort(key=lambda x: x[0])
        en = round(clean_ends[0][1], 2)
    else:
        en = round(min(max_target_end, max(min_target_end, en)), 2)

    # Trim trailing dead air > 1.2s past last spoken word unconditionally (never pad silent tail)
    tail_ws = [w for w in words if st <= float(w.get("end", 0.0)) <= en]
    if tail_ws:
        last_w_end = float(tail_ws[-1].get("end", en))
        if en - last_w_end > 1.2:
            en = round(last_w_end + 0.35, 2)

    if en - st < min_dur_floor and st - lo > 1.0:
        need = (min_dur_floor + 0.5) - (en - st)
        new_st_cand = max(lo, st - need)
        if new_st_cand < st - 0.5:
            st = round(new_st_cand, 2)

    pre_words = [
        str(w.get("word", "")).strip()
        for w in words
        if max(0.0, st - 15.0) <= ((float(w.get("start", 0.0)) + float(w.get("end", w.get("start", 0.0)))) * 0.5) < st - 0.02
    ][-10:]
    pre_ctx = " ".join(pre_words).strip()
    post_ctx = _words_text(words, en + 0.05, min(max_end, en + 5.0))
    spoken = _words_text(words, st, en)
    return st, en, spoken, pre_ctx, post_ctx


def _map_meme_timestamp(raw_ts, clean_segs: list, cand: dict, payoff_t: float) -> float:
    """Fix 1.5: Map MM.SS float hints or stream-absolute times into clip-relative seconds deterministically."""
    total_dur = max(2.0, sum(s["end"] - s["start"] for s in clean_segs))
    s0 = clean_segs[0]["start"] if clean_segs else 0.0
    try:
        val = float(raw_ts)
    except (TypeError, ValueError):
        val = -1.0

    # Check if MM.SS decimal encoding (e.g. 22.12 when clip starts past 1200s)
    if val >= 0.0 and s0 > 120.0 and 0.0 < val < s0 and (val * 60.0) >= s0 - 15.0:
        mins = int(val)
        secs = int(round((val - mins) * 100.0))
        if 0 <= secs < 60:
            val = float(mins * 60 + secs)

    # Check if stream-absolute timestamp inside segments
    if val >= s0 - 1.0:
        acc = 0.0
        for seg in clean_segs:
            if val <= seg["end"] + 1.0:
                rel = acc + max(0.0, val - seg["start"])
                return round(max(0.8, min(total_dur - 0.8, rel)), 2)
            acc += seg["end"] - seg["start"]

    # Already clip-relative?
    if 0.8 <= val <= total_dur - 0.8:
        return round(val, 2)

    # Fallback: payoff_time relative offset
    acc = 0.0
    for seg in clean_segs:
        if payoff_t <= seg["end"] + 1.0:
            rel_p = acc + max(1.0, payoff_t - seg["start"])
            return round(max(1.0, min(total_dur - 1.0, rel_p)), 2)
        acc += seg["end"] - seg["start"]
    return round(max(1.5, total_dur * 0.72), 2)


def _signal_justification_from_cand(cand: dict, segs: list) -> dict:
    tags = list((cand or {}).get("signal_tags") or [])
    for s in (segs or []):
        tags.extend(s.get("signal_tags_in_window") or [])
    chat_t = next((t for t in tags if any(k in t for k in ("CHAT_BURST", "LAUGH_BURST", "CHAT_QUESTION_CLUSTER"))), "NONE")
    db_t = next((t for t in tags if any(k in t for k in ("SCREAM", "dB_PEAK"))), "NONE")
    face_t = next((t for t in tags if "FACE:" in t), "NONE")
    return {
        "chat_burst": chat_t,
        "db_spike": db_t,
        "face_emotion": face_t,
        "viewer_voice_present": any("VIEWER_OR_GAME_VOICE" in t or "NPC_OR_OTHER_VOICE" in t for t in tags),
    }


def deterministic_candidate_fallback(
    candidates: list,
    meme_files: list,
    words: list | None = None,
    max_clips: int | None = None,
    streamer_handle: str = "",
) -> dict:
    """Offline `--no-llm` deterministic EDL builder using literal metadata (zero fake trope templates)."""
    sfx = "vine-boom-sound-effect_KT89XIq.mp3" if "vine-boom-sound-effect_KT89XIq.mp3" in meme_files else meme_files[0]
    w_list = words or []
    w_starts = [float(w.get("start", 0.0)) for w in w_list]
    if max_clips is None:
        _, max_clips = _target_clip_range(candidates)

    clips = []
    used_titles: set[str] = set()
    for idx, c in enumerate(candidates[:max(1, max_clips)], start=1):
        w0 = float(c.get("window_start", 10.0))
        w1 = float(c.get("window_end", w0 + 150.0))
        tp = float(c.get("peak_time", (w0 + w1) * 0.5))
        # Target 25s-38s pacing centered around the peak
        st = max(w0, round(tp - 27.0, 2))
        en = min(w1, round(tp + 5.0, 2))
        if en - st < 25.0:
            st = max(w0, round(en - 30.0, 2))
            if en - st < 20.0:
                en = min(w1, round(st + 28.0, 2))
        spoken_seg, pre_ctx, post_ctx = c.get("raw_text") or "", "", ""
        if w_list:
            st, en, spoken_seg, pre_ctx, post_ctx = _snap_boundary_with_words(st, en, w_list, w_starts, tp, w0, w1)
            spoken_seg = spoken_seg or (c.get("raw_text") or "")

        lines = c.get("transcript_lines") or []
        raw_txt = spoken_seg or (c.get("raw_text") or "")
        arch = "OPEN_WORLD_CHAOS_OR_COP_CHASE"
        climax_q = ""
        for ln in reversed(lines):
            stripped = _strip_speaker_prefix(ln)
            if stripped and len(stripped.split()) >= 3 and not WEAK_TAIL_FILLER_RE.match(stripped):
                climax_q = stripped[:70]
                break
        vis_ev = str(c.get("scout_pitch") or "").strip()
        synth = _grounded_literal_metadata(
            visual_ev=vis_ev,
            pitch=vis_ev,
            detected_game=str(c.get("detected_game") or ""),
            streamer_handle=streamer_handle,
            idx=idx,
            raw_text=raw_txt,
            used_titles=used_titles,
        )
        clean_segs = [{
            "start": round(st, 2),
            "end": round(en, 2),
            "duration": round(en - st, 2),
            "role": "CONTINUOUS_ARC",
            "spoken_text": raw_txt,
            "signal_tags_in_window": list(c.get("signal_tags") or []),
        }]
        rel_peak = _map_meme_timestamp(tp, clean_segs, c, tp)
        visual_note = f"Watch the reaction spike at {rel_peak:.0f}s."
        clips.append({
            "clip_number": idx,
            "candidate_id": c.get("candidate_id", f"cand_{idx}"),
            "detected_game": str(c.get("detected_game") or ""),
            "title": synth["title"],
            "yt_title": synth["youtube_title"],
            "youtube_title": synth["youtube_title"],
            "narrative_archetype": arch,
            "hook_caption": synth["hook_caption"],
            "viral_caption": synth["hook_caption"],
            "short_description": synth["short_description"],
            "desc_line": synth["short_description"],
            "visual_value_note": visual_note,
            "comment_hook": synth["comment_bait_question"],
            "comment_bait_question": synth["comment_bait_question"],
            "is_story_spoiler": False,
            "is_nsfw_or_unsafe": False,
            "climax_quote": climax_q,
            "reaction_triggers": [{"quote": climax_q[:30], "sfx": sfx}] if climax_q else [],
            "memes": [{"timestamp": rel_peak, "file": sfx, "volume": 0.30}],
            "visual_evidence": vis_ev,
            "visual_event_description": vis_ev,
            "start_time": round(st, 2),
            "end_time": round(en, 2),
            "payoff_time": round(tp, 2),
            "total_duration_sec": round(en - st, 2),
            "segments": [{"start": round(st, 2), "end": round(en, 2), "role": "CONTINUOUS_ARC"}],
            "edl_segments": clean_segs,
            "virality_score": max(7.0, min(9.8, round(7.0 + float(c.get("virality_score", 1.5)) * 0.35, 1))),
            "cause_and_effect_setup": synth["short_description"],
            "assembled_spoken_script": raw_txt,
            "pre_hook_context_text": pre_ctx,
            "post_payoff_context_text": post_ctx,
            "signal_justification": _signal_justification_from_cand(c, clean_segs),
        })
    return {"clips": clips}


def _snap_end_below_cap(seg: dict, max_end: float, words: list, min_seg_dur: float = 16.0) -> None:
    """Trim seg['end'] down to <= max_end on a clean sentence boundary [.!?] instead of chopping mid-word."""
    seg_st = float(seg["start"])
    if not words:
        seg["end"] = round(max(seg_st + min_seg_dur, max_end), 2)
        return
    clean_cands = []
    for idx_w, w in enumerate(words):
        we = float(w.get("end", w.get("start", 0.0)))
        if we < seg_st + min_seg_dur or we > max_end:
            continue
        tok = str(w.get("word", "")).strip()
        if re.search(r"(?<!\.)[.!?][\"'\)]*$", tok) and "..." not in tok and "…" not in tok:
            nxt_st = float(words[idx_w + 1].get("start", we + 0.5)) if idx_w + 1 < len(words) else (we + 0.5)
            pad = min(0.25, max(0.03, nxt_st - we - 0.04)) if nxt_st > we + 0.04 else 0.04
            clean_cands.append(min(max_end, we + pad))
    if clean_cands:
        seg["end"] = round(clean_cands[-1], 2)
    else:
        # Fall back to latest word boundary <= max_end so we never slice inside a word
        word_ends = [float(w.get("end", 0.0)) for w in words if seg_st + min_seg_dur <= float(w.get("end", 0.0)) <= max_end]
        seg["end"] = round(word_ends[-1] + 0.15, 2) if word_ends else round(max_end, 2)


def normalize_director_clips(
    parsed: dict,
    candidates: list,
    meme_files: list,
    words: list | None = None,
    max_clips: int | None = None,
    streamer_handle: str = "",
    api_keys: list | None = None,
    mistral_keys: list | None = None,
    min_clips: int | None = None,
    min_dur_floor: float = 20.0,
    max_dur_cap: float = 45.0,
) -> dict:
    """Enforce single-scene bounds, 25s-45s sentence-snapped pacing (20s floor), quality-over-quantity (NO forced top-ups), and grounded metadata."""
    cand_map = {c.get("candidate_id"): c for c in candidates}
    meme_set = set(meme_files)
    default_sfx = "vine-boom-sound-effect_KT89XIq.mp3" if "vine-boom-sound-effect_KT89XIq.mp3" in meme_set else meme_files[0]
    w_list = words or []
    w_starts = [float(w.get("start", 0.0)) for w in w_list]
    _, def_max = _target_clip_range(candidates)
    if max_clips is None:
        max_clips = def_max

    raw_clips = parsed.get("clips") if isinstance(parsed, dict) else []
    if not isinstance(raw_clips, list) or not raw_clips:
        return {"clips": []}

    valid_clips = []
    used_titles: set[str] = set()
    for idx, cl in enumerate(raw_clips[:max(6, max_clips + 2)], start=1):
        if not isinstance(cl, dict) or cl.get("is_nsfw_or_unsafe") is True:
            continue
        cid = cl.get("candidate_id") or f"cand_{idx}"
        cand = cand_map.get(cid)
        if not cand and candidates:
            st_guess = float(cl.get("start_time") or (cl.get("segments") or [{}])[0].get("start", 0.0))
            cand = min(candidates, key=lambda x: abs(float(x.get("peak_time", 0.0)) - st_guess))

        w0 = float((cand or {}).get("window_start", 3.0))
        w1 = float((cand or {}).get("window_end", w0 + 150.0))
        payoff_t = float(cl.get("payoff_time") or (cand or {}).get("peak_time", w1 - 3.0))
        segs = [s for s in (cl.get("segments") or []) if isinstance(s, dict)]
        if not segs:
            st = float(cl.get("start_time") or w0)
            en = float(cl.get("end_time") or min(w1, st + 32.0))
            segs = [{"start": st, "end": en, "role": "CONTINUOUS_ARC"}]

        clean_segs = []
        for s in segs[:2]:
            s0 = max(max(3.0, w0 - 3.0), float(s.get("start", w0)))
            s1 = min(w1 + 3.0, float(s.get("end", s0 + 32.0)))
            if s1 - s0 >= 3.0:
                clean_segs.append({"start": round(s0, 2), "end": round(s1, 2), "role": s.get("role") or "CONTINUOUS_ARC"})
        if not clean_segs:
            s0 = round(max(3.0, w0), 2)
            s1 = round(min(w1, s0 + 32.0), 2)
            clean_segs = [{"start": s0, "end": s1, "role": "CONTINUOUS_ARC"}]

        if len(clean_segs) == 2 and (clean_segs[1]["start"] - clean_segs[0]["end"]) < 4.0:
            clean_segs = [{
                "start": clean_segs[0]["start"],
                "end": max(clean_segs[0]["end"], clean_segs[1]["end"]),
                "role": "CONTINUOUS_ARC",
            }]

        pre_ctx, post_ctx = "", ""
        if w_list and len(clean_segs) == 1:
            ns0, ns1, sp_txt, pre_ctx, post_ctx = _snap_boundary_with_words(
                clean_segs[0]["start"], clean_segs[0]["end"], w_list, w_starts, payoff_t, w0, w1,
                min_dur_floor=min_dur_floor, target_max_dur=max_dur_cap,
            )
            clean_segs[0]["start"], clean_segs[0]["end"] = ns0, ns1
            clean_segs[0]["spoken_text"] = sp_txt or (cand or {}).get("raw_text", "")
        else:
            if w_list and len(clean_segs) == 2:
                s0_a, _, _, pre_ctx, _ = _snap_boundary_with_words(
                    clean_segs[0]["start"], clean_segs[0]["end"], w_list, w_starts, clean_segs[0]["end"], w0, clean_segs[0]["end"],
                    min_dur_floor=min_dur_floor, target_max_dur=max_dur_cap,
                )
                _, s1_b, _, _, post_ctx = _snap_boundary_with_words(
                    clean_segs[1]["start"], clean_segs[1]["end"], w_list, w_starts, payoff_t, clean_segs[1]["start"], w1,
                    min_dur_floor=min_dur_floor, target_max_dur=max_dur_cap,
                )
                if clean_segs[0]["end"] - s0_a >= 4.0:
                    clean_segs[0]["start"] = s0_a
                if s1_b - clean_segs[1]["start"] >= 4.0:
                    clean_segs[1]["end"] = s1_b
            for cs in clean_segs:
                cs["spoken_text"] = _words_text(w_list, cs["start"], cs["end"]) if w_list else ""

        for cs in clean_segs:
            cs["duration"] = round(cs["end"] - cs["start"], 2)
            cs["signal_tags_in_window"] = list((cand or {}).get("signal_tags") or [])

        arch_val = str(cl.get("narrative_archetype") or "OPEN_WORLD_CHAOS_OR_COP_CHASE")
        det_game = str(cl.get("detected_game") or (cand or {}).get("detected_game") or "").strip()
        assembled = " ".join(cs.get("spoken_text") or "" for cs in clean_segs).strip() or (cand or {}).get("raw_text", "")
        vis_ev = str(cl.get("visual_evidence") or cl.get("visual_event_description") or "").strip()
        pitch = str((cand or {}).get("scout_pitch") or "").strip()
        is_spoiler = bool(cl.get("is_story_spoiler", False) or arch_val == "STORY_CUTSCENE_OR_TWIST_REACTION")

        _vscore = float(cl.get("virality_score") or (cand or {}).get("scout_score") or (cand or {}).get("est_virality_10") or 8.2)
        sil_ratio = float((cand or {}).get("streamer_silence_ratio") or 0.0)
        if arch_val == "STORY_CUTSCENE_OR_TWIST_REACTION" and sil_ratio > 0.55:
            _vscore = round(_vscore - 1.5, 2)
        if _vscore < 6.8:
            continue

        # Sentence-aware duration cap (never chop mid-sentence!) and hard 20s minimum floor
        tot_clip_dur = round(sum(cs["end"] - cs["start"] for cs in clean_segs), 2)
        if tot_clip_dur > max_dur_cap and clean_segs:
            excess = tot_clip_dur - max_dur_cap
            last_cs = clean_segs[-1]
            if (last_cs["end"] - last_cs["start"]) - excess >= 6.0:
                _snap_end_below_cap(last_cs, last_cs["end"] - excess, w_list, min_seg_dur=6.0)
                last_cs["duration"] = round(last_cs["end"] - last_cs["start"], 2)
                if w_list:
                    last_cs["spoken_text"] = _words_text(w_list, last_cs["start"], last_cs["end"])
                assembled = " ".join(cs.get("spoken_text") or "" for cs in clean_segs).strip() or assembled
                tot_clip_dur = round(sum(cs["end"] - cs["start"] for cs in clean_segs), 2)
        if tot_clip_dur < min_dur_floor:
            continue

        lit = _grounded_literal_metadata(
            visual_ev=vis_ev,
            pitch=pitch,
            detected_game=det_game,
            streamer_handle=streamer_handle,
            idx=idx,
            raw_text=assembled,
            used_titles=used_titles,
        )
        raw_title = _strip_unspoken_clickbait(str(cl.get("title") or "").strip(), assembled)
        raw_hook = str(cl.get("hook_caption") or "").strip()
        raw_yt = _strip_unspoken_clickbait(str(cl.get("youtube_title") or cl.get("yt_title") or "").strip(), assembled)[:68]

        needs_repair = (
            is_garbage_title_or_hook(raw_title, assembled)
            or is_garbage_title_or_hook(raw_hook, assembled)
            or (bool(raw_yt) and is_garbage_title_or_hook(raw_yt, assembled))
        )

        hook = lit["hook_caption"] if is_garbage_title_or_hook(raw_hook, assembled) else _guard_and_format_hook(raw_hook, assembled, raw_title or lit["title"])
        if is_garbage_title_or_hook(hook, assembled):
            hook = lit["hook_caption"]
        if is_garbage_title_or_hook(raw_title, assembled) or raw_title.lower() in used_titles:
            raw_title = lit["title"]
        used_titles.add(raw_title.lower())
        _yt_title = raw_yt if (raw_yt and not is_garbage_title_or_hook(raw_yt, assembled)) else lit["youtube_title"]

        memes_out = []
        raw_memes = cl.get("memes")
        for m in (raw_memes if isinstance(raw_memes, list) else []):
            if not isinstance(m, dict):
                continue
            mf = str(m.get("file") or m.get("sound") or m.get("name") or "")
            if mf not in meme_set:
                mf = default_sfx
            memes_out.append({
                "timestamp": _map_meme_timestamp(m.get("timestamp"), clean_segs, cand or {}, payoff_t),
                "file": mf,
                "volume": float(m.get("volume") or 0.30),
            })

        cause_setup = str(cl.get("cause_and_effect_setup") or "").strip()
        if len(cause_setup) < 16 or ROBOTIC_COPY_RE.search(cause_setup):
            cause_setup = lit["short_description"]

        visual_note = str(cl.get("visual_value_note") or "").strip()
        if not visual_note or "Watch for the peak moment mid-clip" in visual_note:
            visual_note = vis_ev or pitch or "Watch the live streamer reaction unfold here."
        short_desc = _build_short_description(
            {**cl, "detected_game": det_game},
            assembled,
            str(cl.get("climax_quote") or ""),
            vis_ev or pitch,
            arch=arch_val,
            streamer_handle=streamer_handle,
            idx=idx,
        )

        _raw_comment = str(cl.get("comment_hook") or cl.get("comment_bait_question") or "").strip()
        if not _raw_comment or ROBOTIC_COPY_RE.search(_raw_comment) or re.match(r"^(would you have survived this|what would you have done here|what's the worst|bro really said)\??", _raw_comment, re.I):
            _raw_comment = lit["comment_bait_question"]

        valid_clips.append({
            "clip_number": len(valid_clips) + 1,
            "candidate_id": cid,
            "detected_game": det_game,
            "title": raw_title[:60],
            "yt_title": _yt_title[:68],
            "youtube_title": _yt_title[:68],
            "narrative_archetype": arch_val,
            "hook_caption": hook,
            "viral_caption": hook,
            "grounding_quote": str(cl.get("grounding_quote") or cl.get("climax_quote") or "").strip(),
            "desc_line": short_desc,
            "short_description": short_desc,
            "visual_value_note": visual_note,
            "comment_hook": _raw_comment,
            "comment_bait_question": _raw_comment,
            "is_story_spoiler": is_spoiler,
            "is_nsfw_or_unsafe": False,
            "climax_quote": str(cl.get("climax_quote") or "").strip(),
            "reaction_triggers": cl.get("reaction_triggers") if isinstance(cl.get("reaction_triggers"), list) else [],
            "memes": memes_out,
            "visual_evidence": vis_ev,
            "visual_event_description": vis_ev,
            "start_time": clean_segs[0]["start"],
            "end_time": clean_segs[-1]["end"],
            "payoff_time": round(payoff_t, 2),
            "total_duration_sec": tot_clip_dur,
            "segments": [{"start": cs["start"], "end": cs["end"], "role": cs["role"]} for cs in clean_segs],
            "edl_segments": clean_segs,
            "virality_score": _vscore,
            "cause_and_effect_setup": cause_setup,
            "assembled_spoken_script": assembled,
            "pre_hook_context_text": pre_ctx,
            "post_payoff_context_text": post_ctx,
            "signal_justification": _signal_justification_from_cand(cand or {}, clean_segs),
            "_needs_title_repair": needs_repair,
        })
        if len(valid_clips) >= max_clips:
            break

    # 1 targeted grounded repair prompt for any clip whose LLM title/hook failed validation
    to_repair = [
        {
            "candidate_id": c["candidate_id"],
            "game": c.get("detected_game") or "Gaming",
            "arch": c["narrative_archetype"],
            "visual_ev": c["visual_event_description"],
            "transcript": c["assembled_spoken_script"],
        }
        for c in valid_clips if c.get("_needs_title_repair")
    ]
    if to_repair and (api_keys or mistral_keys):
        repaired_map = _repair_bad_titles_with_llm(to_repair, api_keys or [], mistral_keys or [], streamer_handle=streamer_handle)
        for c in valid_clips:
            rep = repaired_map.get(c["candidate_id"])
            if not rep:
                continue
            asm = c["assembled_spoken_script"]
            if rep.get("title") and not is_garbage_title_or_hook(rep["title"], asm):
                c["title"] = _strip_unspoken_clickbait(str(rep["title"]), asm)[:60]
            if rep.get("yt_title") and not is_garbage_title_or_hook(rep["yt_title"], asm):
                c["yt_title"] = _strip_unspoken_clickbait(str(rep["yt_title"]), asm)[:68]
                c["youtube_title"] = c["yt_title"]
            if rep.get("hook_caption") and not is_garbage_title_or_hook(rep["hook_caption"], asm):
                c["hook_caption"] = _guard_and_format_hook(str(rep["hook_caption"]), asm, c["title"])
                c["viral_caption"] = c["hook_caption"]
            if rep.get("desc_line") and not ROBOTIC_COPY_RE.search(str(rep["desc_line"])):
                c["desc_line"] = str(rep["desc_line"]).strip()
                c["short_description"] = c["desc_line"]
            if rep.get("comment_hook") and not ROBOTIC_COPY_RE.search(str(rep["comment_hook"])):
                c["comment_hook"] = str(rep["comment_hook"]).strip()
                c["comment_bait_question"] = c["comment_hook"]

    for c in valid_clips:
        c.pop("_needs_title_repair", None)

    return {"clips": valid_clips}


def main():
    parser = argparse.ArgumentParser(description="Run Map-Reduce Scout -> Editor Vision Director on 2.5m Screenplay windows.")
    parser.add_argument("--candidates", default="/files/temp/gta6_candidates.json")
    parser.add_argument("--summary", default="/files/temp/global_summary.json")
    parser.add_argument("--transcript", default="")
    parser.add_argument("--out", default="/files/temp/gta6_vision_director_out.json")
    parser.add_argument("--meme-dir", default="/files/memes")
    parser.add_argument("--workers", type=int, default=2, help="Parallel API workers (capped 1..3 for free-tier RPM safety)")
    parser.add_argument("--no-llm", action="store_true", help="Skip external LLM calls and run offline deterministic EDL builder")
    args = parser.parse_args()

    cand_doc = _load_json(args.candidates) or {}
    candidates = cand_doc.get("candidates") or []
    summary_doc = _load_json(args.summary) or {}
    override_doc = _load_json("/files/temp/iteration_dataset_override.json") if not args.transcript else None
    tx_cand = args.transcript or ((override_doc or {}).get("transcript_path") if isinstance(override_doc, dict) else "")
    tx_path = tx_cand if (tx_cand and os.path.exists(tx_cand)) else "/files/temp/transcript.json"
    tx_doc = _load_json(tx_path) or {}
    words = tx_doc.get("words") or (tx_doc.get("x_groq") or {}).get("words") or []
    meme_files = list_meme_files(args.meme_dir)
    min_clips, max_clips = _target_clip_range(candidates, cand_doc)

    if not candidates:
        out_payload = {"clips": [], "meta": {"error": "no_candidates"}}
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(out_payload, f, indent=2)
        print(json.dumps({"text": json.dumps(out_payload), "meta": out_payload["meta"]}))
        return

    streamer_handle = _extract_streamer_handle(cand_doc, summary_doc)
    meta = {
        "mode": "map_reduce_scout_editor",
        "min_clips": min_clips,
        "max_clips": max_clips,
        "candidates_in": len(candidates),
    }

    if args.no_llm:
        meta["provider"] = "offline_deterministic_no_llm"
        normalized = deterministic_candidate_fallback(
            candidates, meme_files, words=words, max_clips=max_clips, streamer_handle=streamer_handle
        )
    else:
        api_keys = collect_gemini_keys()
        m_keys = collect_mistral_keys()
        eff_workers = max(1, min(3, int(args.workers or 2)))

        # Pass 1: Scout (Flash-Lite, parallel rate-limit safe) -> strict 8+ ACTIVE_GAMEPLAY gate
        winners, scout_audit = run_scout_pass(
            candidates, summary_doc, api_keys, m_keys, streamer_handle=streamer_handle, workers=eff_workers
        )
        meta["scout_passed"] = len(winners)
        meta["scout_audit"] = scout_audit

        if not winners:
            meta["provider"] = "scout_rejected_all"
            normalized = {"clips": []}
        else:
            # Pass 2: Editor (full Flash, few-shot) -> ONLY top 8+ winners
            raw_editor_clips, editor_meta = run_editor_pass(
                winners, meme_files, api_keys, m_keys,
                streamer_handle=streamer_handle, max_clips=max_clips, workers=eff_workers,
            )
            meta["editor_meta"] = editor_meta
            meta["provider"] = next((em.get("provider") for em in editor_meta if em.get("provider") not in (None, "none")), "none")
            normalized = normalize_director_clips(
                {"clips": raw_editor_clips},
                winners,
                meme_files,
                words=words,
                max_clips=max_clips,
                streamer_handle=streamer_handle,
                api_keys=api_keys,
                mistral_keys=m_keys,
            )

    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"clips": normalized["clips"], "meta": meta}, f, indent=2)

    print(json.dumps({
        "text": json.dumps({"clips": normalized["clips"]}),
        "clips_count": len(normalized["clips"]),
        "meta": meta,
    }))


if __name__ == "__main__":
    main()
