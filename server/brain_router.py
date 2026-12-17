# -*- coding: utf-8 -*-
"""调用阶段三档路由：L0 规则分流 → L1 局域网快脑（qwen3.5:9b）→ L2 WorkBuddy CLI。

route(text, session_id="") 返回：
  {"route": "L0"|"L1"|"L2-fallback", "delegate": bool, "speak": str,
   "action": str, "target": dict|None, "cost": float, "steps": list,
   "run_goal": str, "approved": str}
  - delegate=False：直接把 speak 交给现有 TTS 管线念
  - delegate=True ：交回现有 WorkBuddy CLI 流程（"好的，马上安排" + 心跳 + 摘要）
  - run_goal 非空：路由判定要在屏幕上操作，chat.py 直接调 computer_use.run(run_goal) 执行闭环

桌面动作（D0/D1/D2）：
  - L0 规则直接执行：打开浏览器 / 打开网址 / 浏览器地址栏搜索（不进模型不进 CLI）
  - L1 判断要操作屏幕（computer=true）就直接执行（D2 起由编号候选接地选控件，不再让快脑出坐标）；
    不再「先反问一句等用户确认」：ASR 常把确认词/噪声识别成别的短句，pending 被丢后会反复反问
  - 敏感操作（删除/支付/密码…）不执行。
任何异常一律回落 CLI（delegate=True），等价改造前行为。
"""

from __future__ import annotations

import re
import time

import app_catalog
import computer_use
import desktop_actions
import local_llm
import screen

# 超过这个秒数没更新的屏幕帧视为「无屏幕」
SCREEN_MAX_AGE = 10.0

# L0：纯控制词，不调模型直接回
_STOP_RE = re.compile(r"^(停|停下|停止|别说了|别念了|安静|暂停|取消|算了)[吧。！!，,\s]*$")
# L0：明显重任务（动作动词 + 产出物名词），不浪费一次快脑判断
_DELEGATE_RE = re.compile(
    r"(做|写|画|改|建|生成|创建|整理|重构|修复|开发|实现|安装|下载|导出|转换|翻译|编写|新建)"
    r"[^。！？?!\n]{0,16}?"
    r"(html|HTML|网页|页面|脚本|代码|程序|文件|目录|文件夹|表格|文档|报告|幻灯片|ppt|PPT|项目|插件|应用|接口|函数|工具|计划|清单)"
)

# D0：打开浏览器 / 打开网址 属于本机桌面动作，L0 规则直接执行，不走模型也不走 CLI
_OPEN_BROWSER_RE = re.compile(
    r"^(?:帮我|请|麻烦)?\s*(?:打开|启动|开一下)\s*(?:桌面(?:上的?|的)?)?\s*"
    r"(?P<kind>google\s*chrome|谷歌浏览器|chrome浏览器|chrome|microsoft\s*edge|ms\s*edge|"
    r"edge浏览器|edge|火狐浏览器|火狐|firefox|浏览器)\s*(?:浏览器)?\s*[吧啊呢。.!！]*$",
    re.I,
)
_OPEN_URL_RE = re.compile(
    r"^(?:帮我|请|麻烦)?\s*(?:打开|访问|进入)\s*(?:一下)?\s*(?:这个)?\s*(?:网址|网页|网站|链接)?\s*"
    r"(?P<rest>.+?)\s*[吧啊呢。.!！]*$",
    re.I,
)
# 本机已装软件：打开/启动 XX（能对上启动时扫描的软件目录就直接启动，不再看屏点桌面图标）
_OPEN_APP_RE = re.compile(
    r"^(?:帮我|请|麻烦)?\s*(?:打开|启动|运行|开一下|打开一下|启动一下)\s*(?:一下)?\s*"
    r"(?:桌面(?:上的?|的)?|电脑(?:上的?|的)?|系统(?:里的?|的)?)?\s*"
    r"(?P<name>.+?)\s*[吧啊呢呀。.!！]*$",
    re.I,
)
_URL_RE = re.compile(
    r"(?:https?://[^\s，。！？；、]+|www\.[^\s，。！？；、]+|"
    r"(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|cc|ai|top|xyz|me|tv|dev|app|co)(?:/[^\s，。！？；、]*)?)",
    re.I,
)

# D1：浏览器地址栏搜索（L0 本机键盘执行）
_SEARCH_VERB_RE = re.compile(r"(搜索|搜一搜|搜一下|搜搜看|搜搜|百度一下|百度|查一查|查一下|查查|搜)")
_SEARCH_CONTEXT_RE = re.compile(r"(浏览器|搜索框|搜索狂|网页|页面|百度|上网|网上|搜索栏|搜索)")
_SEARCH_EXPLICIT = {"搜索", "搜一搜", "搜一下", "搜搜看", "搜搜", "搜", "百度一下", "百度"}
_SEARCH_QUESTION_RE = re.compile(r"(在哪|哪里|是什么|什么意思|怎么|为什么|吗$|吗[？?。]?$)")

# D3：界面上直接操作的口令（输入/点击/发送/滚动/勾选…）由 L0 规则直接进看屏闭环，
# 不再让 9B 判断「要不要操作」——实测 9B 会把「当前输入框输入您好点击发送」误判成闲聊并编造已完成
def _screen_action_request(text: str) -> str:
    """是明确的操作屏幕口令就返回清理后文本（空串表示不是）。

    保守判定：出现动作动词、不是问句/否定/陈述、不是以「我/他/她/它」开头的转述。
    """
    orig = (text or "").strip()
    raw = re.sub(r"\s+", "", orig)
    if not raw or len(raw) > 60:
        return ""
    if _SCREEN_NEG_RE.search(raw) or _SCREEN_ASK_RE.search(raw):
        return ""
    if raw[0] in "我他她它" and not re.search(r"(帮我|请|麻烦|给我)", raw):
        return ""
    if _SCREEN_HISTORY_RE.search(raw):
        return ""
    core = _UI_NOUN_RE.sub("", raw)
    if not _SCREEN_VERB_RE.search(core):
        return ""
    if not _SCREEN_LEAD_RE.match(raw):
        return ""
    return orig
_SCREEN_VERB_RE = re.compile(
    r"(点击|轻点|点一下|点开|点选|双击|右键|按下|按一下|按住|回个?车|"
    r"输入|键入|填入|填写|打字|粘贴|发送|提交|滚动|上滑|下滑|下拉|勾选|选中|全选|保存|刷新|选择|切换)"
)
_UI_NOUN_RE = re.compile(r"(输入框|输入栏|输入区|搜索框|搜索栏|地址栏|输入法|对话框)")
_SCREEN_ASK_RE = re.compile(
    r"(吗|么|？|\?|怎么|怎样|为什么|为啥|什么|啥|哪里|哪个|哪儿|哪一|哪几|"
    r"是不是|能不能|可不可以|有没有|行不行|好不好|如何|多少|几点|谁|干什么|干嘛|意思)"
)
_SCREEN_NEG_RE = re.compile(r"(不要|别|不用|无需|不必|别再|不需要|不能)")
_SCREEN_HISTORY_RE = re.compile(r"(刚才|刚刚|之前|已经|上次|昨天|前天|意思是|说的是)")
_SCREEN_LEAD_RE = re.compile(
    r"^(?:那|先|再|现在|请|麻烦|帮我|给我|你|小粒|小丽|小利|当前|屏幕|页面|窗口|"
    r"在|把|将|对|往|向|下面|上面|右边|左边|底部|顶部|中间|那|这个|那个|"
    r"点击|轻点|点一下|点开|点选|双击|右键|按下|按一下|按住|输入|键入|填入|填写|打字|粘贴|发送|提交|滚动|上滑|下滑|下拉|勾选|选中|全选|选择|切换)"
)
# L1 编造完成兜底：快脑判 computer=false 却回「已为您…/已完成」时，只要原话像操作口令就改走看屏闭环
_DONE_CLAIM_RE = re.compile(
    r"(已为您|已帮你|已经为您|已经帮你|已经?在|已完成|已经完成|操作完成|搞定了|弄好了|"
    r"已点击|已输入|已发送|发送成功|输入成功|点击成功|已打开|已帮您)"
)

# 字段顺序有讲究：computer 放最前，9B 才能稳定先判「要不要自己操作屏幕」
# （实测把 speaker/delegate 放前面时它一律 delegate=True，屏幕点击类请求会被推给 CLI）
SCHEMA = {
    "type": "object",
    "properties": {
        "computer": {"type": "boolean"},
        "speak": {"type": "string"},
        "delegate": {"type": "boolean"},
    },
    "required": ["computer", "speak", "delegate"],
}

def _decision(stage: str, delegate: bool = False, speak: str = "",
              action: str = "none", target: dict | None = None,
              cost: float = 0.0, steps: list | None = None,
              run_goal: str = "", approved: str = "") -> dict:
    return {
        "route": stage,
        "delegate": delegate,
        "speak": speak,
        "action": action,
        "target": target,
        "cost": cost,
        "steps": steps or [],
        "run_goal": run_goal,
        "approved": approved,
    }


def _fallback(reason: str) -> dict:
    print(f"[brain] route=L2-fallback→CLI reason={reason[:120]}", flush=True)
    return _decision("L2-fallback", delegate=True)


def _system_prompt(frame: dict | None) -> str:
    if frame:
        where = "当前屏幕截图已附上。"
    else:
        where = "当前没有屏幕画面，无法操作屏幕，不要假装看到了屏幕，也不要编造实时信息。"
    return (
        "你是桌面数字人「小粒」的快脑，用中文口语短句作答，不超过 40 字。"
        f"{where}"
        "先看用户这句话属于哪一类，按顺序判断："
        "第1类：要你在当前屏幕上做界面操作（点击按钮/链接、输入文字、搜索、滚动页面、按快捷键、勾选等）"
        "→ delegate=false，computer=true，speak 留空（系统会直接开始看屏操作，不要反问「要我…吗？」）；"
        "不用给坐标或步骤，系统会用编号候选让你精确选控件；"
        "第2类：看屏问答、解释屏幕内容、闲聊 → delegate=false，computer=false，用 speak 直接回答；"
        "第3类：需要后台写代码/写文件/做网页/做文档/整理文件/跑命令/查资料产出内容等复杂任务"
        " → delegate=true，computer=false，speak 留空；"
        "第4类：涉及删除、清空、付款转账、密码验证码、下单、卸载、关机重启等敏感操作"
        " → delegate=true，computer=false，speak 留空；"
        "看不清或做不到就如实说，不要猜。"
        "特别注意：你只负责分类，不会自己动手。computer=false 时绝不能说自己已经点击、输入、发送、"
        "填写、打开或完成了任何屏幕操作——那是编造；用户只要是在让你在屏幕上做事（哪怕是输入文字后点发送、"
        "双击图标、点某条链接/按钮），一律 computer=true，speak 留空。"
        "例：「当前输入框输入您好点击发送」「点击文件小助手发你好给他」「双击记事本图标」都是 computer=true。"
    )


def _browser_kind(raw: str) -> str:
    key = re.sub(r"\s+", "", raw or "").lower()
    if "chrome" in key or "谷歌" in key:
        return "chrome"
    if "edge" in key:
        return "edge"
    if "firefox" in key or "火狐" in key:
        return "firefox"
    return "default"


def _parse_search(text: str) -> str | None:
    """识别「在搜索框搜索杭州天气 / 搜一下 xx / 百度一下 xx」→ 搜索词；不是这类命令返回 None。"""
    raw = (text or "").strip()
    if not raw or len(raw) > 80 or computer_use.is_sensitive(raw):
        return None
    # 「点击搜索一下按钮」这类是让你点界面按钮，不是拿「按钮」去搜索
    if re.match(r"^(?:请|帮我)?(?:点击|点一下|点开|轻点|按下|按一下|选中|勾选|找到)", raw):
        return None
    # 别把「搜索框在哪/搜索按钮是什么」这类问界面元素的话当搜索命令
    cleaned = re.sub(r"搜索(框|栏|按钮|记录|历史|页面|引擎)", "界面元素", raw)
    matches = list(_SEARCH_VERB_RE.finditer(cleaned))
    if not matches:
        return None
    m = matches[-1]
    verb = m.group(1)
    if verb not in _SEARCH_EXPLICIT and not _SEARCH_CONTEXT_RE.search(raw):
        return None
    q = re.sub(r"^(?:一下|一搜|下|看看|看)?[，,\s]*", "", cleaned[m.end():])
    q = q.strip(" ，,。.!！?？~～、")
    q = re.sub(r"[吧啊呀呢吗]+$", "", q).strip()
    if not q or len(q) > 40:
        return None
    if _SEARCH_QUESTION_RE.search(q):
        return None
    if q.startswith(("这个", "那个", "这", "那", "它", "我", "你", "屏幕", "页面", "软件", "电脑")):
        return None
    if re.search(r"(按钮|输入框|搜索框|链接|图标|标签页|复选框|下拉框|菜单|控件)[。.!！]?$", q):
        return None
    return q


def _try_desktop_action(text: str) -> dict | None:
    """L0：本机桌面动作直接执行（打开浏览器 / 打开网址 / 浏览器搜索）；不匹配返回 None。"""
    q = _parse_search(text)
    if q:
        t0 = time.monotonic()
        ok, speak = desktop_actions.search_web(q)
        cost = time.monotonic() - t0
        print(f"[brain] route=L0 action=search_web q={q[:20]!r} ok={ok} cost={cost:.2f}s", flush=True)
        return _decision("L0", speak=speak, action="search_web", target={"label": q}, cost=cost)

    m = _OPEN_BROWSER_RE.match(text)
    if m:
        kind = _browser_kind(m.group("kind"))
        t0 = time.monotonic()
        ok, speak = desktop_actions.open_browser(kind)
        cost = time.monotonic() - t0
        print(f"[brain] route=L0 action=open_browser kind={kind} ok={ok} cost={cost:.2f}s", flush=True)
        return _decision("L0", speak=speak, action="open_browser",
                         target={"label": kind}, cost=cost)

    m = _OPEN_APP_RE.match(text)
    if m:
        name = m.group("name").strip()
        if not computer_use.is_sensitive(name):
            entry = app_catalog.find_app(name)
            if entry is not None:
                t0 = time.monotonic()
                ok, speak = app_catalog.launch(entry)
                cost = time.monotonic() - t0
                print(
                    f"[brain] route=L0 action=open_app q={name[:20]!r} -> {entry['name'][:24]!r} "
                    f"kind={entry['kind']} ok={ok} cost={cost:.2f}s",
                    flush=True,
                )
                return _decision("L0", speak=speak, action="open_app",
                                 target={"label": entry["name"]}, cost=cost)

    m = _OPEN_URL_RE.match(text)
    if not m:
        return None
    found = _URL_RE.search(m.group("rest"))
    if not found:
        return None
    url = found.group(0).rstrip(".,;:!?)]}").strip()
    if not url:
        return None
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    t0 = time.monotonic()
    ok, speak = desktop_actions.open_browser("default", url)
    cost = time.monotonic() - t0
    print(f"[brain] route=L0 action=open_url ok={ok} cost={cost:.2f}s", flush=True)
    return _decision("L0", speak=speak, action="open_url", target={"label": url}, cost=cost)


def route(text: str, session_id: str = "") -> dict:
    """对一句用户输入做三档分流；永不抛异常（出错回落 CLI）。"""
    text = (text or "").strip()
    if not text:
        return _decision("L0", speak="嗯？")

    if _STOP_RE.match(text):
        return _decision("L0", speak="好的。")
    action_decision = _try_desktop_action(text)
    if action_decision is not None:
        return action_decision
    if _DELEGATE_RE.search(text):
        print("[brain] route=L0 delegate=True (规则命中)", flush=True)
        return _decision("L0", delegate=True)

    action_goal = _screen_action_request(text)
    if action_goal:
        if computer_use.is_sensitive(action_goal):
            print(f"[brain] route=L0 敏感操作被拦截：{action_goal[:30]!r}", flush=True)
            return _decision("L0", speak="这个操作比较敏感，我没法直接在屏幕上代你操作。")
        print(f"[brain] route=L0 action=run_steps (规则命中) run_goal={action_goal[:30]!r}", flush=True)
        return _decision("L0", speak="好的，我来帮你操作。", action="run_steps",
                         run_goal=action_goal, approved=action_goal)

    if not local_llm.is_enabled():
        return _fallback("local_llm 未配置")

    frame = screen.latest(max_age=SCREEN_MAX_AGE)
    t0 = time.monotonic()
    try:
        result = local_llm.chat_json(
            text,
            system=_system_prompt(frame),
            image_b64=(frame or {}).get("image") or None,
            schema=SCHEMA,
        )
    except Exception as exc:  # noqa: BLE001
        return _fallback(str(exc))
    cost = time.monotonic() - t0

    speak = str(result.get("speak") or "").strip()[:200]
    delegate = bool(result.get("delegate"))
    computer = bool(result.get("computer"))
    has_frame = "yes" if frame else "no"
    if delegate:
        print(f"[brain] route=L1 cost={cost:.2f}s frame={has_frame} delegate=True", flush=True)
        return _decision("L1", delegate=True, cost=cost)

    if computer:
        if not frame:
            print(f"[brain] L1 要求操作屏幕但没有屏幕画面 cost={cost:.2f}s", flush=True)
            return _decision("L1", speak="我没看到屏幕画面，现在操作不了。", cost=cost)
        if computer_use.is_sensitive(text):
            print(f"[brain] L1 敏感操作被拦截：{text[:30]!r}", flush=True)
            return _decision("L1", speak="这个操作比较敏感，我没法直接在屏幕上代你操作。", cost=cost)
        # 直接执行，不再先反问确认：ASR 口语/噪声常被识别成别的短句，待确认会反复丢、反复反问
        print(
            f"[brain] route=L1 cost={cost:.2f}s frame={has_frame} computer=True "
            f"run_goal={text[:30]!r}",
            flush=True,
        )
        return _decision("L1", speak="好的，我来帮你操作。", action="run_steps",
                         run_goal=text, approved=text, cost=cost)

    if not computer and speak and _DONE_CLAIM_RE.search(speak):
        # 快脑没判要操作却编了「已为您输入并发送」：原话像操作口令就强制进看屏闭环
        t = re.sub(r"\s+", "", text or "")
        loose = _screen_action_request(text)
        if not loose and t and len(t) <= 60 and not _SCREEN_ASK_RE.search(t) and not _SCREEN_NEG_RE.search(t):
            if not _SCREEN_HISTORY_RE.search(t) and not (
                t[0] in "我他她它" and not re.search(r"(帮我|请|麻烦|给我)", t)
            ):
                if _SCREEN_VERB_RE.search(_UI_NOUN_RE.sub("", t)):
                    loose = (text or "").strip()
        if loose and not computer_use.is_sensitive(loose):
            print(
                f"[brain] L1 编造完成被拦截（computer=False speak={speak[:24]!r}）→ 改走看屏 run_goal={loose[:30]!r}",
                flush=True,
            )
            return _decision("L1", speak="好的，我来帮你操作。", action="run_steps",
                             run_goal=loose, approved=loose, cost=cost)

    if not speak:
        speak = "我没看清，能再说一遍吗？"
    print(
        f"[brain] route=L1 cost={cost:.2f}s frame={has_frame} delegate=False speak={speak[:40]!r}",
        flush=True,
    )
    return _decision("L1", speak=speak, cost=cost)
