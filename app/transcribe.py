"""Speech-to-text for recorded / uploaded meeting audio (Deepgram, with speaker diarization)."""
import httpx

from .config import settings


async def transcribe_audio(data: bytes, content_type: str) -> list[dict]:
    if not settings.deepgram_api_key:
        raise RuntimeError("Audio upload needs DEEPGRAM_API_KEY; upload a transcript file instead")
    async with httpx.AsyncClient(timeout=600) as h:
        r = await h.post("https://api.deepgram.com/v1/listen",
                         params={"model": "nova-3", "diarize": "true", "punctuate": "true", "utterances": "true",
                                 "smart_format": "true", "language": "en"},
                         headers={"Authorization": f"Token {settings.deepgram_api_key}", "Content-Type": content_type or "audio/wav"},
                         content=data)
    if r.status_code >= 400:
        raise RuntimeError(f"Deepgram {r.status_code}: {r.text[:300]}")
    segs = []
    for u in r.json().get("results", {}).get("utterances", []):
        s = int(u.get("start", 0))
        segs.append({"speaker": f"Speaker {u.get('speaker', 0) + 1}", "ts": f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}",
                     "text": u.get("transcript", "")})
    return segs
