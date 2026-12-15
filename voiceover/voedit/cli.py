"""Command line: voedit style | prep | render | make | storyboard | new."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import clips as clips_mod
from . import plan as plan_mod
from . import render as render_mod
from . import style as style_mod
from . import transcribe as tr_mod


def log(msg: str) -> None:
    print(msg, flush=True)


def project_style(project: Path, name: str | None) -> dict:
    """--style wins; otherwise the style recorded in the plan; otherwise default."""
    if name:
        return style_mod.load_style(name)
    plan = project / "work" / "plan.json"
    if plan.exists():
        return style_mod.load_style(json.loads(plan.read_text()).get("style"))
    return style_mod.load_style(None)


def cmd_new(a):
    p = Path(a.project)
    (p / "clips").mkdir(parents=True, exist_ok=True)
    (p / "music").mkdir(exist_ok=True)
    script = p / "script.txt"
    if not script.exists():
        script.write_text("# Paste the script you read here. One sentence or more per line.\n"
                          "# Optional: [clip name] hints, *emphasis* for punch-in zooms.\n")
    log(f"Project ready: {p}\n  put narration.* , script.txt, clips/ (and optionally music/) there.")


def cmd_style(a):
    refs = [Path(r) for r in a.refs]
    files = []
    for r in refs:
        files += sorted(x for x in r.iterdir() if x.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv"}) \
            if r.is_dir() else [r]
    out_dir = style_mod.STYLES_DIR / a.name
    analyses = []
    for f in files:
        log(f"analysing {f.name} ...")
        res = style_mod.analyse_reference(f, out_dir, log)
        log(f"  {res['shots']} shots, median {res['shot_median']}s, push {res['push_share']:.0%}, "
            f"layout {res['layout']}")
        analyses.append(res)
    st = style_mod.build_style(a.name, analyses)
    path = style_mod.STYLES_DIR / f"{a.name}.json"
    path.write_text(json.dumps(st, indent=2))
    log(f"style written: {path}\ncontact sheets: {out_dir}")


def cmd_prep(a):
    project = Path(a.project)
    style = style_mod.load_style(a.style)
    log(f"[1/3] narration ({project.name})")
    transcript = tr_mod.transcribe_project(project, style, force=a.force, model_size=a.model, log=log)
    log("[2/3] clips")
    catalog = clips_mod.catalog_project(project, force=a.force, log=log)
    plan_path = project / "work" / "plan.json"
    if plan_path.exists() and not a.replan:
        log("[3/3] plan.json exists, keeping it (use --replan to rebuild)")
    else:
        log("[3/3] planning shots")
        plan = plan_mod.build_plan(transcript, catalog, style, seed=a.seed)
        plan["style"] = a.style or "default"
        plan_path.write_text(json.dumps(plan, indent=1))
        (project / "work" / "plan.txt").write_text(plan_mod.plan_text(plan) + "\n")
        log(plan_mod.plan_text(plan))
    sb = render_mod.storyboard(project, style)
    log(f"storyboard: {sb}")


def cmd_render(a):
    project = Path(a.project)
    style = project_style(project, a.style)
    t0 = time.time()
    out = render_mod.render(project, style, preview=a.preview, out=Path(a.out) if a.out else None, log=log)
    log(f"done in {time.time() - t0:.0f}s: {out}")


def cmd_storyboard(a):
    project = Path(a.project)
    log(str(render_mod.storyboard(project, project_style(project, a.style))))


def cmd_make(a):
    cmd_prep(a)
    cmd_render(a)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="voedit", description="Voiceover-driven TikTok editor")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("new", help="create an empty project folder")
    s.add_argument("project")
    s.set_defaults(func=cmd_new)

    s = sub.add_parser("style", help="build a style preset from reference videos")
    s.add_argument("name")
    s.add_argument("refs", nargs="+", help="reference videos or a folder of them")
    s.set_defaults(func=cmd_style)

    def common(p, prep=True):
        p.add_argument("project")
        p.add_argument("--style", help="style name in styles/ or a path to a style json")
        if prep:
            p.add_argument("--force", action="store_true", help="redo transcription and clip analysis")
            p.add_argument("--replan", action="store_true", help="rebuild plan.json even if it exists")
            p.add_argument("--model", default="small.en", help="whisper model (small.en, medium.en ...)")
            p.add_argument("--seed", type=int, default=7, help="change for a different automatic edit")

    s = sub.add_parser("prep", help="transcribe, catalog clips, plan shots, storyboard")
    common(s)
    s.set_defaults(func=cmd_prep)

    s = sub.add_parser("render", help="render plan.json to out/<project>.mp4")
    common(s, prep=False)
    s.add_argument("--preview", action="store_true", help="half resolution, fast")
    s.add_argument("--out")
    s.set_defaults(func=cmd_render)

    s = sub.add_parser("storyboard", help="contact sheet of the planned shots")
    common(s, prep=False)
    s.set_defaults(func=cmd_storyboard)

    s = sub.add_parser("make", help="prep + render")
    common(s)
    s.add_argument("--preview", action="store_true")
    s.add_argument("--out")
    s.set_defaults(func=cmd_make)

    a = ap.parse_args(argv)
    try:
        a.func(a)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
