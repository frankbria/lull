# Segment script contract (v1)

The JSON format a voiced hypnosis/relaxation script travels in between **Lull** and **Hypnosis
Studio**. Hypnosis Studio's render engine (`frankbria/hypnosis-studio`, `engine/`) already consumes
it; this document writes down what that engine actually requires, so Lull can produce scripts the
engine renders without changes (the "siblings on a shared engine" plan, option B in the Nov 30 fit
write-up).

Derived from `engine/render_track.py`, `assemble_track.py`, `timeline.py`, `render_program.py` and
`server.js` at hypnosis-studio commit `72b65b6`, and checked against all 20 catalog scripts in
`engine/scripts/`. Lull's implementation is `apps/api/src/lull_api/segment_script.py`; when the
engine changes, update both.

## Shape

One file is one **track**:

```json
{
  "contract_version": 1,
  "track": "Evening Reset",
  "voice_direction": "warm, low, unhurried, near-monotone, intimate; speed ~0.85",
  "segments": [
    {"id": "S01", "phase": "disclaimer", "pause_after_s": 2.0, "text": "This program is ..."},
    {"id": "S02", "phase": "induction",  "pause_after_s": 3.0, "text": "Take one slow breath in..."}
  ],
  "meta": {"source": "lull", "ending": "emerge"}
}
```

| Field | Required | Engine use |
|---|---|---|
| `segments` | yes | The whole program, in play order. |
| `track` | no (recommended) | Display title (`render_program.py` falls back to a generated one). |
| `voice_direction` | no | Human note for whoever picks voices. The engine never reads it. |
| `contract_version` | no | Ignored by the engine today. Lull always writes `1`. |
| `meta` | no | Ignored by the engine today. Free-form provenance (see below). |

Unknown top-level keys are allowed: the engine reads `track` and `segments` and nothing else.
Unknown keys **inside a segment** are also ignored, but keep segments to the four fields below.

### Segment fields

| Field | Type | Rule | Why |
|---|---|---|---|
| `id` | string | `^[A-Za-z0-9_-]{1,32}$`, unique within the track | Becomes a filename (`{id}.mp3`, `{id}.wav`). The renderer skips an id whose file already exists, so a changed script must render into a fresh directory. |
| `phase` | string | One of the phases below | Picks the voice, the pause rule and the mix curve. |
| `text` | string | 1 to 600 characters, plain spoken text | Sent to TTS verbatim after the engine's tag. |
| `pause_after_s` | number | 0 to 10 | Silence after the segment. **Doubled** in the suggestion phase. |

**No audio tags in `text`.** The engine prepends `[whispering] ` to suggestion segments and
`[soft] ` to every other segment itself. A square-bracket tag inside `text` would be voiced on top
of it, so text must contain no `[` or `]`. Ellipses (`...`) are fine and are the house way to slow
delivery.

## Phases

Phases appear in this order, each as **one contiguous block**:

| # | Phase | Required | Voice | Catalog notes |
|---|---|---|---|---|
| 1 | `disclaimer` | yes, exactly one, first segment | narrator, `[soft]` | 150 to 275 chars, pause 2.0 |
| 2 | `pain_frame` | no | narrator, `[soft]` | names what the listener is working on |
| 3 | `permission` | no | narrator, `[soft]` | "this is your time to..." |
| 4 | `induction` | yes | narrator, `[soft]` | pauses 2.5 to 4 |
| 5 | `deepening` | yes | narrator, `[soft]` | pauses 4 to 5 |
| 6 | `suggestion` | yes | whisper voice, `[whispering]` | short lines (median ~90 chars), pauses 4 to 6 (doubled) |
| 7 | `resurface` | yes | narrator, `[soft]` | last segment's pause is 0 |

Why the order is strict:

- `assemble_track.py` locates each of `induction`, `deepening`, `suggestion` and `resurface` as
  "first segment of the phase to last segment of the phase" and crashes if any is missing.
- Its gain curve holds the voice down through suggestion and brings it back up about 6 dB over the
  first 25 s of resurface. That only makes sense with induction < deepening < suggestion < resurface.
- It starts the first suggestion segment, and the first resurface segment when it directly follows
  suggestion, 2 s early as a crossfade between the two voices. So resurface must follow suggestion.
- A phase split into two blocks would make its "span" cover the phases in between.

## Length budget

The engine projects where the last word lands before buying any audio
(`timeline.estimate_voice_end`):

```
voice_end = 1.5 + Σ duration(seg) + Σ gap(seg) for every segment but the last
duration(seg) = (len(tag) + len(text)) / 12.0        # tag is "[soft] " or "[whispering] "
gap(seg)      = pause_after_s × (2 if suggestion else 1)
```

12 characters per second is a deliberately slow estimate for eleven_v3 at speed 0.85.

Each track renders over a 960 s music pad. The program wants 75 s of music after the last word and
needs at least the 30 s closing fade, so:

| Projected `voice_end` | Result |
|---|---|
| ≤ 885 s | Full 75 s outro. **Aim here.** |
| 885 to 930 s | Renders, with a shortened outro. |
| > 930 s | Render fails before assembly. **Invalid.** |

Catalog reference (projected at 12 chars/s): full tracks (`total_s` 780) run 45 to 52 segments,
4,200 to 6,000 characters, voice_end 714 to 877 s. Integration tracks (track 4, `total_s` 420) run
16 to 17 segments, 2,000 to 3,300 characters, voice_end 276 to 377 s.

## Programs

Hypnosis Studio sells a **program** of four tracks, files `<goal>_tts_segments.json`,
`<goal>_track2_…`, `<goal>_track3_…`, `<goal>_track4_…` (Foundation, Deepening, Mastery,
Integration; `total_s` 780, 780, 780, 420). A program is four files that each satisfy this contract;
nothing in the contract spans tracks.

## Mapping Lull's builder to phases

| Lull component | Phase |
|---|---|
| (generated by Lull code, not the model) | `disclaimer` |
| optional, model-written | `pain_frame`, `permission` |
| `induction` | `induction` |
| `deepener` | `deepening` |
| `body` | `suggestion` |
| `ending` | `resurface` |

`meta.ending` records the listener's ending: `"emerge"` (count-up, eyes open) or `"sleep"`
(`drift_to_sleep`). The HS mix brings the voice **up** in resurface, which suits emerging and works
against a sleep ending. Until the engine reads `meta.ending`, sleep-ending scripts should not be sent
to the HS renderer.

Lull's `meta` also carries `source: "lull"`, `prompt_version`, `hypnosis` and the resolved
components, so a rendered track can be traced to the rules it was written under.

## Out of scope / open items

- **KAP scripts stay in Lull.** Nothing written for a KAP or other psychedelic-assisted context is
  exported in this format to Hypnosis Studio.
- Hypnosis Studio's `server.js` accepts only its five catalog goals; the Personalized tier's
  `custom` goal is not wired to a render path yet. That work is on the Hypnosis Studio side.
- The suggestion phase is the whisper voice by construction. A script that wants the narrator to
  carry the core suggestions has no way to say so in v1.
