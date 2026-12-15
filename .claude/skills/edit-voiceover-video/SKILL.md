---
name: edit-voiceover-video
description: Edit a TikTok from the user's narration, script and clip folder with the voiceover editor in voiceover/. Use when the user hands over a new video project (narration + script + clips), asks to re-edit one, or gives reference videos to build a style.
---

# Editing a voiceover video

The tool is `voiceover/` (Python package `voedit`, run from that folder). Read
`voiceover/README.md` for the project layout and the plan.json fields.

## Setup (fresh container)
`pip install -r voiceover/requirements.txt`; ffmpeg must be on PATH. The first transcription
downloads the Whisper model.

## Building a style from reference videos
1. `python -m voedit style NAME <refs or folder>`.
2. Look at every contact sheet in `voiceover/styles/NAME/` with the Read tool. Fix what the
   numbers missed in `styles/NAME.json`:
   - layout: band or full, and the background
   - corner radius and border
   - transition mix
   - callout colour
   - grade
3. Tell the user what you measured and what you changed by eye.

## Editing a project
1. Check the inputs: a narration file, `script.txt` (exactly what was read), `clips/`. Real-life
   clips go in `clips/irl/` or should have "irl" in the name.
2. `python -m voedit prep PROJECT --style main` (`main` is the user's house style). For a
   Drive folder link, download it with `gdown --folder URL -O <new empty dir>`, after
   `pip install gdown`. If the script match is under ~85%, tell the user
   which lines differ before going on.
3. Review the automatic edit like an editor. Don't ship it unreviewed:
   - Read `work/plan.txt`, `work/storyboard.jpg` and the clip sheets in `work/sheets/`.
   - For each sentence, check that the clip shows what is being said. Swap `clip` and `src_in`
     in `work/plan.json` where it doesn't.
   - Analysis lines ("look at", "notice", "watch the ...") on gameplay: set `focus` and `zoom`
     on the region discussed, and add `marks` (circle, arrow, box or spotlight) placed on the
     thing named. Get coordinates from the clip sheet frames.
   - Use `speed` 0.5 for "watch this" moments and `speed` 0 to freeze on a key frame.
   - Gameplay shots default to `"focus": "auto"`: one still placement on the action per shot.
     Every shot keeps the same zoom level. The user wants zoom changed only when the script
     (`*emphasis*`), the plan, or a style setting asks for it, and no drifting camera. Don't add
     pans, push-ins or zoom changes on your own. Replace it
     with a fixed `[x, y]` plus `zoom` only when a line points at something specific.
   - Check `texts` (titles from `{...}` in the script) for timing and wording.
   - Keep callouts clear of the TikTok UI: the right edge (~12%) and the bottom (~20%) of the
     frame.
4. `python -m voedit storyboard PROJECT` and look again. Then `render PROJECT --preview`, grab
   frames at the cuts with ffmpeg and check them.
5. `python -m voedit render PROJECT` for the final `out/PROJECT.mp4` (1080x1920, 30 fps, -14 LUFS).
   The user adds captions in TikTok, so don't burn in text.

Media files never go into git. Projects live outside the repository, or under
`voiceover/projects/`, which is gitignored.
