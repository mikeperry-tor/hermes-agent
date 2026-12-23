"""Unit tests for SentenceChunker fenced code block handling (no numpy dependency)."""

import speech.synthesis.streaming as ts
from speech.synthesis.text_normalize import _strip_markdown_for_tts


def test_fenced_code_blocks_stay_intact_across_deltas_and_trailing_prose_survives():
    c = ts.SentenceChunker()
    emitted = []
    emitted.extend(c.feed("Here is the example.\n\n```python\n# First sentence inside code.\n\n"))
    assert c.has_open_block() is True
    emitted.extend(c.feed("print(42)\n```\n\nThe result is forty two."))
    assert c.has_open_block() is False
    emitted.extend(c.flush())

    spoken = " ".join(s for chunk in emitted if (s := _strip_markdown_for_tts(chunk).strip()))
    assert "print" not in spoken
    assert "First sentence inside code" not in spoken
    assert spoken == "Here is the example. The result is forty two."


def test_unclosed_fenced_code_block_is_dropped_on_flush():
    c = ts.SentenceChunker()
    emitted = c.feed("Here is a complete opening sentence.\n```python\n# Comment.\nprint(42)")
    assert c.has_open_block() is True
    emitted.extend(c.flush())
    assert emitted == ["Here is a complete opening sentence.\n"]


def test_commonmark_fences_midline_nested_and_tilde():
    cases = [
        'Here is the parser.\n\n```python\nmarker = "```"\nprint("Hello world.")\n```\n\nThe result is forty two.',
        'Here is the parser.\n\n````markdown\n```python\nprint("Hello world.")\n```\n````\n\nThe result is forty two.',
        'Here is the parser.\n\n~~~python\n# Inside tilde.\n\nprint("Hello world.")\n~~~\n\nThe result is forty two.',
    ]
    for raw in cases:
        c = ts.SentenceChunker()
        mid = len(raw) // 2
        emitted = [*c.feed(raw[:mid]), *c.feed(raw[mid:]), *c.flush()]
        spoken = " ".join(s for chunk in emitted if (s := _strip_markdown_for_tts(chunk).strip()))
        assert spoken == "Here is the parser. The result is forty two."


def test_partial_opening_fence_holds_has_open_block_across_deltas():
    c = ts.SentenceChunker()
    c.feed("Here is the code:\n``")
    assert c.has_open_block() is True
    emitted = c.feed("`python\n# First sentence.\nprint(42)\n```\n\nThe result is forty two.")
    assert c.has_open_block() is False
    emitted.extend(c.flush())

    spoken = " ".join(s for chunk in emitted if (s := _strip_markdown_for_tts(chunk).strip()))
    assert "print" not in spoken
    assert "The result is forty two." in spoken


def test_preceding_code_block_does_not_inflate_min_len():
    c = ts.SentenceChunker(min_len=20)
    assert c.feed("```python\n# over twenty chars of code\n```\ne.g. it continues") == []


def test_has_open_block_tracks_think_tags_and_fences():
    c = ts.SentenceChunker()
    assert c.has_open_block() is False
    c.feed("<think>hidden")
    assert c.has_open_block() is True
    c.feed("</think>")
    assert c.has_open_block() is False
