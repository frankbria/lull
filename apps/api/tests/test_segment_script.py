"""Segment script contract (docs/segment-script-contract.md): the validator, the length projection,
the builder, and both script sources' segment output. DB-free; the Claude call runs offline through
an injected transport, as in test_claude_source.py."""

import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest

from lull_api import segment_script as ss
from lull_api.moderation import moderate
from lull_api.scripts import (
    SEGMENT_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    ClaudeScriptSource,
    ScriptSourceError,
    StubScriptSource,
    TrackSpec,
    resolve_components,
)

# A real Hypnosis Studio catalog script (frankbria/hypnosis-studio @ 72b65b6,
# engine/scripts/polymath_track4_tts_segments.json): the contract must accept what the engine renders.
HS_SCRIPT = json.loads((Path(__file__).parent / "fixtures" / "hs_polymath_track4.json").read_text())


def _model_segments(n_suggestions: int = 3) -> list[dict]:
    return (
        [
            {"phase": "permission", "text": "This is your time to rest.", "pause_after_s": 2},
            {"phase": "induction", "text": "Breathe in... and let it go.", "pause_after_s": 3},
            {"phase": "deepening", "text": "Ten... nine... deeper now.", "pause_after_s": 4.5},
        ]
        + [
            {"phase": "suggestion", "text": f"Calm idea {i}...", "pause_after_s": 5}
            for i in range(n_suggestions)
        ]
        + [{"phase": "resurface", "text": "One... two... eyes open.", "pause_after_s": 2}]
    )


def _built(**kw) -> dict:
    return ss.build_script("Evening Reset", _model_segments(), hypnosis=True, **kw)


# --- validator -----------------------------------------------------------------------------------


def test_hypnosis_studio_catalog_script_is_valid():
    assert ss.validate(HS_SCRIPT) == []


def test_projection_matches_engine_on_catalog_script():
    # Engine (timeline.estimate_voice_end at 12 chars/s) projects 341.5 s for this file.
    assert ss.estimate_voice_end(HS_SCRIPT["segments"]) == pytest.approx(341.5, abs=1e-9)


def test_projection_doubles_suggestion_pauses_and_skips_last_pause():
    segs = [
        {"phase": "induction", "text": "x" * 5, "pause_after_s": 3},  # 12 chars with "[soft] "
        {"phase": "suggestion", "text": "y" * 11, "pause_after_s": 4},  # 24 chars with whisper tag
        {"phase": "resurface", "text": "z" * 5, "pause_after_s": 9},  # trailing pause ignored
    ]
    assert ss.estimate_voice_end(segs) == pytest.approx(1.5 + 1 + 3 + 2 + 8 + 1)


def test_extra_top_level_keys_are_allowed():
    script = dict(HS_SCRIPT, contract_version=1, meta={"source": "x"})
    assert ss.validate(script) == []


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (lambda s: s["segments"].pop(0), "first segment must be the disclaimer"),
        (lambda s: s["segments"].insert(3, dict(s["segments"][0], id="D2")), "exactly one"),
        (
            lambda s: s["segments"].__setitem__(
                slice(None), [x for x in s["segments"] if x["phase"] != "deepening"]
            ),
            "missing required phase 'deepening'",
        ),
        (lambda s: s["segments"][1].__setitem__("id", "D1"), "duplicate id"),
        (lambda s: s["segments"][1].__setitem__("id", "bad id/../x"), "id must match"),
        (lambda s: s["segments"][1].__setitem__("phase", "outro"), "unknown phase"),
        (lambda s: s["segments"][1].__setitem__("phase", []), "unknown phase"),
        (lambda s: s["segments"][1].__setitem__("phase", {"a": 1}), "unknown phase"),
        (lambda s: s["segments"][-1].__setitem__("phase", "induction"), "out of order"),
        (lambda s: s["segments"][2].__setitem__("text", "[soft] hello"), "square-bracket"),
        (lambda s: s["segments"][2].__setitem__("text", "   "), "non-empty string"),
        (lambda s: s["segments"][2].__setitem__("text", "a" * 601), "max 600"),
        (lambda s: s["segments"][2].__setitem__("pause_after_s", 11), "pause_after_s"),
        (lambda s: s["segments"][2].__setitem__("pause_after_s", -1), "pause_after_s"),
        (lambda s: s["segments"][2].__setitem__("pause_after_s", True), "pause_after_s"),
        (lambda s: s["segments"][2].__setitem__("pause_after_s", "3"), "pause_after_s"),
        (lambda s: s.__setitem__("segments", []), "non-empty list"),
        (lambda s: s.__setitem__("track", 7), "track must be a string"),
    ],
)
def test_validator_rejects_contract_breaks(mutate, expected):
    script = copy.deepcopy(HS_SCRIPT)
    mutate(script)
    errors = ss.validate(script)
    assert any(expected in e for e in errors), errors


def test_assert_valid_rejects_unhashable_phase_with_contract_error():
    script = copy.deepcopy(HS_SCRIPT)
    script["segments"][1]["phase"] = []
    with pytest.raises(ss.SegmentScriptError):
        ss.assert_valid(script)


def test_split_phase_block_is_out_of_order():
    script = copy.deepcopy(HS_SCRIPT)
    segs = script["segments"]
    first_deep = next(i for i, s in enumerate(segs) if s["phase"] == "deepening")
    segs.insert(first_deep + 1, dict(segs[1], id="Z9", phase="induction"))
    assert any("out of order" in e for e in ss.validate(script))


def test_length_gate_uses_the_projection():
    long_suggestions = [
        {"phase": "suggestion", "text": "s" * 400, "pause_after_s": 6} for _ in range(30)
    ]
    script = copy.deepcopy(HS_SCRIPT)
    segs = script["segments"]
    cut = next(i for i, s in enumerate(segs) if s["phase"] == "suggestion")
    segs[cut:cut] = [dict(s, id=f"L{i}") for i, s in enumerate(long_suggestions)]
    assert ss.estimate_voice_end(segs) > ss.MAX_VOICE_END_S
    assert any("projected voice end" in e for e in ss.validate(script))
    assert ss.validate(script, max_voice_end_s=None) == []


def test_non_object_script():
    assert ss.validate([1, 2]) == ["script must be a JSON object"]


# --- builder -------------------------------------------------------------------------------------


def test_build_prepends_disclaimer_numbers_ids_and_zeroes_last_pause():
    script = _built()
    segs = script["segments"]
    assert script["contract_version"] == 1
    assert script["track"] == "Evening Reset"
    assert segs[0]["phase"] == "disclaimer"
    assert segs[0]["text"] == ss.disclaimer_text(True)
    assert [s["id"] for s in segs] == [f"S{n:02d}" for n in range(1, len(segs) + 1)]
    assert segs[-1]["pause_after_s"] == 0.0
    assert list(segs[1]) == ["id", "phase", "pause_after_s", "text"]
    assert ss.validate(script) == []


def test_build_strips_bracket_tags_from_model_text():
    segs = _model_segments()
    segs[1]["text"] = "[soft] Breathe in...  [pause] and let it go."
    script = ss.build_script("[calm] Rest", segs, hypnosis=True)
    assert script["segments"][2]["text"] == "Breathe in... and let it go."
    assert script["track"] == "Rest"


def test_build_rejects_model_written_disclaimer():
    segs = [{"phase": "disclaimer", "text": "Anything goes.", "pause_after_s": 1}]
    segs += _model_segments()
    with pytest.raises(ss.SegmentScriptError) as exc:
        ss.build_script("t", segs, hypnosis=True)
    assert any("exactly one" in e for e in exc.value.errors)


def test_build_rejects_missing_phase():
    segs = [s for s in _model_segments() if s["phase"] != "suggestion"]
    with pytest.raises(ss.SegmentScriptError):
        ss.build_script("t", segs, hypnosis=True)


def test_meditation_disclaimer_and_plain_text():
    script = ss.build_script("t", _model_segments(1), hypnosis=False)
    assert script["segments"][0]["text"] == ss.disclaimer_text(False)
    assert "hypnotic" not in script["segments"][0]["text"]
    text = ss.plain_text(script)
    assert text.startswith(ss.disclaimer_text(False))
    assert "Calm idea 0..." in text


@pytest.mark.parametrize("hypnosis", [True, False])
def test_disclaimers_pass_moderation(hypnosis):
    moderate(ss.disclaimer_text(hypnosis))


def test_ending_kind():
    assert ss.ending_kind("drift_to_sleep") == "sleep"
    assert ss.ending_kind("gentle_emergence") == "emerge"


# --- script sources ------------------------------------------------------------------------------


def _segments_with(source, spec, length="full") -> dict:
    return asyncio.run(source.generate_segments(spec, resolve_components(spec), length=length))


@pytest.mark.parametrize("ending", ["gentle_emergence", "drift_to_sleep"])
def test_stub_segments_are_valid_and_moderated_clean(ending):
    spec = TrackSpec(ending=ending)
    script = _segments_with(StubScriptSource(), spec)
    assert ss.validate(script) == []
    moderate(ss.plain_text(script))
    assert script["meta"]["source"] == "lull"
    assert script["meta"]["ending"] == ss.ending_kind(ending)
    assert script["meta"]["components"]["ending"] == ending


def test_unknown_length_is_rejected():
    with pytest.raises(ValueError):
        _segments_with(StubScriptSource(), TrackSpec(), length="epic")


def _claude_with(handler) -> ClaudeScriptSource:
    return ClaudeScriptSource(
        api_key="test-key", model="claude-opus-4-8", transport=httpx.MockTransport(handler)
    )


def _reply(body: dict, stop_reason: str = "end_turn") -> httpx.Response:
    return httpx.Response(
        200,
        json={"stop_reason": stop_reason, "content": [{"type": "text", "text": json.dumps(body)}]},
    )


def test_claude_requests_structured_output_and_builds_contract_script():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _reply({"title": "Quiet Harbor", "segments": _model_segments()})

    spec = TrackSpec(theme="a quiet harbor at dusk", ending="drift_to_sleep")
    script = _segments_with(_claude_with(handler), spec, length="integration")

    body = seen["body"]
    assert body["system"] == SEGMENT_SYSTEM_PROMPT
    # Same safety rules as the plain-text prompt; only the output instructions differ.
    assert SEGMENT_SYSTEM_PROMPT.startswith(SYSTEM_PROMPT.rsplit("\n\n", 1)[0])
    fmt = body["output_config"]["format"]
    assert fmt["type"] == "json_schema"
    item = fmt["schema"]["properties"]["segments"]["items"]
    assert item["properties"]["phase"]["enum"] == list(ss.MODEL_PHASES)
    assert "disclaimer" not in item["properties"]["phase"]["enum"]
    assert "tool_choice" not in body  # forced tool use is rejected by current models
    user = body["messages"][0]["content"]
    assert "<theme>a quiet harbor at dusk</theme>" in user
    assert "2,000 to 3,200 characters" in user

    assert ss.validate(script) == []
    assert script["track"] == "Quiet Harbor"
    assert script["segments"][0]["phase"] == "disclaimer"
    assert script["meta"]["ending"] == "sleep"
    assert script["meta"]["length"] == "integration"


@pytest.mark.parametrize(
    "text",
    [
        "not json at all",
        json.dumps(["a", "list"]),
        json.dumps({"title": "t"}),
        json.dumps({"title": "t", "segments": [{"phase": "induction", "text": "x"}]}),
        json.dumps({"title": "t", "segments": _model_segments()[:2]}),  # missing phases
    ],
)
def test_claude_wrong_format_is_retryable_502(text):
    def handler(request):
        return httpx.Response(
            200, json={"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}
        )

    with pytest.raises(ScriptSourceError) as exc:
        _segments_with(_claude_with(handler), TrackSpec())
    assert exc.value.status_code == 502
    assert exc.value.retryable is True


def test_claude_segments_keep_refusal_and_truncation_handling():
    for stop, status, retryable in (("refusal", 422, False), ("max_tokens", 502, True)):

        def handler(request, stop=stop):
            return _reply({"title": "t", "segments": _model_segments()}, stop_reason=stop)

        with pytest.raises(ScriptSourceError) as exc:
            _segments_with(_claude_with(handler), TrackSpec())
        assert (exc.value.status_code, exc.value.retryable) == (status, retryable)


def test_claude_segments_map_http_errors():
    with pytest.raises(ScriptSourceError) as exc:
        _segments_with(_claude_with(lambda r: httpx.Response(429)), TrackSpec())
    assert exc.value.retryable is True
