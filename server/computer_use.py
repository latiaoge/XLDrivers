# -*- coding: utf-8 -*-
"""D2 电脑操作闭环（Skydive 式）：看屏 → 候选接地决策 → 执行 → 点击后验证 → 再看屏。

入口 run(goal, approved) 在路由判定要操作屏幕后由 chat.py 直接调起（不再反问确认，线程里跑）；返回一句要播报的中文结果。
- 每轮用 ui_candidates.capture_grounded() 抓屏 + UIA 枚举可交互候选 + 生成带编号标注图
- 模型只从候选里选编号（arg=候选编号），代码按候选 bbox 采样点击；窗口没有候选时才退回坐标
- 点击前校验前台窗口与候选框未变；点击后看局部像素变化或焦点，不通过就中止，不继续后续步骤
- 序数/空间指代（第 N 条/列）按代码解析第 N 个 + 文本模型选哪一列，不让 9B 数编号；拿不准就追问
- 敏感操作在进入前拒绝；每轮/每步前检查 _STOP，可被 /api/interrupt 打断
"""

from __future__ import annotations

import re
import threading
import time

import desktop_exec
import local_llm
import ui_candidates

MAX_ROUNDS = 5
MAX_STEPS_PER_ROUND = 4
CLICK_CHANGE_FRACTION = 0.003  # 点击后局部区域明显变化像素占比 ≥ 此值视为生效
CLICK_VERIFY_TIMEOUT = 1.15
CLICK_PATCH_PAD = 28

_STOP = threading.Event()

SENSITIVE_RE = re.compile(
    r"(删除|删掉|格式化|清空|回收站|卸载|关机|重启|注销|"
    r"支付|付款|转账|充值|下单|购买|确认订单|密码|验证码|银行卡|身份证|"
    r"发消息|发微信|发邮件|发送给|群发|发布评论)"
)

# D2c：序数/空间指代（这类请求不走看图数编号，走代码分组 + 文本选号）
_ORDINAL_RE = re.compile(
    r"(第\s*[一二两三四五六七八九十\d]+\s*(?:个|条|项|位|款|篇|张|列|行)|"
    r"最后一?[个条项]|最上面(?:那)?个|最下面(?:那)?个)"
)
_MULTI_STEP_RE = re.compile(r"(然后|接着|并且|之后再|顺便|同时)")

STEP_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["click", "double_click", "right_click", "type", "key", "scroll", "wait"]},
        "arg": {"type": "string"},
    },
    "required": ["action", "arg"],
}

LOOP_SCHEMA = {
    "type": "object",
    "properties": {
        "done": {"type": "boolean"},
        "speak": {"type": "string"},
        "steps": {"type": "array", "items": STEP_SCHEMA},
    },
    "required": ["done", "speak", "steps"],
}

_ORDINAL_SCHEMA = {
    "type": "object",
    "properties": {"group": {"type": "integer"}},
    "required": ["group"],
}

_ORDINAL_SYSTEM = (
    "你是桌面数字人的分组选择助手。用户用「第几个、第几条、左侧/右侧、最后一条」这类位置顺序说法指代屏幕控件时，"
    "只需判断目标属于下面哪一列（网页上搜索结果/文章列表通常在左侧或中间的主内容列，热门话题/热搜/推荐通常在右侧栏）；"
    "输出该组的组号 group；拿不准或没有符合的就输出 0，绝不猜。只输出 JSON。"
)

_CN_DIGITS = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _cn_to_int(text: str) -> int:
    s = (text or "").strip()
    if s.isdigit():
        return int(s)
    if "十" in s:
        head, _, tail = s.partition("十")
        tens = _CN_DIGITS.get(head, 1) if head else 1
        ones = _CN_DIGITS.get(tail, 0) if tail else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(s, 0)


def parse_ordinal(goal: str) -> int | None:
    """从目标里解析第几个：正整数=第 N 个；-1=最后一个；解析不到返回 None。"""
    m = re.search(r"第\s*([一二两三四五六七八九十\d]+)\s*(?:个|条|项|位|款|篇|张|列|行)", goal or "")
    if m:
        n = _cn_to_int(m.group(1))
        return n if n >= 1 else None
    if re.search(r"最后(?:一?[个条项]|那?[个条项]|面)?", goal or ""):
        return -1
    if re.search(r"最上面(?:那)?个|最前面(?:那)?个", goal or ""):
        return 1
    if re.search(r"最下面(?:那)?个", goal or ""):
        return -1
    return None


def is_sensitive(text: str) -> bool:
    return bool(SENSITIVE_RE.search(text or ""))


def request_stop() -> None:
    _STOP.set()


def reset_stop() -> None:
    _STOP.clear()


def is_ordinal_goal(goal: str) -> bool:
    return bool(_ORDINAL_RE.search(goal or ""))


def _loop_system(approved: str, has_candidates: bool) -> str:
    if has_candidates:
        click_rule = (
            "- click / double_click / right_click：arg 只能填候选清单里的编号数字（如 \"17\"），表示点击该候选；"
            "不能填坐标；红框里黄底黑字的数字就是编号；\n"
        )
        rule2 = "2) 点击只能选候选清单里存在的编号，且红框/编号对得上目标；清单里没有合适候选就别点，改用键盘/滚轮/快捷键或如实说做不了；\n"
    else:
        click_rule = (
            "- click / double_click / right_click：当前没有可用的编号候选，arg 填目标中心的「x,y」两个整数（按截图坐标）；\n"
        )
        rule2 = "2) 没有编号候选时，点击坐标必须落在目标控件内；没把握就别点，改用键盘/滚轮/快捷键；\n"
    return (
        "你是桌面数字人「小粒」的电脑操作大脑：看当前屏幕，一步步操作系统完成用户目标。"
        "屏幕上的可点击控件已经用红框圈出，框旁有黄底黑字的编号；用户消息里有对应的候选清单「编号. [类型] 名称」。"
        f"用户要在屏幕上完成：{approved}。"
        "只输出 JSON：{\"done\":布尔（目标是否已完成）,\"speak\":\"完成时给用户的一句中文短汇报，未完成留空\","
        "\"steps\":[步骤]（未完成时接下来按顺序执行的 1 到 4 步；已完成给空数组）}。"
        "步骤用扁平格式 {\"action\":\"...\",\"arg\":\"...\"}：\n"
        + click_rule
        + "- type：arg 是要输入的文字；\n"
        "- key：arg 是按键（Enter、Tab、Esc、Backspace、Delete、Ctrl+A、Ctrl+L、Ctrl+V、Ctrl+F、Up、Down、Left、Right、PageUp、PageDown 等）；\n"
        "- scroll：arg 是 up 或 down；wait：arg 是毫秒数（如 500）。\n"
        "规则：\n"
        "1) 能用键盘完成的优先用键盘：浏览器地址栏/搜索优先 key Ctrl+L → type → key Enter；翻页用 key PageDown 或 scroll down；"
        "网页里的输入框要先 click 对应候选编号再 type；桌面上的图标/快捷方式要 double_click 双击才会打开（单击只会选中）；\n"
        + rule2
        + "3) 一轮最多 4 步；点击可能引起页面跳转或弹窗时这一轮只给这个 click，停下等下一张截图；\n"
        "4) 每轮之后会收到新截图，根据新截图判断目标是否完成；完成立刻 done=true 并用不超过 30 字汇报。"
        "发消息/发送类任务：输入文字后必须再点击发送按钮或按 Enter，确认消息已经在对话里发出才算完成，"
        "只把字打进输入框就 done=true 算没完成；\n"
        "5) 做不到或卡住就 done=true，speak 如实说没做成及原因，不要编造已完成；\n"
        "6) 绝不操作与目标无关的内容，绝不删除、付款、输入密码；\n"
        "7) 只汇报当前屏幕任务实际完成的结果；不要声称修改了数字人自身的形象、外观、位置或设置，"
        "用户若要求改数字人自己，直接 done=true 并说做不到。"
    )


def _loop_user(goal: str, history: list[str], cands: list[dict]) -> str:
    parts = [f"用户目标：{goal}"]
    if history:
        parts.append("已执行：" + "；".join(history[-5:]))
    if cands:
        parts.append("可点击候选（编号. [类型] 名称）：\n" + ui_candidates.format_candidates(cands))
    else:
        parts.append("当前窗口没有可用的编号候选。")
    return "\n".join(parts)


def _brief_steps(steps: list[dict]) -> str:
    parts = []
    for s in steps:
        a = s["action"]
        if a in ("click", "double_click", "right_click"):
            if s.get("target_id"):
                parts.append(f"{a}(#{s['target_id']} {str(s.get('name') or '')[:10]})")
            else:
                parts.append(f"{a}({s['x']},{s['y']})")
        elif a == "type":
            parts.append(f"type({s['text'][:16]})")
        elif a == "key":
            parts.append(f"key({s['key']})")
        elif a == "scroll":
            parts.append(f"scroll({s['direction']})")
        elif a == "wait":
            parts.append(f"wait({s['ms']})")
    return "+".join(parts)


def _normalize_steps(raw, cands: list[dict], frame_w: int, frame_h: int,
                     max_steps: int = MAX_STEPS_PER_ROUND) -> tuple[list[dict], str]:
    """校验本轮步骤：有候选时点击 arg 必须是候选编号；无候选时才允许坐标兜底。"""
    if not isinstance(raw, list):
        return [], "steps 不是列表"
    steps: list[dict] = []
    dropped: list[str] = []
    for idx, item in enumerate(raw[:max_steps], 1):
        if not isinstance(item, dict):
            dropped.append(f"第{idx}步不是对象")
            continue
        action = str(item.get("action") or "").strip().lower()
        if action in ("click", "double_click", "right_click"):
            if cands:
                arg = item.get("arg")
                if arg is None:
                    arg = item.get("target_id")
                m = re.search(r"-?\d+", str(arg if arg is not None else ""))
                if not m:
                    dropped.append(f"第{idx}步({action})：需要候选编号，不是 {arg!r}")
                    continue
                tid = int(m.group(0))
                if not (1 <= tid <= len(cands)):
                    dropped.append(f"第{idx}步({action})：候选编号 {tid} 不存在")
                    continue
                c = cands[tid - 1]
                steps.append({"action": action, "target_id": tid,
                              "name": c["name"], "rect": list(c["rect"])})
            else:
                parsed, err = desktop_exec.normalize_steps([item], frame_w, frame_h, max_steps=1)
                if parsed:
                    steps.extend(parsed)
                else:
                    dropped.append(f"({action}) {err}")
            continue
        parsed, err = desktop_exec.normalize_steps([item], frame_w, frame_h, max_steps=1)
        if parsed:
            steps.extend(parsed)
        else:
            dropped.append(f"({action}) {err}")
    return steps, "；".join(dropped)


def _verify_after_click(cand: dict | None, before, patch_rect: tuple[int, int, int, int],
                        allow_focus: bool = True) -> tuple[bool, str]:
    """点击后看局部像素变化或 UIA 焦点是否新落到目标上；都没变化则判定可能没点中。"""
    deadline = time.monotonic() + CLICK_VERIFY_TIMEOUT
    while True:
        time.sleep(0.35)
        after = ui_candidates.grab_patch(*patch_rect)
        frac = ui_candidates.region_changed_fraction(before, after)
        if frac >= CLICK_CHANGE_FRACTION:
            return True, ""
        focused = bool(cand is not None and ui_candidates.focused_on(cand))
        if allow_focus and focused:
            return True, ""
        if time.monotonic() >= deadline:
            print(
                f"[computer_use] click verify: changed={frac:.4f} focus={focused} "
                f"allow_focus={allow_focus} -> fail",
                flush=True,
            )
            return False, "点了但屏幕没有变化，可能没点中，我先停下了。"


def _foreground_ok(hwnd: int) -> bool:
    """前台仍是目标窗口，或只是数字人自己的悬浮窗（用户点面板说话时会这样）。"""
    fg = ui_candidates.foreground_window()
    return fg == hwnd or ui_candidates.is_avatar_window(fg)


def _click_candidate(step: dict, cand: dict, hwnd: int) -> tuple[bool, str]:
    action = step["action"]
    if not _foreground_ok(hwnd):
        return False, "屏幕焦点被别的窗口抢走了，我没点，先停下了。"
    if not ui_candidates.rect_unchanged(cand):
        return False, "目标控件的位置变了，我没点，先停下了。"
    sx, sy = ui_candidates.sample_point(cand["rect"])
    if ui_candidates.avatar_covers(sx, sy):
        return False, "这个位置现在点不到，我先停下了。"
    was_focused = ui_candidates.focused_on(cand)
    l, t, w, h = cand["rect"]
    pad = CLICK_PATCH_PAD
    patch_rect = (l - pad, t - pad, w + 2 * pad, h + 2 * pad)
    before = ui_candidates.grab_patch(*patch_rect)
    desktop_exec.click_screen(sx, sy, action)
    # 输入框类控件：点它通常不改变像素（光标闪烁 <0.3%），且本来就可能已聚焦；
    # 以「前台仍是目标 + 控件已获得键盘焦点」为准，避免误报没点中而中止后续输入/发送。
    if action == "click" and str(cand.get("type") or "") == "edit":
        time.sleep(0.25)
        if _foreground_ok(hwnd) and ui_candidates.focused_on(cand):
            return True, ""
    return _verify_after_click(cand, before, patch_rect, allow_focus=not was_focused)


def _click_xy(step: dict, snapshot: dict, hwnd: int) -> tuple[bool, str]:
    """无候选时的坐标兜底点击（同样做前台校验与点击后像素验证）。"""
    action = step["action"]
    if not _foreground_ok(hwnd):
        return False, "屏幕焦点被别的窗口抢走了，我没点，先停下了。"
    sx, sy = desktop_exec.map_to_screen(step["x"], step["y"], snapshot["width"], snapshot["height"])
    if ui_candidates.avatar_covers(sx, sy):
        return False, "这个位置现在点不到，我先停下了。"
    patch_rect = (sx - 60, sy - 60, 120, 120)
    before = ui_candidates.grab_patch(*patch_rect)
    desktop_exec.click_screen(sx, sy, action)
    return _verify_after_click(None, before, patch_rect)


def _run_steps(steps: list[dict], cands: list[dict], hwnd: int, snapshot: dict) -> tuple[bool, str]:
    for idx, step in enumerate(steps, 1):
        if _STOP.is_set():
            return False, "stopped"
        action = step["action"]
        if action in ("click", "double_click", "right_click"):
            if step.get("target_id"):
                cand = cands[step["target_id"] - 1]
                ok, err = _click_candidate(step, cand, hwnd)
            else:
                ok, err = _click_xy(step, snapshot, hwnd)
            if not ok:
                return False, err
        else:
            ok, err = desktop_exec.run_steps([step], snapshot["width"], snapshot["height"])
            if not ok:
                return False, f"第{idx}步 {action} 失败：{err}"
        if _STOP.is_set():
            return False, "stopped"
    return True, ""


def _ordinal_pick(goal: str, cands: list[dict], phys_w: int, phys_h: int) -> int:
    """序数/空间指代：代码解析第 N 个 + 文本模型选哪一列 + 代码按序取候选编号；拿不准返回 0。"""
    n = parse_ordinal(goal)
    if n is None:
        return 0
    text, lists = ui_candidates.format_lists(cands, phys_w, phys_h)
    if not lists:
        return 0
    prompt = (
        f"用户目标：{goal}\n\n"
        f"当前屏幕上的竖列列表：\n{text}\n\n"
        "目标属于哪一组？输出 group（1 到 "
        f"{len(lists)}；拿不准或没有符合的输出 0）。只输出 JSON。"
    )
    try:
        res = local_llm.chat_json(prompt, system=_ORDINAL_SYSTEM, schema=_ORDINAL_SCHEMA)
    except Exception as exc:  # noqa: BLE001
        print(f"[computer_use] ordinal 快脑失败：{exc}", flush=True)
        return 0
    g = res.get("group")
    if isinstance(g, bool):
        return 0
    try:
        g = int(g)
    except Exception:  # noqa: BLE001
        return 0
    if not (1 <= g <= len(lists)):
        return 0
    items = lists[g - 1]["items"]
    idx = len(items) if n < 0 else n
    if idx < 1 or idx > len(items):
        return 0
    print(f"[computer_use] ordinal n={n} group={g} -> id={items[idx - 1]['id']} name={items[idx - 1]['name'][:16]!r}", flush=True)
    return items[idx - 1]["id"]


def run(goal: str, approved: str = "", max_rounds: int = MAX_ROUNDS) -> str:
    """执行已确认的电脑任务，返回要播报的一句话；不抛异常。

    操作期间数字人悬浮层降到目标窗口下面（桌面目标则临时隐藏），结束后恢复置顶：
    截图能看到完整的目标窗口，点击也不会再被自己的悬浮窗挡住。
    """
    ui_candidates.suspend_avatar_overlays()
    try:
        return _run(goal, approved, max_rounds)
    finally:
        ui_candidates.restore_avatar_overlays()


def _run(goal: str, approved: str = "", max_rounds: int = MAX_ROUNDS) -> str:
    reset_stop()
    if is_sensitive(goal):
        return "这个操作比较敏感，我不能直接在屏幕上代你操作。"
    history: list[str] = []
    try:
        for rnd in range(1, max_rounds + 1):
            if _STOP.is_set():
                return "好的，已停止操作。"
            snap = ui_candidates.capture_grounded()
            cands = snap["candidates"]
            hwnd = snap["hwnd"]
            meta = snap["meta"]
            print(
                f"[computer_use] round={rnd} hwnd={hex(hwnd)} title={snap.get('title', '')[:30]!r} "
                f"cands={len(cands)} uia={meta.get('cost', 0)}s img={meta.get('img_cost', 0)}s"
                f"({meta.get('png_kb', 0)}KB) nodes={meta.get('nodes', 0)} truncated={meta.get('truncated')}",
                flush=True,
            )
            try:
                if not hwnd:
                    return "没找到要操作的窗口，先停下了。"
                w, h = snap["width"], snap["height"]
                if rnd == 1 and cands and is_ordinal_goal(goal):
                    t0 = time.monotonic()
                    tid = _ordinal_pick(goal, cands, meta["phys"][0], meta["phys"][1])
                    print(f"[computer_use] ordinal pick id={tid} cost={time.monotonic() - t0:.2f}s", flush=True)
                    if tid <= 0:
                        return "屏幕上的控件比较多，按第几个说容易点错；你说一下它的名字，我再帮你点。"
                    step = {"action": "click", "target_id": tid,
                            "name": cands[tid - 1]["name"], "rect": list(cands[tid - 1]["rect"])}
                    ok, err = _run_steps([step], cands, hwnd, snap)
                    history.append(f"第{rnd}轮 {_brief_steps([step])} -> " + ("成功" if ok else f"失败({err})"))
                    if err == "stopped":
                        return "好的，已停止操作。"
                    if not ok:
                        print(f"[computer_use] 执行失败：{err}", flush=True)
                        return err
                    if not _MULTI_STEP_RE.search(goal):
                        # 单一序数点击已校验生效，直接汇报点了哪个（带名字，点错用户能听出来）
                        return f"已点击「{cands[tid - 1]['name'][:18]}」。"
                    if rnd == max_rounds:
                        break
                    time.sleep(0.55)
                    continue

                t0 = time.monotonic()
                try:
                    res = local_llm.chat_json(
                        _loop_user(goal, history, cands),
                        system=_loop_system(approved or goal, bool(cands)),
                        image_b64=snap["image_b64"],
                        schema=LOOP_SCHEMA,
                    )
                except Exception as exc:  # noqa: BLE001
                    print(f"[computer_use] round={rnd} 快脑失败：{exc}", flush=True)
                    return "没看清屏幕或快脑出错了，先停下。"

                done = bool(res.get("done"))
                speak = str(res.get("speak") or "").strip()[:120]
                steps, dropped = _normalize_steps(
                    res.get("steps") or [], cands, w, h, MAX_STEPS_PER_ROUND
                )
                print(
                    f"[computer_use] round={rnd} cost={time.monotonic() - t0:.2f}s done={done} "
                    f"steps={_brief_steps(steps) or '-'} dropped={dropped or '-'}",
                    flush=True,
                )
                if done:
                    return speak or "好了，操作完成了。"
                if not steps:
                    return speak or "我不知道下一步怎么操作，先停下了。"
                if _STOP.is_set():
                    return "好的，已停止操作。"

                ok, err = _run_steps(steps, cands, hwnd, snap)
                history.append(f"第{rnd}轮 {_brief_steps(steps)} -> " + ("成功" if ok else f"失败({err})"))
                if err == "stopped":
                    return "好的，已停止操作。"
                if not ok:
                    print(f"[computer_use] 执行失败：{err}", flush=True)
                    return err
                if rnd == max_rounds:
                    break
                time.sleep(0.55)
            finally:
                ui_candidates.release_candidates(cands)
        return "我操作了几步但还没完成，先停下来了。"
    except Exception as exc:  # noqa: BLE001
        print(f"[computer_use] 异常：{exc}", flush=True)
        return "操作中途出错了，先停下。"
