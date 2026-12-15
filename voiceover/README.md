# Voiceover editor: automatic TikTok edits from a narration

Give it your narration recording, the script, and a folder of clips with descriptive names.
It writes a 1080×1920 MP4 where the cuts follow your voice. Add captions in TikTok
afterwards.

## What it does

1. **Narration**: transcribes your recording with word timestamps (Whisper, on CPU) and
   aligns it to `script.txt`. Long pauses and breaths are shortened to the style's
   `max_pause`, so the voiceover comes out tight.
2. **Clips**: catalogues every clip. For each one it records the name keywords, kind
   (gameplay or real life), length, how much motion happens over time, and colour. It also
   makes a contact sheet of thumbnails.
3. **Plan**: matches each sentence to clips by the words in the sentence and the clip
   names, plus any `[hints]` in the script. It then splits sentences into shots at the
   style's pace, always cutting on a word. It picks the most active stretch of each clip,
   adds slow push-ins, punch-in zooms on `*emphasised*` words, and transitions. The result
   is `work/plan.json`, which can be edited by hand.
4. **Render**: frames the shots. Every gameplay shot uses the same zoom level (the style's
   `layout.gameplay.zoom`; 1 is a full-height vertical crop). The crop's position is chosen
   once per shot, where the clip has the most action (colourful, moving pixels), and it
   doesn't move during the shot. Zoom only changes where something asks for it: an
   `*emphasised*` word, a zoom keyframe in the plan, or a style setting (`push_prob`,
   `split_zoom`). A band layout (`mode: band`: gameplay in a rounded strip over a blurred
   copy of itself) is also available.

   Real-life clips fill the screen.

   It applies the zooms, callouts (circle, arrow, box, spotlight) and transitions (cut,
   flash, whip, pop, fade). Each clip's colour is matched toward the style's look, and then
   a final grade is applied (contrast, saturation, vignette, sharpening, an optional LUT).
5. **Audio**: mixes the trimmed narration, quiet clip sound under each shot, and music from
   `music/` that dips while you talk. The mix is normalised to -14 LUFS, which suits TikTok.

## Project folder

```
my-video/
  narration.m4a        your reading (any audio or video file; "narration.*" is preferred)
  script.txt           the script you read
  clips/               your clips; descriptive names drive the matching
    boss-fight-dodge.mp4
    minimap-left-route.mp4
    irl/coffee-desk.mp4    a folder named irl/ marks real-life clips (vertical clips are too)
    controller.jpg         stills work too (slow push-in)
  music/               optional: one music file
  work/                generated: transcript, catalog, plan.json, storyboard.jpg, sheets/
  out/                 generated: my-video.mp4
```

### Script conventions (all optional)

```
# comment lines are ignored
[minimap] Look at the minimap route before the fight even starts.
I learned this the hard way. [irl coffee]
That timing is *everything*.
```

- `[words]` is a clip hint for its sentence. A hint on its own line applies to the next
  sentence, and one at the end of a line applies to the sentence before it. `[irl]` or
  `[gameplay]` asks for a kind of clip, and the exact clip file name forces that clip.
- `*word*` puts a punch-in zoom on that word.
- `{#1 Ease of use}` shows an on-screen title (bold condensed, outlined) at the start of its
  sentence, for up to 3 s. A title on the first sentence is the hook and comes out yellow.

## Commands

```bash
pip install -r requirements.txt          # plus ffmpeg on PATH
python -m voedit new my-video            # empty project skeleton
python -m voedit style mystyle refs/     # build styles/mystyle.json from reference TikToks
python -m voedit prep my-video --style mystyle      # transcribe, catalog, plan, storyboard
python -m voedit render my-video --preview          # fast half-resolution check
python -m voedit render my-video                    # final: out/my-video.mp4
python -m voedit make my-video --style mystyle      # prep + render in one go
```

`prep` keeps an existing `plan.json`, so hand edits survive. Use `--replan` to rebuild it,
`--seed N` for a different automatic edit, and `--force` to redo transcription and clip
analysis.

## Styles

`python -m voedit style NAME refs...` measures each reference video:

- shot lengths (cut detection)
- push-in and punch-in zooms (feature tracking)
- flashes
- whether gameplay sits in a band, plus its height, position and background
- colour (saturation, contrast, brightness, vignette)
- speech pace and pause length (Whisper)

It writes `styles/NAME.json` and a contact sheet per reference in `styles/NAME/`.
Everything it measured is kept under `measured`. Values the measurement can't capture
(callout colour, corner radius, border, transition mix) can be edited by hand.
`styles/default.json` documents every field. `styles/main.json` is the house style, built
from four Street Fighter teaching TikToks and tuned by eye.

The title font is Anton (SIL Open Font License, `fonts/OFL.txt`).

## plan.json shot fields

| field | meaning |
|---|---|
| `start`, `end` | timeline seconds (shots always tile the timeline) |
| `clip` | clip id (file name without extension) |
| `src_in` | where in the clip the shot starts (seconds) |
| `speed` | 1 = normal, 0.5 = slow motion, 0 = freeze frame at `src_in` |
| `layout` | `band` (gameplay strip over blur) or `full` |
| `focus` | `"auto"`: placed on the action once per shot; `[x, y]` in 0–1 clip coordinates, or keyframes `[[t, x, y], ...]` to pan |
| `zoom` | keyframes `[[t, zoom], ...]` relative to the shot start, multiplying the style's gameplay zoom; 1 = the house zoom |
| `transition` | how this shot comes in: `cut`, `flash`, `whip`, `pop`, `fade` |
| `marks` | callouts in 0–1 clip coordinates, `at`/`until` in shot seconds: `{"type":"circle","x":..,"y":..,"r":..}`, `{"type":"arrow","from":[x,y],"to":[x,y]}`, `{"type":"box","x","y","w","h"}`, `{"type":"spotlight","x","y","r","dim":0.6}` |
| `clip_volume_db` | game or clip sound under the voice (`-60` mutes it) |

Titles live in the plan's top-level `texts` list: `{"text", "start", "end", "kind": "hook"|"title", "y"}`
in timeline seconds.

Use `python -m voedit storyboard my-video` to regenerate `work/storyboard.jpg` after edits.

## Speed

On 4 CPU cores a final render runs at about 20 frames per second (a 60 s video takes about
90 s), and a preview at about 85 frames per second. Transcription of a minute of narration
with `small.en` takes well under a minute.
