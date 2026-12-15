"""Генерация «TikTok-стиля» субтитров в ASS: 1–3 слова, текущее слово подсвечено и увеличено."""
from __future__ import annotations

from pathlib import Path

Word = tuple[float, float, str]

HIGHLIGHT = "&H0000E5FF&"   # жёлто-оранжевый (BGR)
WHITE = "&H00FFFFFF&"


def _ts(t: float) -> str:
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _clean(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def group_words(words: list[Word], max_words: int = 3, max_chars: int = 16, max_gap: float = 0.7) -> list[list[Word]]:
    groups: list[list[Word]] = []
    cur: list[Word] = []
    for w in words:
        text = _clean(w[2])
        if not text:
            continue
        w = (w[0], w[1], text)
        if cur:
            chars = sum(len(x[2]) + 1 for x in cur) + len(text)
            gap = w[0] - cur[-1][1]
            ends_sentence = cur[-1][2][-1:] in ".!?…"
            if len(cur) >= max_words or chars > max_chars or gap > max_gap or ends_sentence:
                groups.append(cur)
                cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    return groups


def build_ass(words: list[Word], path: Path, *, clip_duration: float, y_pos: int, font: str = "DejaVu Sans",
              font_size: int = 62, width: int = 720, height: int = 1280) -> int:
    """Пишет ASS-файл. Возвращает количество событий (0 — нечего показывать)."""
    words = [(max(0.0, s), min(clip_duration, max(e, s + 0.05)), t) for s, e, t in words if s < clip_duration]
    groups = group_words(words)
    events: list[str] = []
    for gi, group in enumerate(groups):
        group_end = group[-1][1]
        next_start = groups[gi + 1][0][0] if gi + 1 < len(groups) else clip_duration
        # держим группу на экране до следующей (если пауза короткая), чтобы не мигало
        hold_end = min(next_start, group_end + 0.6)
        for wi, (ws, _we, _wt) in enumerate(group):
            start = group[0][0] if wi == 0 else ws
            end = group[wi + 1][0] if wi + 1 < len(group) else hold_end
            if end - start < 0.04:
                end = start + 0.04
            parts = []
            for k, (_s, _e, t) in enumerate(group):
                t = t.upper()
                if k == wi:
                    parts.append(f"{{\\c{HIGHLIGHT}\\fscx112\\fscy112}}{t}{{\\c{WHITE}\\fscx100\\fscy100}}")
                else:
                    parts.append(t)
            pop = "\\t(0,80,\\fscx104\\fscy104)\\t(80,160,\\fscx100\\fscy100)" if wi == 0 else ""
            events.append(f"Dialogue: 0,{_ts(start)},{_ts(end)},Main,,0,0,0,,"
                          f"{{\\an5\\pos({width // 2},{y_pos}){pop}}}{' '.join(parts)}")
    header = (
        "[Script Info]\nScriptType: v4.00+\n"
        f"PlayResX: {width}\nPlayResY: {height}\nWrapStyle: 0\nScaledBorderAndShadow: yes\n"
        "YCbCr Matrix: TV.709\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding\n"
        f"Style: Main,{font},{font_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,5,3,5,"
        "30,30,30,1\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return len(events)
