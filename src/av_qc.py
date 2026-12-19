"""AI 快讯回环质检共用的幻觉过滤与拼音容错字错率。"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

from pypinyin import lazy_pinyin  # noqa: E402

_DIGITS = str.maketrans("0123456789", "零一二三四五六七八九")
_HANZI = re.compile(r"[\u4e00-\u9fff]")

# whisper 在静音/收尾段的经典幻觉串(训练语料里的频道水印),不是音频真实内容;
# 按原始文本匹配(含拉丁字母,须在 normalize_spoken 去拉丁之前过滤)
_HALLUCINATION_MARKS = (
    "明镜与点点", "请不吝点赞", "转发打赏", "独播剧场",
    "yoyo television", "字幕由", "字幕 provided",
)


def is_hallucination(text: str) -> bool:
    t = text.lower()
    return any(m in t for m in _HALLUCINATION_MARKS)


def drop_hallucination(segs: list) -> list:
    kept = [s for s in segs if not is_hallucination(s[2])]
    for s in segs:
        if is_hallucination(s[2]):
            print(f"[qc] 丢弃 ASR 幻觉段 {s[0]:.1f}-{s[1]:.1f}s: {s[2]!r}")
    return kept


def normalize_spoken(text: str) -> str:
    """归一化为"口播字序":数字转汉字读法,去标点/空格/拉丁,仅保留汉字。"""
    text = text.translate(_DIGITS)
    return "".join(_HANZI.findall(text))


def _pinyin(text: str) -> str:
    return "".join(lazy_pinyin(text))


def _is_homophone(a: str, b: str) -> bool:
    """替换两侧拼音一致 → 同音字转写(无害);否则异音(真错读嫌疑)。"""
    try:
        return _pinyin(a) == _pinyin(b)
    except Exception:
        return False


def chapter_diff(expected: str, got: str) -> dict:
    """逐字比对 → CER 与可疑清单;拼音层把替换分为同音(轻)与异音(重)。"""
    sm = SequenceMatcher(None, expected, got, autojunk=False)
    subs, missing, extra = [], [], []
    cer = 0
    for op, a0, a1, b0, b1 in sm.get_opcodes():
        if op == "equal":
            continue
        cer += max(a1 - a0, b1 - b0)
        ctx_a = expected[max(0, a0 - 4):a0] + "【" + expected[a0:a1] + "】" + expected[a1:a1 + 4]
        if op == "replace":
            frag_a, frag_b = expected[a0:a1], got[b0:b1]
            subs.append({"at": a0, "expected": frag_a, "got": frag_b,
                         "context": ctx_a,
                         "homophone": _is_homophone(frag_a, frag_b)})
        elif op == "delete":
            missing.append({"at": a0, "expected": expected[a0:a1], "context": ctx_a})
        elif op == "insert":
            extra.append({"at": a0, "got": got[b0:b1]})
    return {"expected_chars": len(expected), "errors": cer,
            "cer": round(cer / max(1, len(expected)), 4),
            "substitutions": subs, "missing": missing, "insertions": extra}
