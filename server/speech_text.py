# -*- coding: utf-8 -*-
"""把 WorkBuddy 的最终交付文本压成适合口播的短摘要（纯规则、离线可用）。

模型交付常是一大段 markdown：文件路径、清单、长列表，原样念又长又难懂。
口播只取开头几句正文（总长不超过 MAX_SUMMARY_LEN 字）：
  - 去掉代码块、链接、URL、文件路径、强调符号、emoji
  - 表格/列表项算「细节」，正文不够用时才拿来兜底
  - 第一句就超长时在逗号/空格处截断，保证听起来是一句完整的话
"""

from __future__ import annotations

import re

MAX_SUMMARY_LEN = 60
FALLBACK = "已经处理好了。"
_MARK = "\x00"  # 被删掉的代码块/路径/链接占位：含它的分句整个不念

_FENCE_RE = re.compile(r"```.*?```", re.S)
_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_URL_RE = re.compile(r"https?://[^\s，。；、：:）)】\]》>\"']+")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s，。；、：:）)】\]》\"'`]+")
_UNIX_PATH_RE = re.compile(r"(?<![\w.])/(?:[\w.\-]+/)+[\w.\-]+")
_TICK_RE = re.compile(r"`+([^`]*)`+")
_EMPHASIS_RE = re.compile(r"[*_~]+")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s*")
_QUOTE_RE = re.compile(r"^\s*>\s?")
_LIST_RE = re.compile(r"^\s*(?:[-+*•·]|\d+[.)、])\s+")
_LABEL_RE = re.compile(r"^[^。！？!?；;]{1,24}[：:]\s*$")
_TABLE_RE = re.compile(r"^\s*\|.*\|\s*$")
_RULE_RE = re.compile(r"^[\s|:\-—_=*~·]+$")
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]+")


def _strip_global(text: str) -> str:
    """去掉整段里不该进音频的代码块、链接、路径、行内代码标记。"""
    text = _FENCE_RE.sub("\n" + _MARK + "\n", text)
    text = _LINK_RE.sub(r"\1", text)
    text = _URL_RE.sub(_MARK, text)
    text = _WIN_PATH_RE.sub(_MARK, text)
    text = _UNIX_PATH_RE.sub(_MARK, text)
    text = _TICK_RE.sub(r"\1", text)
    return text


def _clean_line(raw: str) -> tuple[str, bool]:
    """清理一行，返回 (文本, 是否列表/表格/标题这类细节行)。"""
    line = raw.strip()
    if not line:
        return "", False
    detail = False
    if _HEADING_RE.match(line):
        detail = True
        line = _HEADING_RE.sub("", line)
    line = _QUOTE_RE.sub("", line)
    if _TABLE_RE.match(line):
        if _RULE_RE.match(line):
            return "", False
        detail = True
        line = "、".join(cell.strip() for cell in line.strip("|").split("|") if cell.strip())
    elif _LIST_RE.match(line):
        detail = True
        line = _LIST_RE.sub("", line)
    line = _EMPHASIS_RE.sub("", line)
    line = _EMOJI_RE.sub("", line).strip()
    if not line or _RULE_RE.match(line) or _LABEL_RE.match(line):
        return "", False
    return line, detail


def _drop_marked_clauses(sentence: str) -> str:
    """含路径/链接的分句不念（"文件保存在 PATH" 整段丢掉），保留同句其余分句。"""
    if _MARK not in sentence:
        return sentence
    kept: list[str] = []
    for clause in re.split(r"[，,；;]", sentence):
        if _MARK in clause:
            continue
        clause = clause.strip()
        if clause:
            kept.append(clause)
    return "，".join(kept)


def _split_sentences(line: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"(?<=[。！？!?；;])", line):
        part = part.strip()
        if not part:
            continue
        for sub in re.split(r"(?<=[.!?])\s+", part):
            sub = _drop_marked_clauses(sub.strip())
            if sub:
                out.append(sub)
    return out


def _sentence_end(raw: str) -> str:
    s = raw.strip().rstrip("，,、：:；; ")
    if not s:
        return ""
    if s[-1] not in "。！？!?.…":
        s += "。"
    return s


def _cut_first(sentence: str, limit: int) -> str:
    """首句就超长时，在逗号或空格处截断，不硬念半截词，也不留没闭合的括号。"""
    window = sentence[:limit]
    cut = -1
    for mark in "，,、；;：:":
        cut = max(cut, window.rfind(mark))
    if cut < limit // 3:
        space = window.rfind(" ")
        cut = space if space >= limit // 2 else -1
    if cut > 0:
        window = window[:cut]
    # 截断点落在括号里（如"（如 A、B"）时退到左括号前，别念半个括号
    pairs = {"）": "（", ")": "(", "】": "【", "]": "[", "」": "「", "》": "《"}
    opens = "（(【[「《"
    stack: list[int] = []
    for index, char in enumerate(window):
        if char in opens:
            stack.append(index)
        elif char in pairs:
            if stack:
                stack.pop()
    if stack:
        window = window[:stack[0]]
    window = window.rstrip("，,、；;：: ")
    return window + ("." if window[:1].isascii() else "。")


def _join(parts: list[str]) -> str:
    out = ""
    for part in parts:
        if out and out[-1] in ".!?" and part[:1].isascii() and part[:1].isalnum():
            out += " "
        out += part
    return out


def summarize_for_speech(text: str, max_len: int = MAX_SUMMARY_LEN) -> str:
    """取正文前几句拼成一句短口播（≤ max_len 字）；没正文就看列表细节。"""
    cleaned = _strip_global(text or "")
    primary: list[str] = []
    details: list[str] = []
    for raw in cleaned.splitlines():
        line, is_detail = _clean_line(raw)
        if not line:
            continue
        (details if is_detail else primary).extend(_split_sentences(line))

    for sentences in (primary, details):
        picked: list[str] = []
        used = 0
        for raw in sentences:
            sentence = _sentence_end(raw)
            if not sentence:
                continue
            if used + len(sentence) <= max_len:
                picked.append(sentence)
                used += len(sentence)
            elif not picked:
                picked.append(_cut_first(sentence, max_len))
                break
        if picked:
            return _join(picked)
    return FALLBACK
