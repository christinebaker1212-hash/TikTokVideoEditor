"""Parse script.txt into beats (sentences) with clip hints and emphasis marks.

Script conventions (all optional):
    # comment lines are ignored
    [boss fight]          a clip hint for the sentence it sits in
    [irl coffee] or [clip: coffee]   same thing
    *word*                emphasis: a punch-in zoom lands on this word
    {#1 Ease of use}      on-screen title for the sentence it sits in
Each line is split into sentences; each sentence is a beat.
"""

from __future__ import annotations

import re
import unicodedata

HINT_RE = re.compile(r"\[([^\]]+)\]")
TITLE_RE = re.compile(r"\{([^}]+)\}")
SENT_RE = re.compile(r"(?<=[.!?…])[\"')\]]*\s+")
WORD_STRIP = re.compile(r"[^a-z0-9]+")

STOPWORDS = set("""
a an the and or but if then so of to in on at by for with from as is are was were be been being
this that these those it its it's i me my we our you your he she they them their his her
do does did not no yes just very really can could would should will shall may might must
have has had there here what which who whom when where why how all any some more most such
than too also into out up down over under again once about like get got go going gonna
""".split())


def norm_word(w: str) -> str:
    w = unicodedata.normalize("NFKD", w).encode("ascii", "ignore").decode().lower()
    return WORD_STRIP.sub("", w)


def stem(w: str) -> str:
    """Very small stemmer, enough to match 'fights'/'fighting' to 'fight'."""
    for suf in ("ings", "ing", "ers", "er", "ies", "ied", "es", "ed", "s", "ly"):
        if suf == "s" and w.endswith(("ss", "us", "is")):
            continue
        if len(w) > len(suf) + 2 and w.endswith(suf):
            base = w[: -len(suf)]
            if suf in ("ies", "ied"):
                base += "y"
            if len(base) > 3 and base[-1] == base[-2]:
                base = base[:-1]
            return base
    return w


def keywords(text: str) -> list[str]:
    toks = re.split(r"[\s_\-./,;:!?()\[\]\"']+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text))
    out = []
    for t in toks:
        n = norm_word(t)
        if n and n not in STOPWORDS and not n.isdigit():
            out.append(stem(n))
    return out


def parse_script(text: str) -> list[dict]:
    beats: list[dict] = []
    line_hints: list[str] = []  # hints waiting for the next sentence
    line_titles: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        beats_before_line = len(beats)
        for sent in SENT_RE.split(line):
            sent = sent.strip()
            if not sent:
                continue
            hints = [h.split(":", 1)[-1].strip() for h in HINT_RE.findall(sent)]
            titles = [t.strip() for t in TITLE_RE.findall(sent) if t.strip()]
            spoken = TITLE_RE.sub(" ", HINT_RE.sub(" ", sent))
            words, emph = [], []
            in_emph = False
            for raw in spoken.split():
                core = raw.strip("\"'.,!?;:()")
                opens, closes = core.startswith("*"), core.endswith("*") and len(core) > 1
                is_emph = in_emph or opens
                if opens and not closes:
                    in_emph = True
                elif closes:
                    in_emph = False
                display = raw.replace("*", "")
                n = norm_word(display)
                if not n:
                    continue
                if is_emph:
                    emph.append(len(words))
                words.append({"text": display, "norm": n})
            if not words:
                if len(beats) > beats_before_line:
                    # trailing hint: belongs to the sentence before it on this line
                    beats[-1]["hints"].extend(hints)
                    beats[-1]["titles"].extend(titles)
                else:
                    # a hint on its own line applies to the next sentence
                    line_hints.extend(hints)
                    line_titles.extend(titles)
                continue
            beats.append({
                "index": len(beats),
                "text": " ".join(w["text"] for w in words),
                "words": words,
                "emphasis": emph,
                "hints": line_hints + hints,
                "titles": line_titles + titles,
            })
            line_hints, line_titles = [], []
    return beats
