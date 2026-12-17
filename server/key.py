###############################################################################
# key.py
#
# 数字人本地服务凭证与地址配置集中在此文件，方便独立设置、避免散落在业务代码里。
# 修改后重启服务生效。
#
# 对话大脑是本机 WorkBuddy CLI，配置在 config/config.json 的 workbuddy_api 段
# （api_key / cli_path / node_path / model / timeout 等，见 server/workbuddy_cli.py）；
# TTS 没填阿里云 Key 时自动退到免费的 edge-tts，再不行退 Windows SAPI。
###############################################################################

import os as _os       # 只为了让下面的地址能被环境变量临时覆盖

# ---------------- 阿里云百炼实时 TTS（可选，填了才走云端） ----------------
ALIYUN_TTS_API_KEY = ""
# 音色（customer_taiyi 复刻音色对应的真实 voice_id）
ALIYUN_TTS_VOICE = ""
# 用自己账号的 Key 时，把业务空间 ID 换成自己的，否则云端接口会 401/403
ALIYUN_WORKSPACE_ID = ""

# ---------------- 免费 TTS 兜底：edge-tts（不要 Key） ----------------
# 常用中文音色：zh-CN-XiaoxiaoNeural（女，默认）/ zh-CN-YunxiNeural（男）/ zh-CN-XiaoyiNeural
EDGE_TTS_VOICE = "zh-TW-HsiaoChenNeural"
# 语速，"-10%" 稍慢，"+0%" 原速
EDGE_TTS_RATE = "+5%"
# 断网时退到 Windows 自带 SAPI（中文字音色需系统装有中文语音包，如 Huihui）
# 取值 -10 ~ 10，0 为正常语速，负数更慢
SAPI_TTS_RATE = "0"
