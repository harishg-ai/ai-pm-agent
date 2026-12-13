"""Turn any transcript format into numbered lines {idx, speaker, ts, text}.

Handles WebVTT (Teams writes "<v Name>text</v>"), SRT, "Name: text", "[00:01:02] Name: text",
"**Name:** text" (Granola / markdown note exports), "Name  00:01" header style (Otter / Wispr Flow),
Deepgram diarized segments, and plain paragraphs (speaker unknown).
"""
import re

_NAME = r"[A-Z][\w.'-]*(?: [A-Z][\w.'-]*){0,3}"
_TS = r"(?:\d{1,2}:)?\d{1,2}:\d{2}"


def parse_transcript(content: str, fmt: str = "auto", segments: list | None = None) -> list[dict]:
    if segments:
        lines = [{"speaker": s.get("speaker"), "ts": s.get("ts"), "text": str(s.get("text", "")).strip()} for s in segments]
        return _number([l for l in lines if l["text"]])
    text = (content or "").replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    if fmt in ("vtt", "srt") or text.startswith("WEBVTT") or re.match(r"^\d+\n\d{2}:\d{2}:\d{2},\d{3} -->", text.strip()):
        return _number(_cues(text))
    return _number(_speaker_lines(text))


def _number(lines: list[dict]) -> list[dict]:
    out: list[dict] = []
    for l in lines:
        prev = out[-1] if out else None
        # Teams splits one sentence over several cues: merge short unfinished fragments by the same speaker
        if prev and prev["speaker"] == l["speaker"] and len(prev["text"]) < 60 and not re.search(r"[.?!]$", prev["text"]):
            prev["text"] += " " + l["text"]
        else:
            out.append(dict(l))
    return [{"idx": i + 1, **l} for i, l in enumerate(out)]


def _cues(text: str) -> list[dict]:
    lines = []
    for block in re.split(r"\n{2,}", text):
        rows = [r for r in block.split("\n") if r.strip()]
        t = next((i for i, r in enumerate(rows) if "-->" in r), None)
        if t is None:
            continue
        ts = re.sub(r"[.,]\d+$", "", rows[t].split("-->")[0].strip())
        body = " ".join(rows[t + 1:]).strip()
        speaker = None
        m = re.match(r"^<v\s+([^>]+)>(.*?)(?:</v>)?$", body, re.S)
        if m:
            speaker, body = m.group(1).strip(), m.group(2)
        else:
            m = re.match(rf"^({_NAME}):\s+(.*)$", body)
            if m:
                speaker, body = m.group(1), m.group(2)
        body = re.sub(r"<[^>]+>", "", body).strip()
        if body:
            lines.append({"speaker": speaker, "ts": ts, "text": body})
    return lines


def _speaker_lines(text: str) -> list[dict]:
    lines, cur_speaker, cur_ts = [], None, None
    for raw in text.split("\n"):
        row = raw.strip()
        if not row or (re.match(r"^#+\s", row) and ":" not in row):
            continue
        m = re.match(rf"^\[?({_TS})\]?\s*[-–]?\s*({_NAME}):\s+(.+)$", row)
        if m:
            lines.append({"ts": m.group(1), "speaker": m.group(2), "text": m.group(3).strip()})
            continue
        clean = re.sub(r"^[-*]\s+", "", row.replace("**", ""))
        m = re.match(rf"^({_NAME})(?:\s*\(({_TS})\))?:\s+(.+)$", clean)
        if m:
            lines.append({"ts": m.group(2), "speaker": m.group(1), "text": m.group(3).strip()})
            continue
        m = re.match(rf"^({_NAME})\s+({_TS})$", row)
        if m:
            cur_speaker, cur_ts = m.group(1), m.group(2)
            continue
        lines.append({"speaker": cur_speaker, "ts": cur_ts, "text": clean})
    return lines


def render_numbered(lines: list[dict]) -> str:
    return "\n".join(f"[L{l['idx']}]" + (f" ({l['ts']})" if l.get("ts") else "") + f" {l.get('speaker') or 'Unknown'}: {l['text']}"
                     for l in lines)
