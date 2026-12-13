from datetime import date

from app.dates import resolve_due
from app.transcript import parse_transcript


def test_teams_vtt_merges_split_cues_and_keeps_speakers():
    vtt = ("WEBVTT\n\n00:00:04.500 --> 00:00:08.000\n<v Sam Lee>Anyway, the export thing is done,</v>\n\n"
           "00:00:08.000 --> 00:00:11.000\n<v Sam Lee>it got merged on Friday.</v>\n\n"
           "00:00:11.500 --> 00:00:16.000\n<v Alex Kim>I picked it up.</v>\n")
    lines = parse_transcript(vtt)
    assert [l["speaker"] for l in lines] == ["Sam Lee", "Alex Kim"]
    assert lines[0]["text"] == "Anyway, the export thing is done, it got merged on Friday."
    assert lines[0]["ts"] == "00:00:04"
    assert [l["idx"] for l in lines] == [1, 2]


def test_speaker_colon_and_markdown_exports():
    txt = "# Weekly sync\n**Priya Shah:** Let's start.\n- Sam: The login API is done.\n[00:01:02] Alex Kim: Password reset too."
    lines = parse_transcript(txt)
    assert [(l["speaker"], l["text"]) for l in lines] == [
        ("Priya Shah", "Let's start."), ("Sam", "The login API is done."), ("Alex Kim", "Password reset too.")]
    assert lines[2]["ts"] == "00:01:02"


def test_header_style_export():
    txt = "Priya Shah  0:03\nLet's begin.\nSam Lee  0:10\nLogin is done."
    lines = parse_transcript(txt)
    assert [(l["speaker"], l["text"]) for l in lines] == [("Priya Shah", "Let's begin."), ("Sam Lee", "Login is done.")]


def test_relative_deadlines_resolve_from_meeting_date():
    wed = date(2026, 12, 9)
    assert resolve_due("by Friday", wed) == date(2026, 12, 11)
    assert resolve_due("next Friday", wed) == date(2026, 12, 18)
    assert resolve_due("end of next week", wed) == date(2026, 12, 18)
    assert resolve_due("tomorrow", wed) == date(2026, 12, 10)
    assert resolve_due("in two weeks", wed) == date(2026, 12, 23)
    assert resolve_due("by Thursday", date(2026, 12, 16)) == date(2026, 12, 17)
    assert resolve_due("sometime soon", wed) is None
    assert resolve_due("at some point", wed) is None
