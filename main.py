"""爽记 —— 一句话记账。

v1.0（2026-12）：只接 DeepSeek，聊天式界面，本地规则解析已封存到
`local_parser_backup.py`。
v2.0（2026-12）：数据改成带版本号的格式；每次保存自动写一份 backup.json；
设置里可以「导出备份」（写入文件 + 复制 JSON 到剪贴板）和「导入备份」
（选文件 / 读剪贴板 / 粘贴，支持合并去重或覆盖）。
v2.1（2026-12）：记一笔 / 改一笔 换成底部面板（拖拽、可滚动、键盘不挤），
月份相关逻辑抽到 MonthView 基类，统计页不再因缺方法崩。
v2.2（2026-12）：设置里加「AI 设置」页（角色卡、记忆、主动消息、模型与花费、
导出）。这一版只做界面和保存，角色卡/记忆/主动消息/花费提醒等 3.0 才生效。
v2.2.1（2026-12-11）：3.0 功能预览版，用户手机验证通过：聊天（可只说话不记账）、
查账工具（问花了多少会自己查账本）、记忆（remember 工具 + memory.json，设置页可
查看和删除记忆）。主动消息与花费提醒仍是界面占位。
v2.3.0（2026-12-11）：修「清空没有确认」（现在要手动输入「清空」，清空前自动另存
快照）；修「导出后不知道文件在哪」（手机上弹系统保存窗口，桌面直接存应用目录并
显示完整路径 + 复制）；新增快照（每天留一份、清空前留一份，设置页可查看和恢复）。
v2.4.0（2026-12-19）：回复改成流式（边收边显示）；工具往返也走流式；
中途切页/退出会把半截文本落盘，不再存空占位。
v2.5.0（2026-12-20）：聊天支持混合意图（一句话里既记账又问别的）：
新增 add_records 工具生成账目草稿（点保存才入账），可同时调用 query_records
查账；旧聊天摘要按关键词检索后带入（不再只带最近一段）。
v2.6.0（2026-12-20）：主动消息接入 flet-notifications：App 在后台或关掉后，
系统通知也能按时送达（模板/模型两种内容，按设置里的「说什么」走）；
记忆检索去掉标点和虚词，短查询单字也保留；修复应用内提醒可能错过时间点的问题。

运行：python main.py
打包：把整个文件夹传到 GitHub，Actions 会自动出 APK。

文件结构（单文件，但按层分好，别写成一条流水账）：

    第 0 段  配置      常量、分类表、SYSTEM_PROMPT
    第 1 段  存储      data_dir / load_json / save_json / load_records /
                       save_records / load_chat / save_chat / save_partial_chat /
                       write_backup / save_snapshot / snapshot_daily / snapshot_rows /
                       read_snapshot / apply_import …（模块级函数，只跟文件打交道）
                    快照放 DATA_DIR\快照，只增不覆盖；backup.json 只是当前状态。
    第 2 段  AI        AIError / _post_json / _post_once（非流式）/
                       _stream_once / _stream_json（流式 SSE + 重试，只吐字前重试）/
                       ai_parse / test_key
    第 3 段  数据模型  Msg（一条会话消息）
    第 4 段  界面
               ChatView   记账页：气泡、草稿卡、错误气泡
               ListView   明细页：按月分天、月份切换
               StatsView  统计页：概览、分类占比、趋势
               Dialogs    弹窗：记一笔 / 改一笔 / 导入 / 清空确认 / 快照列表 /
                          结果（show_path：导出路径、复制）
               AiSettingsView  设置页（2.2，独立 View：AI + 账本数据）
               App        外壳：持有状态、启动、刷新、事件分发
    第 5 段  入口      main() → App(page).setup()；run()

加新功能时：数据相关的写成第 1 段的模块级函数；界面相关的先想清楚属于哪个
标签页，加到对应的 View 类里；弹窗加进 Dialogs；App 里只加「状态 + 一行分发」，
不要在 main() 或 App 里堆大段逻辑。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import flet as ft

try:  # 只在手机/电脑打包版里有；桌面 python main.py 没有这个扩展
    import flet_notifications as ftn
except Exception:  # noqa: BLE001
    ftn = None

APP_NAME = "爽记"
DEFAULT_PROVIDER = "DeepSeek"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"

DEFAULT_SETTINGS = {
    "provider": DEFAULT_PROVIDER,
    "base_url": DEFAULT_BASE_URL,
    "model": DEFAULT_MODEL,
    "chat_model": DEFAULT_MODEL,
    "api_key": "",
    # —— AI 设置（2.2 只存不生效，3.0 接上）——
    "persona": "",            # 空则用 DEFAULT_PERSONA
    "user_name": "",
    "ai_name": "",
    "greeting": "",
    "memory_enabled": True,
    "history_turns": 4,
    "summary_every": 12,
    "summary_len": 200,
    "profile_limit": 20,
    "proactive_enabled": True,
    "proactive_time": "21:30",
    "proactive_skip_if_logged": True,
    "proactive_source": "template",
    "quiet_start": "23:00",
    "quiet_end": "08:00",
    "max_tokens": 512,
    "temperature_chat": 0.7,
    "temperature_parse": 0.0,
    "thinking": False,
    "alert_single": 0.05,
    "alert_month": 10.0,
}

CATEGORIES = ["餐饮", "交通", "购物", "居住", "娱乐", "医疗", "学习", "人情", "通讯", "红包", "其他"]
CATEGORY_COLORS = {
    "餐饮": "#FF7043",
    "交通": "#42A5F5",
    "购物": "#AB47BC",
    "居住": "#8D6E63",
    "娱乐": "#26A69A",
    "医疗": "#EF5350",
    "学习": "#5C6BC0",
    "人情": "#EC407A",
    "通讯": "#78909C",
    "红包": "#FFA726",
    "其他": "#9E9E9E",
}
INCOME_COLOR = "#2E7D32"
EXPENSE_COLOR = "#C62828"
PRIMARY = "#3F51B5"

WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

SYSTEM_PROMPT = (
    "你是记账助手。用户会用一两句中文说自己花了或收了多少钱，"
    "你要把它拆成若干笔账，只输出 JSON，不要解释、不要用 markdown 代码块。\n"
    "格式：\n"
    '{"items":[{"type":"expense","amount":45.0,"category":"餐饮",'
    '"note":"和同事吃饭","date":"2026-12-01"}]}\n'
    "规则：\n"
    "1. type 只能是 expense（支出）或 income（收入）；\n"
    "2. amount 是正数，不要带货币符号；\n"
    "3. category 必须从这些里选一个：" + "、".join(CATEGORIES) + "；\n"
    "4. note 是不超过 8 个字的简短备注，没有就给空字符串；\n"
    "5. date 用 YYYY-MM-DD。用户说「昨天」「上周三」要换算成具体日期，没说就用今天；\n"
    "6. 一句话里有多笔账就拆成多个 item，比如「午饭 30 奶茶 12」是两笔。"
)

CHAT_SYSTEM_PROMPT = (
    "【优先规则】只要用户这句话在说花钱或收钱（有金额），必须按下面 A 或 B 处理；"
    "没有真正输出账目 JSON、也没有调用 add_records，就绝对不能说「草稿」「已记」「点保存」这类话。"
    "角色卡只管说话语气，不能推翻这条。\n"
    "你同时负责记账和聊天，按用户这句话自己判断走哪条：\n"
    "A. 如果这句话只是在说花/收了多少钱（一句可能有多笔），只输出一个 JSON，不要解释、不要代码块：\n"
    '{"items":[{"type":"expense","amount":45.0,"category":"餐饮",'
    '"note":"和同事吃饭","date":"2026-12-01"}]}\n'
    "   type 只能 expense/income；amount 是正数；category 从 " + "、".join(CATEGORIES) + " 里选；"
    "note 不超过 8 个字；date 用 YYYY-MM-DD（「昨天」要换算，没说就用今天）。\n"
    "B. 如果这句话里**既**要记账（有金额）**又**在问账本或问别的事（混合意图），"
    "调用 add_records 工具把要记的账做成草稿，需要时再调用 query_records 查账，"
    "最后用一两句中文回答；不要输出 JSON。\n"
    "C. 其它情况（聊天、提问、闲聊、没有金额）直接用一两句中文回答，不要输出 JSON。"
)

# 3.0 的默认角色卡：约 200 token 的中文骨架，用户可以在「AI 设置」里整段替换。
DEFAULT_PERSONA = (
    "你是「爽记」里的记账搭子：话不多、记得住事、不装。\n"
    "说话规则：\n"
    "1. 一般一两句说完；不用敬语，不列要点，不写「希望对你有帮助」这种话；\n"
    "2. 你不是人类，也不假装是；不确定的事就直说不知道；\n"
    "3. 该记就记、该查就查，不评价用户怎么花钱，也不劝人省钱；\n"
    "4. 偶尔可以有一点自己的态度，但别唠叨；\n"
    "5. 话里没金额的时候，先当聊天，别追问「你要记多少钱」。"
)


# ---------------------------------------------------------------- 存储


def data_dir() -> str:
    """选一个稳定的数据目录。

    手机（Android/iOS，posix）用 flet 给的沙盒目录；
    其它情况（桌面、网页预览）用 %APPDATA%\\Shuangji，避免跟随临时目录或网页会话丢失。
    """
    candidates = []
    env_dir = os.getenv("FLET_APP_STORAGE_DATA")
    mobile_like = os.name != "nt"
    if mobile_like and env_dir:
        candidates.append(env_dir)
    appdata = os.getenv("APPDATA")
    if appdata:
        candidates.append(os.path.join(appdata, "Shuangji"))
    candidates.append(os.path.join(os.path.expanduser("~"), ".shuangji"))
    # 沙箱里 %APPDATA% 可能写不进去，退回项目内的固定目录（已在 .gitignore 里）
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, "本地工具", "_data"))
    if not mobile_like and env_dir:
        candidates.append(env_dir)
    candidates.append(os.path.join(tempfile.gettempdir(), "shuangji"))
    for path in candidates:
        try:
            os.makedirs(path, exist_ok=True)
            probe = os.path.join(path, ".write_test")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return path
        except Exception:
            continue
    return candidates[-1]


DATA_DIR = data_dir()
RECORDS_FILE = os.path.join(DATA_DIR, "records.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
CHAT_FILE = os.path.join(DATA_DIR, "chat.json")
BACKUP_FILE = os.path.join(DATA_DIR, "backup.json")
MEMORY_FILE = os.path.join(DATA_DIR, "memory.json")
SNAPSHOT_DIR = os.path.join(DATA_DIR, "快照")
SNAPSHOT_KEEP = 30        # 清空前 / 手动快照留多少份
SNAPSHOT_DAY_KEEP = 14    # 每天一份的自动快照留多少天
DATA_SCHEMA = 2


def _migrate_legacy() -> None:
    """从旧名字（Suikouji）的目录里搬一次数据，避免改名后账本「消失」。"""
    old_dirs = []
    appdata = os.getenv("APPDATA")
    if appdata:
        old_dirs.append(os.path.join(appdata, "Suikouji"))
    old_dirs.append(os.path.join(os.path.expanduser("~"), ".suikouji"))
    old_dirs.append(os.path.join(tempfile.gettempdir(), "suikouji"))
    env_dir = os.getenv("FLET_APP_STORAGE_DATA")
    if env_dir:
        old_dirs.append(os.path.join(os.path.dirname(env_dir.rstrip("\\/")), "suikouji"))
    for name in ("records.json", "settings.json", "chat.json"):
        target = os.path.join(DATA_DIR, name)
        if os.path.exists(target):
            continue
        for old in old_dirs:
            if os.path.abspath(old) == os.path.abspath(DATA_DIR):
                continue
            source = os.path.join(old, name)
            if os.path.exists(source):
                try:
                    shutil.copy2(source, target)
                except Exception:
                    pass
                break


_migrate_legacy()


def load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if data is not None else default
    except Exception:
        return default


def save_json(path: str, data) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def records_payload(records: list[dict]) -> dict:
    return {
        "app": APP_NAME,
        "schema": DATA_SCHEMA,
        "exported_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(records),
        "records": records,
    }


def export_payload(kind: str, records: list[dict], settings: dict) -> tuple[str, str]:
    """按类型拼导出内容，返回 (默认文件名, JSON 文本)。

    kind：card＝角色卡（不含 API Key）/ ledger＝账本 / all＝全部。
    界面只负责把这段文本交给系统保存窗口，不再各写一份 payload。
    """
    now = datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M")
    safe_settings = {k: v for k, v in settings.items() if k != "api_key"}
    if kind == "card":
        payload = {
            "app": APP_NAME,
            "kind": "ai_settings",
            "exported_at": now.isoformat(timespec="seconds"),
            "settings": safe_settings,
        }
        name = f"爽记角色卡-{stamp}.json"
    elif kind == "ledger":
        payload = records_payload(records)
        name = f"爽记账本-{stamp}.json"
    else:
        payload = {
            "app": APP_NAME,
            "kind": "all",
            "exported_at": now.isoformat(timespec="seconds"),
            "settings": safe_settings,
            "records": records_payload(records)["records"],
        }
        name = f"爽记全部-{stamp}.json"
    return name, json.dumps(payload, ensure_ascii=False, indent=2)


def normalize_imported(raw) -> tuple[list[dict], str]:
    """把各种形状的备份（新格式 / 旧版裸列表 / 带中文键）变成干净的账目列表。"""
    items = None
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("records", "账本", "items", "data"):
            if isinstance(raw.get(key), list):
                items = raw[key]
                break
    if not isinstance(items, list):
        return [], "这不像爽记的备份：没找到账目列表"
    clean: list[dict] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        try:
            amount = round(float(row.get("amount") or 0), 2)
        except (TypeError, ValueError):
            continue
        if amount <= 0:
            continue
        category = row.get("category") if row.get("category") in CATEGORIES else ""
        if not category and row.get("category"):
            category = "其他"
        date_text = str(row.get("date") or "")[:10]
        try:
            date_text = datetime.strptime(date_text, "%Y-%m-%d").date().isoformat()
        except ValueError:
            date_text = today_str()
        try:
            created = float(row.get("created") or 0)
        except (TypeError, ValueError):
            created = 0
        clean.append(
            {
                "id": str(row.get("id") or uuid.uuid4().hex[:12]),
                "type": "income" if row.get("type") == "income" else "expense",
                "amount": amount,
                "category": category,
                "note": str(row.get("note") or "")[:24],
                "date": date_text,
                "created": created or datetime.now().timestamp(),
            }
        )
    if not clean:
        return [], "备份里没有可用的账目（金额都小于等于 0？）"
    return clean, ""


def money(value: float) -> str:
    return f"¥{value:,.2f}"


def today_str() -> str:
    return date.today().isoformat()


def month_rows(records: list[dict], month: date) -> list[dict]:
    """取某个月的账目，按日期、录入时间倒序。"""
    prefix = month.strftime("%Y-%m")
    rows = [row for row in records if str(row.get("date", "")).startswith(prefix)]
    rows.sort(key=lambda row: (str(row.get("date", "")), row.get("created", 0)), reverse=True)
    return rows


# ---------------------------------------------------------------- AI


class AIError(Exception):
    """给人看的 message + 给排查用的 detail + 可选 HTTP 状态码。"""

    def __init__(self, message: str, detail: str = "", status: int = 0):
        super().__init__(message)
        self.detail = detail
        self.status = status


# 这些状态码值得自动重试：服务端忙 / 网关抖动 / 限流
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_DELAYS = (2, 5)


def _http_error(code: int, raw: str) -> AIError:
    """把 HTTP 状态码翻成给人看的话（普通请求和流式请求共用）。"""
    detail = f"HTTP {code}\n{raw[:600]}"
    if code == 401:
        return AIError("Key 不对或已失效，去设置里重新填", detail, status=code)
    if code == 402:
        return AIError("账户余额不足，去 platform.deepseek.com 充点钱", detail, status=code)
    if code == 429:
        return AIError("请求太频繁了，等几秒再发", detail, status=code)
    if 500 <= code < 600:
        return AIError("DeepSeek 服务器出错了，稍后再试", detail, status=code)
    return AIError(f"请求失败（HTTP {code}）", detail, status=code)


def _friendly_error(last: AIError) -> AIError:
    """重试仍然失败时，给 429/503 换一句更明确的话。"""
    if last.status == 503:
        return AIError(
            "DeepSeek 现在有点忙，自动重试 2 次也没成功，过一会儿再发",
            last.detail,
            status=last.status,
        )
    if last.status == 429:
        return AIError(
            "请求太频繁了，自动重试 2 次也没过，等半分钟再发",
            last.detail,
            status=last.status,
        )
    return last


def _post_once(url: str, payload: dict, api_key: str, timeout: int = 45) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        raise _http_error(exc.code, raw) from exc
    except urllib.error.URLError as exc:
        raise AIError("网络连不上，检查网络或 VPN", f"{exc}") from exc
    except TimeoutError as exc:
        raise AIError("等了太久没响应，检查网络或 VPN", f"{exc}") from exc
    except json.JSONDecodeError as exc:
        raise AIError("返回的不是 JSON", f"{exc}") from exc


def _post_json(url: str, payload: dict, api_key: str, timeout: int = 45) -> dict:
    """发请求；遇到 429/5xx 自动重试两次，仍然不行才把错误抛给界面。"""
    last: AIError | None = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return _post_once(url, payload, api_key, timeout)
        except AIError as exc:
            last = exc
            if exc.status not in RETRY_STATUS or attempt >= len(RETRY_DELAYS):
                break
            time.sleep(RETRY_DELAYS[attempt])
    if last is None:  # 理论上不会发生
        raise AIError("请求失败")
    raise _friendly_error(last)


def _stream_once(
    url: str,
    payload: dict,
    api_key: str,
    timeout: int = 60,
    on_delta=None,
) -> dict:
    """流式发请求：边收边把「累计文本」通过 on_delta 报给界面。

    返回和普通响应同形的 dict：{"choices": [{"message": {...}}], "usage": ..., "model": ...}，
    这样后面的 _finalize / _note_usage 不用分叉。
    """
    body_payload = dict(payload)
    body_payload["stream"] = True
    # 不加 include_usage，最后一块就没有 usage，花费统计会静默停摆
    body_payload["stream_options"] = {"include_usage": True}
    body = json.dumps(body_payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    parts: list[str] = []
    usage: dict = {}
    model = str(payload.get("model") or "")
    tool_calls: dict[int, dict] = {}
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            for raw_line in response:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                chunk_text = line[5:].strip()
                if chunk_text == "[DONE]":
                    break
                try:
                    chunk = json.loads(chunk_text)
                except json.JSONDecodeError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get("model"):
                    model = str(chunk["model"])
                if isinstance(chunk.get("usage"), dict):
                    usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    parts.append(piece)
                    if on_delta is not None:
                        on_delta("".join(parts))
                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    try:
                        index = int(tc.get("index") or 0)
                    except (TypeError, ValueError):
                        index = 0
                    slot = tool_calls.setdefault(
                        index,
                        {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    function = tc.get("function") or {}
                    if function.get("name"):
                        slot["function"]["name"] += function["name"]
                    if function.get("arguments"):
                        slot["function"]["arguments"] += function["arguments"]
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        raise _http_error(exc.code, raw) from exc
    except urllib.error.URLError as exc:
        raise AIError("网络连不上，检查网络或 VPN", f"{exc}") from exc
    except TimeoutError as exc:
        raise AIError("等了太久没响应，检查网络或 VPN", f"{exc}") from exc
    message: dict = {"role": "assistant", "content": "".join(parts)}
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    return {"choices": [{"message": message}], "usage": usage, "model": model}


def _stream_json(
    url: str,
    payload: dict,
    api_key: str,
    timeout: int = 60,
    on_delta=None,
) -> dict:
    """流式 + 重试：还没吐出任何文字时，429/5xx 照旧自动重试；
    已经开始显示文字了就不再重试（否则用户会看到同一句话重复两遍）。"""
    last: AIError | None = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        emitted = {"flag": False}

        def watch(text: str) -> None:
            emitted["flag"] = True
            if on_delta is not None:
                on_delta(text)

        try:
            return _stream_once(url, payload, api_key, timeout, watch)
        except AIError as exc:
            last = exc
            if emitted["flag"] or exc.status not in RETRY_STATUS or attempt >= len(RETRY_DELAYS):
                break
            time.sleep(RETRY_DELAYS[attempt])
    if last is None:
        raise AIError("请求失败")
    raise _friendly_error(last)


def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start:end + 1])
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}
    return {}


def _normalize_items(data: dict, today: date) -> list[dict]:
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return []
    items: list[dict] = []
    seen: set[tuple] = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        try:
            amount = round(float(raw.get("amount") or 0), 2)
        except (TypeError, ValueError):
            continue
        if amount <= 0:
            continue
        kind = "income" if str(raw.get("type", "")).lower() == "income" else "expense"
        category = str(raw.get("category") or "").strip()
        if category not in CATEGORIES:
            category = "红包" if kind == "income" else "其他"
        date_text = str(raw.get("date") or "").strip()
        try:
            datetime.strptime(date_text, "%Y-%m-%d")
        except ValueError:
            date_text = today.isoformat()
        key = (kind, amount, category, str(raw.get("note") or "").strip()[:24], date_text)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            {
                "type": kind,
                "amount": amount,
                "category": category,
                "note": str(raw.get("note") or "").strip()[:24],
                "date": date_text,
            }
        )
    return items


def _draft_key(item: dict) -> tuple:
    return (
        item.get("type") or "expense",
        round(float(item.get("amount") or 0), 2),
        item.get("category") or "其他",
        str(item.get("note") or ""),
        str(item.get("date") or ""),
    )


def _merge_draft_items(first: list[dict], second: list[dict]) -> list[dict]:
    """合并两批账目草稿，按 _draft_key 去重，保持先后顺序。"""
    merged: list[dict] = []
    seen: set[tuple] = set()
    for item in list(first or []) + list(second or []):
        key = _draft_key(item)
        if key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def record_messages(text: str, history: list[dict] | None, today: date) -> list[dict]:
    """记账请求的消息列表：system + 最近几轮 + 本轮（带日期）。

    记账模式只认 JSON，所以 system 用 SYSTEM_PROMPT，不用角色卡；
    1a-2 的「自由聊天」会走 ChatController.build_messages(json_only=False)。
    """
    user_text = (
        f"{text}\n\n今天是 {today.isoformat()}（{WEEKDAYS[today.weekday()]}）。"
        "请按规定 JSON 输出。"
    )
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    for turn in history or []:
        role = turn.get("role")
        content = (turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_text})
    return messages


def ai_parse(
    text: str,
    settings: dict,
    today: date | None = None,
    history: list[dict] | None = None,
) -> list[dict]:
    today = today or date.today()
    api_key = (settings.get("api_key") or "").strip()
    if not api_key:
        raise AIError("还没填 API Key，点右上角齿轮去填一个")
    base_url = (settings.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    model = (settings.get("model") or DEFAULT_MODEL).strip()
    payload = {
        "model": model,
        "messages": record_messages(text, history, today),
        "temperature": 0,
        "max_tokens": int(settings.get("max_tokens") or 512),
        "thinking": {"type": "disabled"},
        "response_format": {"type": "json_object"},
    }
    url = f"{base_url}/chat/completions"
    try:
        data = _post_json(url, payload, api_key)
    except AIError as exc:
        message = str(exc)
        detail = exc.detail
        if "response_format" in detail or "json" in detail.lower():
            payload.pop("response_format", None)
            try:
                data = _post_json(url, payload, api_key)
            except AIError:
                raise exc
        else:
            raise AIError(message, detail) from exc
    content = ""
    try:
        content = data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise AIError("返回格式不对", json.dumps(data, ensure_ascii=False)[:600])
    try:
        record_call(data, settings)
    except Exception:  # noqa: BLE001 - 花费记账失败不影响结果
        pass
    parsed = _extract_json(content)
    items = _normalize_items(parsed, today)
    if not items:
        raise AIError("这句话里没认出金额", content[:600] or json.dumps(data, ensure_ascii=False)[:600])
    return items


def _try_json_items(content: str, today: date) -> list[dict]:
    """内容像 JSON 就试着拆出账目；不像或拆不出来都返回空列表（当作聊天）。"""
    stripped = (content or "").strip()
    if not stripped.startswith("{") and not stripped.startswith("```"):
        return []
    try:
        return _normalize_items(_extract_json(stripped), today)
    except Exception:  # noqa: BLE001 - 解析失败一律当聊天
        return []


QUERY_TOOL = {
    "type": "function",
    "function": {
        "name": "query_records",
        "description": "查账本。用户问某段时间、某个分类花了多少，或者问某笔钱花在哪时调用。",
        "parameters": {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "开始日期 YYYY-MM-DD，可空"},
                "end": {"type": "string", "description": "结束日期 YYYY-MM-DD，可空"},
                "category": {"type": "string", "description": "分类，可空"},
                "keyword": {"type": "string", "description": "备注里的关键词，可空"},
                "limit": {"type": "integer", "description": "最多返回几条，默认 20，最多 50"},
            },
        },
    },
}


MEMORY_TOOL = {
    "type": "function",
    "function": {
        "name": "remember",
        "description": "记住关于用户的一件长期有用的事（计划、习惯、称呼、重要日子）。只在用户透露了这类信息时调用，不要记一次性的账目。",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "一句话，主语是用户，比如「下个月要交房租 2800」"},
            },
            "required": ["text"],
        },
    },
}


ADD_TOOL = {
    "type": "function",
    "function": {
        "name": "add_records",
        "description": (
            "把用户这句话里要记的账整理成草稿，界面上会显示草稿卡，用户点「保存」后才真正入账。"
            "用于混合意图（既记账又问账/问别的事），或模型想通过工具而不是 JSON 记账时。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "要记的账目，一笔一个；今天日期见用户消息末尾",
                    "items": {
                        "type": "object",
                        "properties": {
                            "type": {"type": "string", "enum": ["expense", "income"]},
                            "amount": {"type": "number", "description": "正数，不带货币符号"},
                            "category": {"type": "string", "enum": CATEGORIES},
                            "note": {"type": "string", "description": "不超过 8 个字的备注，可空"},
                            "date": {"type": "string", "description": "YYYY-MM-DD，没说就用今天"},
                        },
                        "required": ["amount"],
                    },
                },
            },
            "required": ["items"],
        },
    },
}


def query_records(
    records: list[dict],
    start: str | None = None,
    end: str | None = None,
    category: str | None = None,
    keyword: str | None = None,
    limit: int | str | None = 20,
) -> list[dict]:
    """按日期区间、分类、关键词过滤账目，新的在前。"""
    rows = []
    for row in records or []:
        day = (row.get("date") or "")[:10]
        if start and day < str(start)[:10]:
            continue
        if end and day > str(end)[:10]:
            continue
        if category and category not in ("", "全部") and (row.get("category") or "") != category:
            continue
        if keyword:
            hay = f"{row.get('note') or ''} {row.get('category') or ''}"
            if str(keyword) not in hay:
                continue
        rows.append(row)
    rows.sort(key=lambda r: ((r.get("date") or ""), r.get("created") or 0), reverse=True)
    try:
        count = max(1, min(int(limit or 20), 50))
    except (TypeError, ValueError):
        count = 20
    return rows[:count]


def query_summary(rows: list[dict]) -> dict:
    """把查到的账目压成模型看得懂的摘要，避免它自己算错。"""
    expense = 0.0
    income = 0.0
    by_category: dict[str, float] = {}
    for row in rows:
        amount = float(row.get("amount") or 0)
        if row.get("type") == "income":
            income += amount
        else:
            expense += amount
            name = row.get("category") or "未分类"
            by_category[name] = round(by_category.get(name, 0.0) + amount, 2)
    categories = [
        {"category": name, "amount": amount}
        for name, amount in sorted(by_category.items(), key=lambda kv: -kv[1])
    ]
    return {
        "count": len(rows),
        "expense": round(expense, 2),
        "income": round(income, 2),
        "by_category": categories,
        "items": [
            {
                "date": row.get("date"),
                "type": row.get("type"),
                "amount": row.get("amount"),
                "category": row.get("category") or "未分类",
                "note": row.get("note") or "",
            }
            for row in rows[:20]
        ],
    }


def _api_context(settings: dict) -> tuple[str, str, str, str]:
    api_key = (settings.get("api_key") or "").strip()
    if not api_key:
        raise AIError("还没填 API Key，点右上角齿轮去填一个")
    base_url = (settings.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    model = (settings.get("chat_model") or settings.get("model") or DEFAULT_MODEL).strip()
    persona = (settings.get("persona") or DEFAULT_PERSONA).strip()
    return api_key, base_url, model, persona


def chat_messages(
    text: str,
    settings: dict,
    today: date,
    history: list[dict] | None = None,
) -> list[dict]:
    """system(角色卡+聊天规则+记忆) + 历史 + 本轮（注明今天几号）。"""
    api_key, base_url, model, persona = _api_context(settings)
    system = f"{persona}\n\n{CHAT_SYSTEM_PROMPT}"
    lines = memory_lines(settings, text)
    if lines:
        system += "\n\n你记得关于用户的事（自然地用，不要逐条复述）：\n" + "\n".join(lines)
    messages = [{"role": "system", "content": system}]
    for turn in history or []:
        role = turn.get("role")
        content = (turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append(
        {"role": "user", "content": f"{text}\n\n今天是 {today.isoformat()}（{WEEKDAYS[today.weekday()]}）。"}
    )
    return messages


def _finalize(content: str, data: dict, today: date) -> tuple[str, list[dict]]:
    """把模型的最后一段输出归成 (聊天文字, 账目)。"""
    items = _try_json_items(content, today)
    if items:
        return "", items
    stripped = (content or "").strip()
    if stripped.startswith("{") or stripped.startswith("```"):
        raise AIError("这句话里没认出金额", stripped[:600])
    if not stripped:
        raise AIError("模型没说话", json.dumps(data, ensure_ascii=False)[:600])
    return stripped, []


_DRAFT_CLAIM_RE = re.compile(r"草稿|拆出|入账|记上|记好|记下|记了|点保存")
_AMOUNT_HINT_RE = re.compile(r"\d|[零一二两三四五六七八九十百千万]+(?:块|元|毛|角|分|钱)")


def recover_missing_draft(
    text: str,
    reply: str,
    settings: dict,
    history: list[dict] | None = None,
    today: date | None = None,
) -> list[dict]:
    """模型嘴上说「草稿好了」却没真的产出账目时，用纯记账接口兜底解析一次。"""
    if not _DRAFT_CLAIM_RE.search(reply or ""):
        return []
    if not _AMOUNT_HINT_RE.search(text or ""):
        return []
    try:
        return ai_parse(text, settings, today=today or date.today(), history=history)
    except Exception:  # noqa: BLE001 - 兜底失败就当普通聊天
        return []


def ai_chat(
    text: str,
    settings: dict,
    today: date | None = None,
    history: list[dict] | None = None,
) -> tuple[str, list[dict]]:
    """一句输入 → (回复文字, 账目列表)；不查账、不带工具。"""
    today = today or date.today()
    api_key, base_url, model, persona = _api_context(settings)
    payload = {
        "model": model,
        "messages": chat_messages(text, settings, today, history),
        "temperature": float(settings.get("temperature_chat") or 0.7),
        "max_tokens": int(settings.get("max_tokens") or 512),
        "thinking": {"type": "disabled"},
    }
    data = _post_json(f"{base_url}/chat/completions", payload, api_key)
    try:
        content = data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise AIError("返回格式不对", json.dumps(data, ensure_ascii=False)[:600])
    return _finalize(content, data, today)


# ---------------------------------------------------------------- 花费
# 每次请求按官方单价折算成钱，逐月累计；只在超过用户设的阈值时提醒一次。

USAGE_FILE = os.path.join(DATA_DIR, "usage.json")

PRICING = {
    "deepseek-flash": {"in": 1.0, "hit": 0.2, "out": 4.0},
    "deepseek-v4-pro": {"in": 4.5, "hit": 0.45, "out": 13.5},
}
DEFAULT_PRICE = {"in": 1.0, "hit": 0.2, "out": 4.0}


def load_usage() -> dict:
    raw = load_json(USAGE_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    return {
        "month": str(raw.get("month") or ""),
        "total": float(raw.get("total") or 0.0),
        "count": int(raw.get("count") or 0),
        "alerts": dict(raw.get("alerts") or {}),
    }


def save_usage(state: dict) -> None:
    save_json(USAGE_FILE, state)


def _fmt_money(value: float) -> str:
    """阈值可能是 0.002 这种小钱，按实际大小决定保留几位。"""
    if value >= 1:
        return f"{value:.2f}"
    if value >= 0.01:
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return f"{value:.4f}".rstrip("0").rstrip(".")


def usage_hint(state: dict) -> str:
    """设置页里那行小字：本月用了几次、花了多少。"""
    month = date.today().strftime("%Y-%m")
    if state.get("month") != month or not state.get("count"):
        return "本月用量：还没有记录（每次回复按 token 折算约 ¥0.001～0.01）"
    return f"本月用量：{state['count']} 次 · ¥{state['total']:.3f}"


def call_cost(model: str, usage: dict) -> float:
    """按 token 用量折算成人民币。"""
    price = PRICING.get((model or "").strip(), DEFAULT_PRICE)
    prompt = float(usage.get("prompt_tokens") or 0)
    hit = float(usage.get("prompt_cache_hit_tokens") or 0)
    miss = max(0.0, prompt - hit)
    completion = float(usage.get("completion_tokens") or 0)
    return (miss * price["in"] + hit * price["hit"] + completion * price["out"]) / 1_000_000


def record_call(data: dict, settings: dict) -> dict:
    """记一次调用的花费，返回 {cost, month_total, alert}；alert 为空表示不打扰。"""
    usage = (data or {}).get("usage") or {}
    state = load_usage()
    if not usage:
        return {"cost": 0.0, "month_total": state["total"], "alert": ""}
    model = str((data or {}).get("model") or settings.get("chat_model") or settings.get("model") or DEFAULT_MODEL)
    cost = call_cost(model, usage)
    today = date.today()
    month_key = today.strftime("%Y-%m")
    if state["month"] != month_key:
        state = {"month": month_key, "total": 0.0, "count": 0, "alerts": {}}
    total = round(state["total"] + cost, 6)
    state["total"] = total
    state["count"] += 1

    keep_from = (today - timedelta(days=3)).isoformat()
    alerts = {k: v for k, v in state["alerts"].items() if k >= keep_from}
    day_key = today.isoformat()
    fired = alerts.get(day_key) or []

    message = ""
    single = float(settings.get("alert_single") or 0)
    monthly = float(settings.get("alert_month") or 0)
    if single > 0 and cost > single and "single" not in fired:
        message = f"这次回复花了 ¥{cost:.3f}，超过你设的 ¥{_fmt_money(single)}。"
        fired.append("single")
    if monthly > 0 and total > monthly and "month" not in fired:
        message += ("另外，" if message else "") + f"这个月累计 ¥{total:.3f}，超过你设的 ¥{_fmt_money(monthly)}。"
        fired.append("month")
    alerts[day_key] = fired
    state["alerts"] = alerts
    save_usage(state)
    return {"cost": cost, "month_total": total, "alert": message}


def _note_usage(data: dict, settings: dict, on_usage) -> None:
    if on_usage is None:
        return
    try:
        info = record_call(data, settings)
    except Exception:  # noqa: BLE001 - 记账失败不该影响对话
        return
    if info.get("alert"):
        on_usage(info)


def ai_ask(
    text: str,
    settings: dict,
    records: list[dict],
    today: date | None = None,
    history: list[dict] | None = None,
    on_usage=None,
    on_delta=None,
) -> tuple[str, list[dict]]:
    """带 query_records 工具的对话：模型可以主动查账再回答。

    - 最多往返 3 轮工具，之后强制收尾（不再给工具）
    - 给了 on_delta 就是流式：每收到一段文字回调一次（参数是累计文本）
    - 模型在写账目 JSON（以 { 或 ``` 开头）时不往气泡里吐，免得用户看到一堆符号
    """
    today = today or date.today()
    api_key, base_url, model, persona = _api_context(settings)
    messages = chat_messages(text, settings, today, history)
    payload = {
        "model": model,
        "messages": messages,
        "temperature": float(settings.get("temperature_chat") or 0.7),
        "max_tokens": int(settings.get("max_tokens") or 512),
        "thinking": {"type": "disabled"},
        "tools": [ADD_TOOL, QUERY_TOOL]
        + ([MEMORY_TOOL] if settings.get("memory_enabled", True) else []),
        "tool_choice": "auto",
    }
    url = f"{base_url}/chat/completions"

    def ask(current: dict) -> dict:
        """流式/非流式在这里分叉，其余逻辑共用。"""
        if on_delta is None:
            return _post_json(url, current, api_key)
        mode = {"seen": ""}

        def emit(cumulative: str) -> None:
            stripped = cumulative.lstrip()
            if not stripped:
                return
            if not mode["seen"]:
                if stripped.startswith("{") or stripped.startswith("```"):
                    mode["seen"] = "json"
                    return
                mode["seen"] = "chat"
            if mode["seen"] == "chat":
                on_delta(cumulative)

        return _stream_json(url, current, api_key, on_delta=emit)

    added: list[dict] = []
    for _round in range(3):
        data = ask(payload)
        _note_usage(data, settings, on_usage)
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise AIError("返回格式不对", json.dumps(data, ensure_ascii=False)[:600])
        calls = message.get("tool_calls") or []
        if not calls:
            content = message.get("content") or ""
            if added and not content.strip():
                return "草稿准备好了，点下面的「保存」就记上。", added
            reply, items = _finalize(content, data, today)
            return reply, _merge_draft_items(added, items)
        messages.append(
            {
                "role": "assistant",
                "content": message.get("content") or "",
                "tool_calls": calls,
            }
        )
        for call in calls:
            function = call.get("function") or {}
            name = function.get("name") or ""
            try:
                args = json.loads(function.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            if name == "query_records":
                rows = query_records(
                    records,
                    start=args.get("start"),
                    end=args.get("end"),
                    category=args.get("category"),
                    keyword=args.get("keyword"),
                    limit=args.get("limit"),
                )
                result = query_summary(rows)
            elif name == "remember":
                result = remember(args.get("text") or "")
            elif name == "add_records":
                new_items = _normalize_items({"items": args.get("items")}, today)
                if not new_items:
                    result = {
                        "ok": False,
                        "error": "没有可用的账目（金额必须大于 0），请按用户原话重新调用 add_records",
                    }
                else:
                    added = _merge_draft_items(added, new_items)
                    result = {"ok": True, "count": len(new_items), "items": new_items}
            else:
                result = {"error": f"没有这个工具：{name}"}
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id") or name,
                    "content": json.dumps(result, ensure_ascii=False)[:1500],
                }
            )
        payload["messages"] = messages
    payload.pop("tools", None)
    payload.pop("tool_choice", None)
    data = ask(payload)
    _note_usage(data, settings, on_usage)
    try:
        content = data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise AIError("返回格式不对", json.dumps(data, ensure_ascii=False)[:600])
    reply, items = _finalize(content, data, today)
    return reply, _merge_draft_items(added, items)


def test_key(settings: dict) -> str:
    api_key = (settings.get("api_key") or "").strip()
    if not api_key:
        raise AIError("Key 是空的")
    base_url = (settings.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    model = (settings.get("model") or DEFAULT_MODEL).strip()
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "回复 ok"}],
        "max_tokens": 4,
        "thinking": {"type": "disabled"},
    }
    data = _post_json(f"{base_url}/chat/completions", payload, api_key, timeout=20)
    try:
        return data["choices"][0]["message"]["content"].strip()
    except Exception:
        return "连接正常"


# ---------------------------------------------------------------- 会话消息


@dataclass
class Msg:
    role: str = "user"           # user / ai / error
    text: str = ""
    items: list = field(default_factory=list)
    detail: str = ""
    retry: str = ""
    saved: bool = False
    pending: bool = False
    ts: str = ""
    kind: str = ""               # 留空则自动判断：user / pending / error / records / chat

    @property
    def resolved_kind(self) -> str:
        """气泡类型。显式指定优先，否则按 role/pending/items 推断。"""
        if self.kind:
            return self.kind
        if self.role == "user":
            return "user"
        if self.pending:
            return "pending"
        if self.role == "error":
            return "error"
        if self.items:
            return "records"
        return "chat"

    def to_dict(self) -> dict:
        return {
            "role": self.role,
            "text": self.text,
            "items": self.items,
            "detail": self.detail,
            "retry": self.retry,
            "saved": self.saved,
            "ts": self.ts,
            "kind": self.kind,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Msg":
        return cls(
            role=str(data.get("role") or "user"),
            text=str(data.get("text") or ""),
            items=list(data.get("items") or []),
            detail=str(data.get("detail") or ""),
            retry=str(data.get("retry") or ""),
            saved=bool(data.get("saved")),
            ts=str(data.get("ts") or ""),
            kind=str(data.get("kind") or ""),
        )


# ---------------------------------------------------------------- 存储动作
# 模块级函数：只跟文件打交道，不碰界面。App 和视图类都通过它们读写数据。


def load_records() -> list[dict]:
    """读账本；1.x 的裸数组会顺手升级成 {schema, records} 再写回。"""
    raw = load_json(RECORDS_FILE, {})
    if isinstance(raw, list):
        records = [r for r in raw if isinstance(r, dict)]
        save_json(RECORDS_FILE, {"schema": DATA_SCHEMA, "records": records})
        return records
    if isinstance(raw, dict) and isinstance(raw.get("records"), list):
        return [r for r in raw["records"] if isinstance(r, dict)]
    return []


def save_records(records: list[dict]) -> None:
    save_json(RECORDS_FILE, {"schema": DATA_SCHEMA, "records": records})


def load_settings() -> dict:
    raw = load_json(SETTINGS_FILE, {})
    return {**DEFAULT_SETTINGS, **(raw if isinstance(raw, dict) else {})}


def save_settings(settings: dict) -> None:
    save_json(SETTINGS_FILE, settings)


def load_chat() -> list:
    raw = load_json(CHAT_FILE, {"messages": []})
    raw_msgs = raw.get("messages") if isinstance(raw, dict) else []
    return [Msg.from_dict(m) for m in (raw_msgs or [])][-2:]


def save_chat(messages: list) -> None:
    save_json(CHAT_FILE, {"messages": [m.to_dict() for m in messages[-2:]]})


def save_partial_chat(messages: list) -> None:
    """中途落盘用：空的「正在想…」占位不写；已经收到的半截文本按聊天内容存下来。"""
    keep = [m for m in messages if not (m.pending and not m.text)]
    save_chat(keep)


def trim_messages(messages: list, limit: int = 200) -> list:
    return messages[-limit:]


def load_backup_time() -> str:
    raw = load_json(BACKUP_FILE, {})
    return str(raw.get("exported_at") or "") if isinstance(raw, dict) else ""


def write_backup(records: list[dict], messages: list) -> str:
    """写一份自动备份，返回备份时间。

    注意：backup.json 每次保存都会被覆盖，它只代表「现在的状态」，不能当历史备份用。
    真正的历史靠下面的快照（只增不覆盖）。
    """
    payload = records_payload(records)
    payload["chat"] = [m.to_dict() for m in messages[-2:]]
    save_json(BACKUP_FILE, payload)
    snapshot_daily(records, messages)
    return payload["exported_at"]


def backup_hint(exported_at: str) -> str:
    if not exported_at:
        return "还没有保存过"
    return f"上次保存：{exported_at.replace('T', ' ')[:16]}"


# ---------------------------------------------------------------- 快照
# backup.json 会被覆盖，快照不会：每个文件带时间戳，只增不覆盖。
# 用处：误清空 / 误删之后能回到之前某一天；设置页 F 组可以查看和恢复。


def save_snapshot(records: list[dict], messages: list, reason: str = "手动") -> str:
    """把当前账本另存成一个带时间戳的文件，返回完整路径；失败返回空串。"""
    try:
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    except OSError:
        return ""
    payload = records_payload(records)
    payload["snapshot"] = {"reason": reason, "chat_count": len(messages or [])}
    payload["chat"] = [m.to_dict() for m in (messages or [])[-2:]]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(SNAPSHOT_DIR, f"爽记-{reason}-{stamp}.json")
    index = 2
    while os.path.exists(path):
        path = os.path.join(SNAPSHOT_DIR, f"爽记-{reason}-{stamp}-{index}.json")
        index += 1
    try:
        save_json(path, payload)
    except OSError:
        return ""
    _prune_snapshots()
    return path


def snapshot_daily(records: list[dict], messages: list) -> str:
    """每天第一次保存时留一份「当天快照」，同一天不重复写。"""
    if not records:
        return ""
    path = os.path.join(SNAPSHOT_DIR, f"爽记-自动-{date.today():%Y%m%d}.json")
    if os.path.exists(path):
        return ""
    try:
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        payload = records_payload(records)
        payload["snapshot"] = {"reason": "自动", "chat_count": len(messages or [])}
        save_json(path, payload)
    except OSError:
        return ""
    _prune_snapshots()
    return path


def snapshot_rows() -> list[dict]:
    """列出快照，新的在前：[{path, name, when, count, reason, mtime}]"""
    rows = []
    try:
        names = sorted(os.listdir(SNAPSHOT_DIR), reverse=True)
    except OSError:
        return rows
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(SNAPSHOT_DIR, name)
        raw = load_json(path, None)
        if not isinstance(raw, dict):
            continue
        rows.append(
            {
                "path": path,
                "name": name,
                "when": str(raw.get("exported_at") or "")[:16].replace("T", " "),
                "count": len(raw.get("records") or []),
                "reason": str((raw.get("snapshot") or {}).get("reason") or ""),
                "mtime": os.path.getmtime(path),
            }
        )
    return rows


def read_snapshot(path: str) -> list[dict]:
    """读一个快照文件里的账目；格式不对返回空列表。"""
    items, err = normalize_imported(load_json(path, None))
    return [] if err else items


def _prune_snapshots() -> None:
    """自动快照按天留 14 份；清空前/手动快照留最近 30 份。"""
    daily, others = [], []
    for row in snapshot_rows():
        (daily if row["name"].startswith("爽记-自动-") else others).append(row)
    for rows, keep in ((daily, SNAPSHOT_DAY_KEEP), (others, SNAPSHOT_KEEP)):
        for row in rows[keep:]:
            try:
                os.remove(row["path"])
            except OSError:
                pass


# ---------------------------------------------------------------- 记忆
# 只存「值得长期记住的一句话」，每轮按条数上限带进 prompt；不存原始聊天记录。


def load_memory() -> list[dict]:
    raw = load_json(MEMORY_FILE, [])
    if isinstance(raw, dict):
        raw = raw.get("items") or []
    return [row for row in raw if isinstance(row, dict) and (row.get("text") or "").strip()]


def save_memory(entries: list[dict]) -> None:
    """档案最多留 200 条，摘要最多留 20 段。"""
    facts = [row for row in entries if row.get("kind", "fact") == "fact"][-200:]
    digests = [row for row in entries if row.get("kind") == "digest"][-20:]
    save_json(MEMORY_FILE, facts + digests)


def remember(text: str, settings: dict | None = None) -> dict:
    """记下一句话；完全重复的不重复记。"""
    text = (text or "").strip()[:120]
    if not text:
        return {"ok": False, "reason": "空内容"}
    entries = load_memory()
    if any((row.get("text") or "").strip() == text for row in entries):
        return {"ok": True, "duplicate": True}
    entries.append(
        {
            "id": uuid.uuid4().hex[:8],
            "text": text,
            "created": datetime.now().isoformat(timespec="seconds"),
        }
    )
    save_memory(entries)
    return {"ok": True}


# 检索用的虚词：去掉这些，避免「今天怎么样」「我们那个」随便命中旧摘要。
_QUERY_STOP_CHARS = frozenset("的了吗呢吧啊呀哦嗯嘛么着过地得们这那哪谁啥咋")
_QUERY_STOP_GRAMS = frozenset({
    "我们", "你们", "他们", "她们", "它们", "咱们", "自己", "这个", "那个", "这些", "那些",
    "什么", "怎么", "怎样", "哪里", "哪个", "多少", "几笔", "为什么", "怎么样",
    "可以", "就是", "还是", "不过", "因为", "所以", "然后", "已经", "没有", "一个",
    "不会", "不是", "的话", "现在", "今天", "明天", "昨天", "最近", "一点", "一下",
    "感觉", "觉得", "知道", "时候", "比较", "应该", "可能", "但是", "如果", "而且",
    "或者", "还有", "是不是", "能不能", "要不要", "会不会", "我想", "我要", "帮我",
    "给我", "请问", "主要", "大概", "好像", "有点", "一直", "其实", "真的", "非常",
    "特别", "只是", "于是", "因此", "虽然", "尽管", "只要", "只有", "除了", "关于",
    "对于", "通过", "根据", "按照", "由于", "为了", "以及",
})


def _query_grams(text: str) -> set[str]:
    """把一句话切成有意义的片段：按标点/空白分段、去掉虚词，再取相邻两字。

    没有分词依赖，只是比原来「整句忽略空格直接切」少了很多假匹配：
    「我们 今天」不会再拼出「们今」这种跨词碎片；单独一个实词（比如「猫」）也会保留。
    """
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", " ", (text or "").lower())
    grams: set[str] = set()
    for segment in cleaned.split():
        if len(segment) == 1:
            if segment not in _QUERY_STOP_CHARS:
                grams.add(segment)
            continue
        for i in range(len(segment) - 1):
            gram = segment[i:i + 2]
            if gram in _QUERY_STOP_GRAMS:
                continue
            if any(ch in _QUERY_STOP_CHARS for ch in gram):
                continue
            grams.add(gram)
    return grams


def memory_lines(settings: dict, query: str = "") -> list[str]:
    """拼成 system 里的几行：档案若干条 + 最近一段摘要 + 跟本轮话题相关的旧摘要。"""
    if not settings.get("memory_enabled", True):
        return []
    entries = load_memory()
    limit = int(settings.get("profile_limit") or 20)
    facts = [row for row in entries if row.get("kind", "fact") == "fact"]
    digests = [row for row in entries if row.get("kind") == "digest"]
    lines = [f"- {row['text']}" for row in facts[-max(1, limit):]]
    if digests:
        lines.append(f"（最近的聊天摘要）{digests[-1].get('text') or ''}")
        grams = _query_grams(query)
        if grams:
            # 两字片段算 2 分、单字算 1 分；查询里有多个片段时至少命中 2 分才算相关，
            # 只有一个片段（如「猫」）时命中 1 次也算。
            threshold = 1 if len(grams) == 1 else 2
            scored: list[tuple[int, dict]] = []
            for row in digests[:-1]:
                text = str(row.get("text") or "").lower()
                hits = [g for g in grams if g in text]
                score = sum(2 if len(g) >= 2 else 1 for g in hits)
                if score >= threshold:
                    scored.append((score, row))
            scored.sort(key=lambda kv: (kv[0], str(kv[1].get("created") or "")), reverse=True)
            for _score, row in scored[:2]:
                lines.append(f"（相关的旧摘要）{row.get('text') or ''}")
    return lines


DIGEST_PROMPT = (
    "把下面几轮聊天压缩成一段中文备忘。只保留以后还用得上的：计划、偏好、习惯、"
    "重要的人和事、以及当时的状态。不要评价，不要罗列账目数字，不要写「用户说」这类转述。"
)


def summarize_recent(messages: list, settings: dict) -> dict | None:
    """从上次摘要之后算起，够轮数就生成一段摘要；不够或失败返回 None。"""
    if not settings.get("memory_enabled", True):
        return None
    every = max(2, int(settings.get("summary_every") or 12))
    entries = load_memory()
    digests = [row for row in entries if row.get("kind") == "digest"]
    cutoff = (digests[-1].get("created") or "") if digests else ""
    recent = [
        msg
        for msg in messages
        if msg.resolved_kind in ("user", "chat")
        and msg.text.strip()
        and (msg.ts or "") > cutoff
    ]
    user_turns = [msg for msg in recent if msg.resolved_kind == "user"]
    if len(user_turns) < every:
        return None

    lines = []
    for msg in recent[-40:]:
        who = "我" if msg.resolved_kind == "user" else "它"
        lines.append(f"{who}：{msg.text.strip()[:120]}")
    limit_chars = max(40, int(settings.get("summary_len") or 200))

    api_key, base_url, model, persona = _api_context(settings)
    payload = {
        "model": settings.get("model") or model,
        "messages": [
            {
                "role": "system",
                "content": DIGEST_PROMPT + f"不超过 {limit_chars} 字，直接给正文。",
            },
            {"role": "user", "content": "\n".join(lines)},
        ],
        "temperature": 0.3,
        "max_tokens": min(300, int(settings.get("max_tokens") or 512)),
        "thinking": {"type": "disabled"},
    }
    data = _post_json(f"{base_url}/chat/completions", payload, api_key)
    try:
        record_call(data, settings)
    except Exception:  # noqa: BLE001 - 记账失败不影响摘要
        pass
    try:
        summary = (data["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError):
        return None
    if not summary:
        return None

    stamps = [msg.ts for msg in recent if msg.ts]
    entry = {
        "id": uuid.uuid4().hex[:8],
        "kind": "digest",
        "text": summary[:limit_chars],
        "range": f"{stamps[0][:16]}~{stamps[-1][:16]}" if stamps else "",
        "created": datetime.now().isoformat(timespec="seconds"),
        "turns": len(user_turns),
    }
    entries.append(entry)
    save_memory(entries)
    return entry


def forget_memory(entry_id: str) -> bool:
    """删掉一条记忆；找不到就返回 False。"""
    entries = load_memory()
    kept = [row for row in entries if row.get("id") != entry_id]
    if len(kept) == len(entries):
        return False
    save_memory(kept)
    return True


def clear_memory() -> int:
    """清空全部记忆，返回清掉了几条。"""
    count = len(load_memory())
    save_memory([])
    return count


def apply_import(records: list[dict], items: list[dict], merge: bool) -> list[dict]:
    """合并（按 id 去重）或覆盖，返回新的账本列表。"""
    if not merge:
        return list(items)
    known = {r.get("id") for r in records}
    merged = list(records)
    for item in items:
        if item.get("id") in known:
            continue
        known.add(item.get("id"))
        merged.append(item)
    return merged


# ---------------------------------------------------------------- 会话（3.0）
# 约定：一轮对话「发什么、收到后怎么变成消息」都由这里决定，
# 视图只负责把 Msg 画出来。现在是骨架：只组装 prompt、不发起请求，
# 1a 步再把 ask() 接上网络与工具。


# ---------------------------------------------------------------- 主动消息
# 到点说一句；模板不花钱，一天最多 2 次，同一天同一个点只触发一次。

PROACTIVE_FILE = os.path.join(DATA_DIR, "proactive.json")

PROACTIVE_TEMPLATES = [
    "今天还没记账，晚上要花的那笔别忘了。",
    "账本挺安静的，今天有要记的吗？",
    "这个点提醒你一下：该记账了。",
]


def load_proactive() -> dict:
    raw = load_json(PROACTIVE_FILE, {})
    if not isinstance(raw, dict):
        raw = {}
    return {
        "date": str(raw.get("date") or ""),
        "fired": list(raw.get("fired") or []),
        "count": int(raw.get("count") or 0),
    }


def save_proactive(state: dict) -> None:
    save_json(PROACTIVE_FILE, state)


def parse_times(text: str) -> list[str]:
    """「9:00, 21:30」→ ['09:00', '21:30']；写错的部分直接忽略。"""
    times = []
    for part in str(text or "").replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        hour_text, _sep, minute_text = part.partition(":")
        try:
            hour = int(hour_text)
            minute = int(minute_text or 0)
        except ValueError:
            continue
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            times.append(f"{hour:02d}:{minute:02d}")
    return sorted(set(times))


def proactive_template_line(records: list[dict], day: str) -> str:
    """不花钱的本地模板句：按当天账本挑一句。day 是 YYYY-MM-DD。"""
    rows = [r for r in records if (r.get("date") or "")[:10] == day]
    if rows:
        totals: dict[str, float] = {}
        for row in rows:
            if row.get("type") == "income":
                continue
            name = row.get("category") or "未分类"
            totals[name] = round(totals.get(name, 0.0) + float(row.get("amount") or 0), 2)
        if totals:
            top = max(totals.items(), key=lambda kv: kv[1])[0]
            return f"今天记了 {len(rows)} 笔，{top}又占大头。"
        return f"今天记了 {len(rows)} 笔，挺齐整。"
    month = day[:7]
    spent = sum(
        float(r.get("amount") or 0)
        for r in records
        if (r.get("date") or "")[:7] == month and r.get("type") != "income"
    )
    if spent:
        return f"这几天没动静，这个月已经花了 ¥{spent:.0f}。"
    return PROACTIVE_TEMPLATES[0]


def proactive_due_clock(times: list[str], now: datetime, fired: list[str]) -> str:
    """到点且还没提醒过的时间；允许稍晚 5 分钟内补上（循环 45 秒检查一次不会漏）。"""
    for clock in times:
        if clock in fired:
            continue
        try:
            hour, minute = int(clock[:2]), int(clock[3:])
        except ValueError:
            continue
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        delta = (now - target).total_seconds()
        if 0 <= delta <= 300:
            return clock
    return ""


class Proactive:
    """到点主动说话：先按模板，用户选了「让模型写」才花 token。"""

    def __init__(self, app: "App"):
        self.app = app

    def due(self, now: datetime) -> str:
        settings = self.app.settings
        if not settings.get("proactive_enabled"):
            return ""
        times = parse_times(settings.get("proactive_time"))
        if not times:
            return ""
        today = now.strftime("%Y-%m-%d")
        state = load_proactive()
        if state["date"] != today:
            state = {"date": today, "fired": [], "count": 0}
        if state["count"] >= 2:
            return ""
        clock = proactive_due_clock(times, now, state["fired"])
        if not clock:
            return ""
        state["fired"].append(clock)
        if settings.get("proactive_skip_if_logged") and self.logged_today(today):
            save_proactive(state)
            return ""
        state["count"] += 1
        save_proactive(state)
        return self.line(today)

    def logged_today(self, today: str) -> bool:
        return any((row.get("date") or "")[:10] == today for row in self.app.records)

    def line(self, today: str) -> str:
        if self.app.settings.get("proactive_source") == "model":
            try:
                return self.model_line(today)
            except Exception:  # noqa: BLE001 - 模型不行就退回模板
                pass
        return self.template_line(today)

    def template_line(self, today: str) -> str:
        return proactive_template_line(self.app.records, today)

    def model_line(self, today: str, clock: str = "") -> str:
        settings = self.app.settings
        api_key, base_url, model, persona = _api_context(settings)
        count = len([r for r in self.app.records if (r.get("date") or "")[:10] == today])
        when = f"现在是 {clock}。" if clock else ""
        prompt = f"{when}现在提醒用户记账。只回一句话，不超过 20 个字，不要客套。今天是 {today}，今天已记 {count} 笔。"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": persona},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.8,
            "max_tokens": min(80, int(settings.get("max_tokens") or 512)),
            "thinking": {"type": "disabled"},
        }
        data = _post_json(f"{base_url}/chat/completions", payload, api_key)
        try:
            record_call(data, settings)
        except Exception:  # noqa: BLE001 - 花费记账失败不影响提醒
            pass
        line = (data["choices"][0]["message"].get("content") or "").strip()
        if not line:
            raise AIError("空回复")
        return line[:60]


# ---------------------------------------------------------------- 系统通知
# 打包版（手机/电脑）用 flet-notifications 把接下来几天的主动消息提前交给系统：
# App 退到后台或被关掉，到点系统也会弹通知。桌面开发版（python main.py）没有
# 这个扩展，照旧只用应用内提醒。规则与 Proactive 一致：每天最多 2 条、
# 「当天已记账就不提醒」在排程时判断。

NOTIFY_DAYS = 2            # 今天 + 明天
NOTIFY_ID_BASE = 30000000  # 系统通知 id 要 32 位整数；MMDDHHMM 加这个基数
NOTIFY_CACHE_FILE = os.path.join(DATA_DIR, "notify_cache.json")
NOTIFY_PLAN_FILE = os.path.join(DATA_DIR, "notify_plan.json")


def notify_available(page: ft.Page) -> bool:
    """当前环境会不会排系统通知：打包版（手机/电脑）才有扩展。"""
    if ftn is None:
        return False
    try:
        return page.platform in {
            ft.PagePlatform.ANDROID,
            ft.PagePlatform.ANDROID_TV,
            ft.PagePlatform.IOS,
            ft.PagePlatform.MACOS,
            ft.PagePlatform.WINDOWS,
        }
    except Exception:  # noqa: BLE001
        return False


def notify_id(day: str, clock: str) -> int:
    """同一天同一时间的通知编号固定，重复排程会覆盖而不是越积越多。"""
    mmdd = day[5:7] + day[8:10]
    return NOTIFY_ID_BASE + int(mmdd + clock.replace(":", ""))


def notify_slots(
    settings: dict,
    records: list[dict],
    now: datetime,
    state: dict | None = None,
    *,
    include_today: bool = True,
) -> list[dict]:
    """算出要排给系统的通知（还不含文字）。

    include_today=False 用于 App 回到前台时：当天的到点提醒交给应用内循环，
    只把明天以后的先排上，免得同一个时间应用里、系统里各弹一次。
    """
    if not settings.get("proactive_enabled"):
        return []
    times = parse_times(settings.get("proactive_time"))
    if not times:
        return []
    skip_if_logged = bool(settings.get("proactive_skip_if_logged"))
    state = state if isinstance(state, dict) else {}
    today = now.date()
    slots: list[dict] = []
    for offset in range(max(1, NOTIFY_DAYS)):
        day = today + timedelta(days=offset)
        day_text = day.isoformat()
        if offset == 0 and not include_today:
            continue
        limit = 2
        fired: set[str] = set()
        if offset == 0 and state.get("date") == day_text:
            limit = max(0, 2 - int(state.get("count") or 0))
            fired = {str(item) for item in (state.get("fired") or [])}
        if limit <= 0:
            continue
        if skip_if_logged and any((row.get("date") or "")[:10] == day_text for row in records):
            continue
        used = 0
        for clock in times:
            if used >= limit:
                break
            if clock in fired:
                continue
            try:
                hour, minute = int(clock[:2]), int(clock[3:])
            except ValueError:
                continue
            when = datetime(day.year, day.month, day.day, hour, minute)
            if when <= now:
                continue
            slots.append({"date": day_text, "clock": clock, "when": when})
            used += 1
    return slots


def load_notify_plan() -> list[dict]:
    raw = load_json(NOTIFY_PLAN_FILE, [])
    rows = raw.get("items") if isinstance(raw, dict) else raw
    return [row for row in (rows or []) if isinstance(row, dict)]


def save_notify_plan(rows: list[dict]) -> None:
    save_json(NOTIFY_PLAN_FILE, {"items": rows})


def absorb_notify_plan(now: datetime) -> None:
    """把「时间已经过去」的系统通知记进 proactive.json。

    手机可能在 App 关着的时候把提醒弹了；回到 App 时补上计数与 fired，
    这样当天剩下名额、应用内提醒都不会重复。
    """
    rows = load_notify_plan()
    if not rows:
        return
    state = load_proactive()
    changed = False
    for row in rows:
        try:
            when = datetime.strptime(f"{row.get('date')} {row.get('clock')}", "%Y-%m-%d %H:%M")
        except (TypeError, ValueError):
            continue
        if when > now:
            continue
        day_text = when.strftime("%Y-%m-%d")
        clock = when.strftime("%H:%M")
        if state.get("date") != day_text:
            state = {"date": day_text, "fired": [], "count": 0}
            changed = True
        if clock not in state["fired"]:
            state["fired"].append(clock)
            state["count"] = int(state.get("count") or 0) + 1
            changed = True
    if changed:
        save_proactive(state)


def load_notify_cache() -> dict:
    raw = load_json(NOTIFY_CACHE_FILE, {})
    return raw if isinstance(raw, dict) else {}


def save_notify_cache(cache: dict) -> None:
    keep = list(cache.items())[-20:]
    save_json(NOTIFY_CACHE_FILE, dict(keep))


def notify_payload(day: str, clock: str, text: str) -> str:
    return json.dumps({"date": day, "clock": clock, "text": text}, ensure_ascii=False)


def parse_notify_payload(payload: str) -> dict:
    try:
        data = json.loads(payload or "")
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    day = str(data.get("date") or "")
    clock = str(data.get("clock") or "")
    if not day or not clock:
        return {}
    return {"date": day, "clock": clock, "text": str(data.get("text") or "")}


class SystemNotifications:
    """把未来的主动消息排进系统通知；App 不在前台也能到点弹出来。"""

    def __init__(self, app: "App"):
        self.app = app
        self.service = None
        self.available = False
        self.foreground = True
        self._busy = False
        self._pending = False

    def attach(self) -> None:
        """在页面启动时调用一次：建服务、挂事件、听前后台变化。"""
        if not notify_available(self.app.page):
            return
        try:
            self.service = ftn.Notifications(on_tap=self._on_tap, on_action=self._on_action)
            self.available = True
        except Exception:  # noqa: BLE001
            self.service = None
            self.available = False
            return
        try:
            self.app.page.on_app_lifecycle_state_change = self._on_lifecycle
        except Exception:  # noqa: BLE001
            pass

    def schedule(self) -> None:
        """同步回调里随手调用：立刻返回，真正的排程丢给事件循环。"""
        if not self.available:
            return
        self._pending = True
        if self._busy:
            return
        try:
            self.app.page.run_task(self._run)
        except Exception:  # noqa: BLE001
            self._pending = False
            self._busy = False

    async def _run(self) -> None:
        self._busy = True
        try:
            while self._pending:
                self._pending = False
                try:
                    await self._sync_once()
                except Exception:  # noqa: BLE001 - 通知失败不能影响主程序
                    pass
        finally:
            self._busy = False

    async def _sync_once(self) -> None:
        service = self.service
        if service is None:
            return
        now = datetime.now()
        absorb_notify_plan(now)
        settings = self.app.settings
        slots = notify_slots(
            settings,
            self.app.records,
            now,
            load_proactive(),
            include_today=not self.foreground,
        )
        try:
            await service.cancel_all_pending()
        except Exception:  # noqa: BLE001
            pass
        if not slots:
            save_notify_plan([])
            return
        try:
            enabled = await service.are_notifications_enabled()
        except Exception:  # noqa: BLE001
            enabled = False
        if not enabled:
            save_notify_plan([])
            return
        texts = await asyncio.to_thread(self._texts_for, slots)
        plan: list[dict] = []
        for slot, text in zip(slots, texts):
            nid = notify_id(slot["date"], slot["clock"])
            try:
                await service.schedule(
                    id=nid,
                    when=slot["when"],
                    title=APP_NAME,
                    body=text,
                    payload=notify_payload(slot["date"], slot["clock"], text),
                )
            except Exception:  # noqa: BLE001 - 单条排不上不影响其余的
                continue
            plan.append({"id": nid, "date": slot["date"], "clock": slot["clock"], "text": text})
        save_notify_plan(plan)

    def _texts_for(self, slots: list[dict]) -> list[str]:
        """给每个时间点准备一句话（模板直接算；模型按天缓存，省钱）。"""
        settings = self.app.settings
        use_model = settings.get("proactive_source") == "model"
        cache = load_notify_cache() if use_model else {}
        cache_changed = False
        texts: list[str] = []
        for slot in slots:
            day = slot["date"]
            if not use_model:
                if day == date.today().isoformat():
                    texts.append(proactive_template_line(self.app.records, day))
                else:
                    texts.append(PROACTIVE_TEMPLATES[1])
                continue
            count = len([r for r in self.app.records if (r.get("date") or "")[:10] == day])
            key = f"{day}|{slot['clock']}|{count}"
            text = str(cache.get(key) or "")
            if not text:
                try:
                    text = self.app.proactive.model_line(day, clock=slot["clock"])[:60]
                except Exception:  # noqa: BLE001 - 模型失败退回模板
                    if day == date.today().isoformat():
                        text = proactive_template_line(self.app.records, day)
                    else:
                        text = PROACTIVE_TEMPLATES[1]
                cache[key] = text
                cache_changed = True
            texts.append(text)
        if cache_changed:
            save_notify_cache(cache)
        return texts

    async def _request_and_sync(self) -> None:
        """保存设置时用：如果打开了主动消息，就先确保通知权限，再重排。"""
        try:
            if self.app.settings.get("proactive_enabled"):
                enabled = await self.service.are_notifications_enabled()
                if not enabled:
                    await self.service.request_permissions()
        except Exception:  # noqa: BLE001
            pass
        await self._sync_once()

    def on_settings_saved(self) -> None:
        if not self.available:
            return
        try:
            self.app.page.run_task(self._request_and_sync)
        except Exception:  # noqa: BLE001
            pass

    def _on_lifecycle(self, e) -> None:
        state = getattr(e, "state", None)
        if state in (ft.AppLifecycleState.RESUME, ft.AppLifecycleState.SHOW):
            self.foreground = True
        elif state in (ft.AppLifecycleState.HIDE, ft.AppLifecycleState.PAUSE, ft.AppLifecycleState.DETACH):
            self.foreground = False
        else:
            return
        self.schedule()

    def _on_tap(self, e) -> None:
        info = parse_notify_payload(getattr(e, "payload", "") or "")
        if not info:
            return
        self._mark_fired(info["date"], info["clock"])
        text = info.get("text") or ""
        if text:
            try:
                self.app.messages.append(Msg(role="ai", text=text, kind="chat"))
                save_chat(self.app.messages)
                self.app.refresh()
            except Exception:  # noqa: BLE001
                pass
        self.schedule()

    def _on_action(self, e) -> None:
        self._on_tap(e)

    @staticmethod
    def _mark_fired(day: str, clock: str) -> None:
        state = load_proactive()
        if state.get("date") != day:
            state = {"date": day, "fired": [], "count": 0}
        if clock not in state["fired"]:
            state["fired"].append(clock)
            if int(state.get("count") or 0) < 2:
                state["count"] = int(state.get("count") or 0) + 1
        save_proactive(state)


class ChatController:
    """把用户一句话变成一次请求，再把结果变成 Msg。

    - ``build_messages()``：这一轮要发给模型的消息列表（纯函数，便于测试）
    - ``system_prompt()``：角色卡 + 记账规则
    - ``history()``：最近 N 轮对话（N 来自设置里的「带最近几轮对话」）
    - ``records_message()``：把解析出的账目包成聊天里的草稿消息
    """

    def __init__(self, app: "App"):
        self.app = app

    def system_prompt(self) -> str:
        persona = (self.app.settings.get("persona") or DEFAULT_PERSONA).strip()
        return f"{persona}\n\n{SYSTEM_PROMPT}"

    def history(self) -> list[dict]:
        turns = int(self.app.settings.get("history_turns") or 4)
        limit = max(turns, 1) * 2
        picked: list[dict] = []
        for msg in reversed(self.app.messages):
            kind = msg.resolved_kind
            if kind == "user" and msg.text.strip():
                picked.append({"role": "user", "content": msg.text.strip()})
            elif kind == "records" and msg.items:
                picked.append({"role": "assistant", "content": self.describe_items(msg.items)})
            elif kind == "chat" and msg.text.strip():
                picked.append({"role": "assistant", "content": msg.text.strip()})
            if len(picked) >= limit:
                break
        return list(reversed(picked))

    def build_messages(self, text: str, json_only: bool = False) -> list[dict]:
        """1a-2 的自由聊天用 json_only=False；记账用 record_messages。"""
        if json_only:
            return record_messages(text, self.history(), date.today())
        messages = [{"role": "system", "content": self.system_prompt()}]
        messages.extend(self.history())
        messages.append(
            {"role": "user", "content": f"{text.strip()}\n\n今天是 {today_str()}。"}
        )
        return messages

    @staticmethod
    def describe_items(items: list[dict]) -> str:
        """把已记的账目说成一句给模型看的话，避免它把上一轮的账再记一遍。"""
        parts = []
        for item in items:
            mark = "收入" if item.get("type") == "income" else "支出"
            note = (item.get("note") or "").strip()
            amount = item.get("amount") or 0
            parts.append(f"{mark} {amount:g} 元 {item.get('category') or '未分类'}{('·' + note) if note else ''}")
        return "已记账：" + "；".join(parts)

    @staticmethod
    def records_message(items: list[dict], reply: str = "") -> "Msg":
        return Msg(role="ai", text=reply, items=items, kind="records")


# ---------------------------------------------------------------- 界面层
# 约定：视图类只负责「把状态画成控件」，数据一律走上面的存储函数；
# 事件处理（保存/删除/切换页签）留在 App 里，App 只做分发。
# ================================================================

class ChatView:
    """记账页（聊天流）：用户气泡、AI 草稿卡、错误气泡。"""

    def __init__(self, app: "App"):
        self.app = app

    def build_bubbles(self) -> list[ft.Control]:
        bubbles: list[ft.Control] = []
        for index, msg in enumerate(self.app.messages):
            bubbles.append(self.build_bubble(index, msg))
        if not bubbles:
            bubbles.append(
                ft.Container(
                    content=ft.Column(
                        [
                            ft.Text("说一句话，我就帮你记", size=15, color=ft.Colors.GREY_600),
                            ft.Text("比如「午饭 30，打车 12」", size=12, color=ft.Colors.GREY_500),
                            ft.Text("不想打字，就点右上角的 ＋ 手动记一笔", size=12, color=ft.Colors.GREY_500),
                        ],
                        spacing=6,
                        horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    alignment=ft.Alignment.CENTER,
                    padding=ft.Padding(0, 60, 0, 0),
                )
            )
        return bubbles

    def bubble_max_width(self) -> int:
        try:
            width = float(self.app.page.width or 400)
        except Exception:
            width = 400
        return max(220, int(width * 0.78))

    def build_bubble(self, index: int, msg: Msg) -> ft.Control:
        """按消息类型分发到对应的气泡画法，加新类型只需在下面加一个分支。"""
        kind = msg.resolved_kind
        if kind == "user":
            return self.bubble_user(msg)
        if kind == "pending":
            return self.bubble_pending(msg)
        if kind == "error":
            return self.bubble_error(msg)
        if kind == "records":
            return self.bubble_records(index, msg)
        if kind == "notice":
            return self.bubble_notice(msg)
        return self.bubble_chat(msg)

    def bubble_user(self, msg: Msg) -> ft.Control:
        return ft.Row(
            key=f"m{id(msg)}",
            vertical_alignment=ft.CrossAxisAlignment.START,
            controls=[
                ft.Container(expand=True),
                ft.Container(
                    content=ft.Text(msg.text, size=14, color=ft.Colors.WHITE),
                    bgcolor=PRIMARY,
                    padding=ft.Padding(12, 8, 12, 8),
                    border_radius=14,
                    max_width=self.bubble_max_width(),
                ),
            ],
        )

    def bubble_pending(self, msg: Msg) -> ft.Control:
        """等待回复的占位气泡：还没吐字时显示转圈；流式开始后直接显示已到的文字。"""
        if msg.text:
            content: ft.Control = ft.Text(msg.text, size=13)
            padding = ft.Padding(12, 10, 12, 10)
        else:
            content = ft.Row(
                [
                    ft.ProgressRing(width=14, height=14, stroke_width=2, color=ft.Colors.GREY_500),
                    ft.Text("正在想…", size=12, color=ft.Colors.GREY_600),
                ],
                spacing=8,
            )
            padding = ft.Padding(12, 8, 12, 8)
        return ft.Row(
            key=f"m{id(msg)}",
            controls=[
                ft.Container(
                    content=content,
                    bgcolor=ft.Colors.GREY_100 if msg.text else None,
                    border_radius=14,
                    padding=padding,
                    max_width=self.bubble_max_width() + 24,
                )
            ],
        )

    def bubble_error(self, msg: Msg) -> ft.Control:
        return ft.Container(
            key=f"m{id(msg)}",
            content=ft.Column(
                [
                    ft.Row(
                        [
                            ft.Icon(ft.Icons.INFO_OUTLINE, size=16, color=ft.Colors.GREY_600),
                            ft.Text(msg.text or "出错了", size=13, color=ft.Colors.GREY_800, expand=True),
                        ],
                        spacing=6,
                        vertical_alignment=ft.CrossAxisAlignment.START,
                    ),
                    self.muted_detail(msg.detail),
                    ft.Row(
                        [
                            ft.TextButton(
                                "重试",
                                icon=ft.Icons.REFRESH,
                                on_click=lambda _e, text=msg.retry: self.app.on_retry(text),
                            )
                        ],
                        spacing=0,
                    ),
                ],
                spacing=6,
            ),
            bgcolor=ft.Colors.GREY_100,
            padding=ft.Padding(12, 10, 12, 6),
            border_radius=14,
            max_width=self.bubble_max_width() + 24,
        )

    def bubble_records(self, index: int, msg: Msg) -> ft.Control:
        titles = "、".join(dict.fromkeys(i.get("category", "其他") for i in msg.items))
        controls: list[ft.Control] = []
        if msg.text:
            controls.append(ft.Text(msg.text, size=13))
        controls.append(
            ft.Text(
                f"{'已记账' if msg.saved else '拆出'} {len(msg.items)} 笔 · {titles}",
                size=13,
                weight=ft.FontWeight.BOLD,
            )
        )
        for item_index, item in enumerate(msg.items):
            controls.append(self.build_draft_editor(index, item_index, item, msg.saved))
        controls.append(
            ft.Row(
                [
                    ft.Container(expand=True),
                    ft.FilledButton(
                        f"已保存 {len(msg.items)} 笔" if msg.saved else f"保存这 {len(msg.items)} 笔",
                        height=38,
                        disabled=msg.saved,
                        on_click=lambda _e, i=index: self.app.on_save(i),
                    ),
                ]
            )
        )
        return ft.Container(
            key=f"m{id(msg)}",
            content=ft.Column(controls, spacing=8),
            bgcolor=ft.Colors.GREY_100,
            padding=ft.Padding(12, 10, 12, 10),
            border_radius=14,
            max_width=self.bubble_max_width() + 24,
        )

    def bubble_notice(self, msg: Msg) -> ft.Control:
        """花费提醒：比聊天更轻，只有一行小字，不抢注意力。"""
        return ft.Container(
            key=f"m{id(msg)}",
            content=ft.Row(
                [
                    ft.Icon(ft.Icons.INFO_OUTLINE, size=13, color=ft.Colors.GREY_500),
                    ft.Text(msg.text, size=11, color=ft.Colors.GREY_600, expand=True),
                ],
                spacing=6,
                vertical_alignment=ft.CrossAxisAlignment.START,
            ),
            padding=ft.Padding(12, 2, 12, 2),
        )

    def bubble_chat(self, msg: Msg) -> ft.Control:
        return ft.Container(
            key=f"m{id(msg)}",
            content=ft.Column([ft.Text(msg.text or "好的", size=13)], spacing=8),
            bgcolor=ft.Colors.GREY_100,
            padding=ft.Padding(12, 10, 12, 10),
            border_radius=14,
            max_width=self.bubble_max_width() + 24,
        )

    def muted_detail(self, detail: str) -> ft.Control:
        if not detail:
            return ft.Container(height=0)
        return ft.Container(
            content=ft.Text(detail.strip()[:800], size=11, color=ft.Colors.GREY_600, selectable=True),
            bgcolor=ft.Colors.GREY_200,
            padding=ft.Padding(8, 6, 8, 6),
            border_radius=8,
        )

    def build_draft_editor(self, msg_index: int, item_index: int, item: dict, saved: bool) -> ft.Control:
        is_income = item.get("type") == "income"
        color = INCOME_COLOR if is_income else EXPENSE_COLOR
        disabled = saved

        amount_field = ft.TextField(
            value=f"{item.get('amount', 0):.2f}",
            keyboard_type=ft.KeyboardType.NUMBER,
            text_size=14,
            width=104,
            disabled=disabled,
            content_padding=ft.Padding(8, 6, 8, 6),
            border=ft.OutlineInputBorder(border_radius=10),
            on_change=lambda e, i=item_index: self.app.update_item(msg_index, i, "amount", e.control.value),
        )
        category = item.get("category") if item.get("category") in CATEGORIES else "其他"
        category_dropdown = ft.Dropdown(
            value=category,
            width=98,
            disabled=disabled,
            text_size=13,
            content_padding=ft.Padding(8, 4, 8, 4),
            border=ft.OutlineInputBorder(border_radius=10),
            options=[ft.DropdownOption(key=c, text=c) for c in CATEGORIES],
            on_select=lambda e, i=item_index: self.app.update_item(msg_index, i, "category", e.control.value),
        )
        type_button = ft.TextButton(
            "支出" if not is_income else "收入",
            disabled=disabled,
            style=ft.ButtonStyle(color=color, text_style=ft.TextStyle(size=12)),
            on_click=lambda _e, i=item_index: self.app.toggle_item(msg_index, i),
        )
        note_field = ft.TextField(
            value=item.get("note", ""),
            hint_text="备注",
            text_size=13,
            expand=True,
            disabled=disabled,
            content_padding=ft.Padding(8, 6, 8, 6),
            border=ft.OutlineInputBorder(border_radius=10),
            on_change=lambda e, i=item_index: self.app.update_item(msg_index, i, "note", e.control.value),
        )
        date_field = ft.TextField(
            value=item.get("date", today_str()),
            text_size=11,
            width=118,
            disabled=disabled,
            content_padding=ft.Padding(8, 6, 8, 6),
            border=ft.OutlineInputBorder(border_radius=10),
            on_change=lambda e, i=item_index: self.app.update_item(msg_index, i, "date", e.control.value),
        )
        remove_btn = ft.IconButton(
            icon=ft.Icons.CLOSE,
            icon_size=16,
            visible=not saved,
            tooltip="删掉这笔",
            on_click=lambda _e, i=item_index: self.app.drop_item(msg_index, i),
        )

        return ft.Container(
            content=ft.Column(
                [
                    ft.Row(
                        [
                            ft.Container(width=4, height=34, border_radius=2, bgcolor=color),
                            type_button,
                            amount_field,
                            ft.Container(expand=True),
                        ],
                        spacing=6,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    ft.Row([category_dropdown, date_field, ft.Container(expand=True), remove_btn], spacing=6),
                    note_field,
                ],
                spacing=6,
            ),
            padding=ft.Padding(8, 8, 8, 8),
            border_radius=12,
            bgcolor=ft.Colors.WHITE,
        )

    # -------------------------------------------------------- 发送 / 重试 / 保存


class MonthView:
    """带月份切换的视图基类：明细页和统计页共用。"""

    def __init__(self, app: "App"):
        self.app = app

    def month_records(self) -> list[dict]:
        return month_rows(self.app.records, self.app.month)

    def build_month_bar(self) -> ft.Control:
        label = self.app.month.strftime("%Y 年 %m 月")
        return ft.Row(
            [
                ft.IconButton(icon=ft.Icons.CHEVRON_LEFT, on_click=lambda _e: self.shift_month(-1)),
                ft.Text(label, size=14, weight=ft.FontWeight.BOLD),
                ft.IconButton(icon=ft.Icons.CHEVRON_RIGHT, on_click=lambda _e: self.shift_month(1)),
                ft.Container(expand=True),
                ft.Text(f"{len(self.month_records())} 笔", size=12, color=ft.Colors.GREY_600),
            ]
        )

    def shift_month(self, delta: int) -> None:
        year, month = self.app.month.year, self.app.month.month + delta
        while month < 1:
            month += 12
            year -= 1
        while month > 12:
            month -= 12
            year += 1
        self.app.month = date(year, month, 1)
        self.app.refresh()


class ListView(MonthView):
    """明细页：按月分天列出账目，月份切换复用 MonthView。"""

    def build_list(self) -> ft.Control:
        controls: list[ft.Control] = [self.build_month_bar()]
        rows = self.month_records()
        if not rows:
            controls.append(
                ft.Container(
                    content=ft.Text("这个月还没有账", size=14, color=ft.Colors.GREY_600),
                    alignment=ft.Alignment.CENTER,
                    padding=60,
                )
            )
            return ft.ListView(controls=controls, expand=True, spacing=8,
                               padding=ft.Padding(12, 6, 12, 12))

        by_day: dict[str, list[dict]] = {}
        for row in rows:
            by_day.setdefault(row.get("date", ""), []).append(row)

        for day_text in sorted(by_day, reverse=True):
            day_rows = by_day[day_text]
            day_expense = sum(r["amount"] for r in day_rows if r.get("type") == "expense")
            day_income = sum(r["amount"] for r in day_rows if r.get("type") == "income")
            try:
                d = datetime.strptime(day_text, "%Y-%m-%d").date()
                label = f"{d.month}月{d.day}日 {WEEKDAYS[d.weekday()]}"
            except ValueError:
                label = day_text
            parts = []
            if day_expense:
                parts.append(f"支出 {money(day_expense)}")
            if day_income:
                parts.append(f"收入 {money(day_income)}")
            controls.append(
                ft.Row(
                    [
                        ft.Text(label, size=12, weight=ft.FontWeight.BOLD),
                        ft.Container(expand=True),
                        ft.Text("  ".join(parts), size=11, color=ft.Colors.GREY_600),
                    ]
                )
            )
            for row in day_rows:
                controls.append(self.build_record_row(row))
        return ft.ListView(controls=controls, expand=True, spacing=8,
                           padding=ft.Padding(12, 6, 12, 12))

    def build_record_row(self, row: dict) -> ft.Control:
        is_income = row.get("type") == "income"
        color = INCOME_COLOR if is_income else EXPENSE_COLOR
        sign = "+" if is_income else "-"
        category_text = row.get("category") or "未分类"
        return ft.Container(
            content=ft.Row(
                [
                    ft.Container(width=8, height=8, border_radius=4,
                                 bgcolor=CATEGORY_COLORS.get(row.get("category"), ft.Colors.GREY_400)),
                    ft.Column(
                        [
                            ft.Text(row.get("note") or category_text, size=14, max_lines=1,
                                    overflow=ft.TextOverflow.ELLIPSIS),
                            ft.Text(category_text, size=11, color=ft.Colors.GREY_600),
                        ],
                        spacing=1,
                        expand=True,
                    ),
                    ft.Text(f"{sign}{money(row.get('amount', 0))[1:]}", size=14, color=color,
                            weight=ft.FontWeight.W_600),
                ]
            ),
            padding=ft.Padding(10, 8, 10, 8),
            border_radius=10,
            bgcolor=ft.Colors.with_opacity(0.04, color),
            on_click=lambda _e, r=row: self.app.dialogs.open_edit(r),
            ink=True,
        )

    # -------------------------------------------------------- 统计


class StatsView(MonthView):
    """统计页：本月概览、分类占比、最贵一笔、近半年趋势。"""

    def build_stats(self) -> ft.Control:
        rows = self.month_records()
        controls: list[ft.Control] = [self.build_month_bar()]
        if not rows:
            controls.append(
                ft.Container(content=ft.Text("这个月还没有数据", color=ft.Colors.GREY_600),
                             padding=60, alignment=ft.Alignment.CENTER)
            )
            return ft.ListView(controls=controls, expand=True, spacing=10,
                               padding=ft.Padding(12, 6, 12, 12))

        expense = sum(r["amount"] for r in rows if r.get("type") == "expense")
        income = sum(r["amount"] for r in rows if r.get("type") == "income")
        days = max(1, len({r.get("date") for r in rows}))
        biggest = max((r for r in rows if r.get("type") == "expense"),
                      key=lambda r: r["amount"], default=None)

        controls.append(
            ft.Row(
                [
                    self.stat_box("支出", money(expense), EXPENSE_COLOR),
                    self.stat_box("收入", money(income), INCOME_COLOR),
                    self.stat_box("日均", money(expense / days), ft.Colors.BLUE_600),
                ],
                spacing=8,
            )
        )

        categories: dict[str, float] = {}
        for row in rows:
            if row.get("type") != "expense":
                continue
            key = row.get("category") or "未分类"
            categories[key] = categories.get(key, 0) + row["amount"]

        if categories:
            controls.append(ft.Text("分类占比", weight=ft.FontWeight.BOLD, size=14))
            total = sum(categories.values()) or 1
            for category, amount in sorted(categories.items(), key=lambda kv: kv[1], reverse=True):
                share = amount / total
                controls.append(
                    ft.Column(
                        [
                            ft.Row(
                                [
                                    ft.Text(category, size=12),
                                    ft.Container(expand=True),
                                    ft.Text(f"{money(amount)}  {share * 100:.0f}%", size=12,
                                            color=ft.Colors.GREY_700),
                                ]
                            ),
                            ft.ProgressBar(value=share,
                                           color=CATEGORY_COLORS.get(category, ft.Colors.BLUE_300),
                                           bgcolor=ft.Colors.GREY_200, bar_height=6),
                        ],
                        spacing=4,
                    )
                )

        if biggest:
            controls.append(
                ft.Container(
                    content=ft.Text(
                        f"最贵一笔：{biggest.get('note') or biggest.get('category')}  {money(biggest['amount'])}",
                        size=12,
                    ),
                    padding=10,
                    border_radius=10,
                    bgcolor=ft.Colors.AMBER_50,
                )
            )

        controls.extend(self.build_trend())
        return ft.ListView(controls=controls, expand=True, spacing=10,
                           padding=ft.Padding(12, 6, 12, 12))

    def stat_box(self, label: str, value: str, color) -> ft.Control:
        return ft.Container(
            content=ft.Column(
                [
                    ft.Text(label, size=11, color=ft.Colors.GREY_600),
                    ft.Text(value, size=13, weight=ft.FontWeight.BOLD, color=color,
                            no_wrap=True, max_lines=1),
                ],
                spacing=2,
            ),
            padding=ft.Padding(10, 8, 10, 8),
            border_radius=12,
            bgcolor=ft.Colors.with_opacity(0.06, color),
            expand=True,
        )

    def build_trend(self) -> list[ft.Control]:
        months: list[tuple[str, float]] = []
        cursor = self.app.month
        for _ in range(6):
            prefix = cursor.strftime("%Y-%m")
            total = sum(r["amount"] for r in self.app.records
                        if str(r.get("date", "")).startswith(prefix) and r.get("type") == "expense")
            months.append((f"{cursor.month}月", total))
            cursor = (cursor - timedelta(days=1)).replace(day=1)
        months.reverse()
        peak = max((v for _, v in months), default=0) or 1
        bars = []
        for label, value in months:
            height = max(2, int(70 * value / peak))
            bars.append(
                ft.Column(
                    [
                        ft.Text(f"{value:.0f}" if value else "", size=9, color=ft.Colors.GREY_600),
                        ft.Container(height=height, width=26, border_radius=5,
                                     bgcolor=ft.Colors.INDIGO_300 if value else ft.Colors.GREY_200),
                        ft.Text(label, size=9, color=ft.Colors.GREY_600),
                    ],
                    spacing=2,
                    horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                )
            )
        return [
            ft.Text("近 6 个月支出", weight=ft.FontWeight.BOLD, size=14),
            ft.Row(bars, alignment=ft.MainAxisAlignment.SPACE_AROUND,
                   vertical_alignment=ft.CrossAxisAlignment.END),
        ]

    # -------------------------------------------------------- 编辑单笔


class Dialogs:
    """四个弹窗：记一笔、改一笔、导入备份、设置。"""

    def __init__(self, app: "App"):
        self.app = app

    def show_sheet(self, title: str, body: ft.Control, footer: ft.Control) -> None:
        """底部面板：手机上比弹窗宽松，键盘弹出也不会把内容挤爆。"""
        page = self.app.page

        def close(_e=None) -> None:
            page.pop_dialog()

        sheet = ft.BottomSheet(
            show_drag_handle=True,
            draggable=True,
            use_safe_area=True,
            content=ft.Container(
                height=self.app.sheet_height(),
                padding=ft.Padding(16, 2, 16, 12),
                content=ft.Column(
                    [
                        ft.Row(
                            [
                                ft.Text(title, size=18, weight=ft.FontWeight.BOLD),
                                ft.Container(expand=True),
                                ft.IconButton(ft.Icons.CLOSE, tooltip="关闭", on_click=close),
                            ]
                        ),
                        ft.Container(content=body, expand=True,
                                     padding=ft.Padding(0, 6, 0, 4)),
                        footer,
                    ],
                    spacing=8,
                    tight=True,
                ),
            ),
        )
        page.show_dialog(sheet)

    def _footer(self, save_label: str, on_save, on_delete=None) -> ft.Control:
        page = self.app.page
        controls: list[ft.Control] = []
        if on_delete is not None:
            controls.append(ft.TextButton("删除", on_click=on_delete,
                                          style=ft.ButtonStyle(color=ft.Colors.RED_400)))
        controls += [
            ft.Container(expand=True),
            ft.TextButton("取消", on_click=lambda _e: page.pop_dialog()),
            ft.FilledButton(save_label, on_click=on_save, height=42),
        ]
        return ft.Row(controls, vertical_alignment=ft.CrossAxisAlignment.CENTER)

    def show_path(self, title: str, message: str, path: str, content: str | None = None) -> None:
        """结论 + 完整路径；可选「复制路径 / 复制内容」。导出、清空、恢复共用。"""
        page = self.app.page
        copy_buttons: list[ft.Control] = []

        def copy_path(_e=None) -> None:
            self.app.toast("路径已复制" if self.app.copy_text(path) else "复制失败，请长按路径手动复制")

        if content:
            def copy_content(_e=None) -> None:
                self.app.toast("内容已复制" if self.app.copy_text(content) else "复制失败，请长按路径手动处理")

            copy_buttons.append(ft.TextButton("复制内容", on_click=copy_content))
        copy_buttons.append(ft.TextButton("复制路径", on_click=copy_path))

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text(title, size=17, weight=ft.FontWeight.BOLD),
            content=ft.Column(
                [
                    ft.Text(message, size=12, color=ft.Colors.GREY_700),
                    ft.Container(
                        content=ft.Text(path or "（没有路径）", size=11, selectable=True),
                        bgcolor=ft.Colors.GREY_100,
                        border_radius=8,
                        padding=ft.Padding(10, 8, 10, 8),
                        width=300,
                    ),
                    ft.Row(copy_buttons, spacing=4, width=300),
                ],
                spacing=6,
                tight=True,
                width=300,
            ),
            actions=[ft.FilledButton("知道了", on_click=lambda _e: page.pop_dialog())],
        )
        page.show_dialog(dialog)

    def open_clear(self) -> None:
        """清空账本：先要求输入「清空」，确认后自动另存快照再删。"""
        page = self.app.page
        count = len(self.app.records)
        if count == 0 and not self.app.messages:
            self.app.toast("账本已经是空的，不用清")
            return

        field = ft.TextField(
            hint_text="在这里输入：清空",
            dense=True,
            text_size=14,
            border=ft.OutlineInputBorder(border_radius=10),
        )
        button = ft.FilledButton(
            "清空",
            on_click=lambda _e: do_clear(),
            disabled=True,
            height=42,
            style=ft.ButtonStyle(bgcolor=ft.Colors.RED_400, color=ft.Colors.WHITE),
        )

        def on_change(_e=None) -> None:
            button.disabled = (field.value or "").strip() != "清空"
            page.update()

        field.on_change = on_change

        def do_clear() -> None:
            snapshot = self.app.clear_all()
            page.pop_dialog()
            if snapshot:
                self.show_path(
                    "已清空账本",
                    f"清空前有 {count} 笔账，已经另存成快照；聊天记录也一起清空了。"
                    "以后想找回来，去设置 → 查看快照。",
                    snapshot,
                )
            else:
                self.app.toast("已清空（快照没写成功，可能是存储空间不够）")

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("清空账本？", size=18, weight=ft.FontWeight.BOLD),
            content=ft.Column(
                [
                    ft.Text(f"会删掉 {count} 笔账和聊天记录，删完账本是空的。", size=13),
                    ft.Text(
                        "清空前会自动另存一份快照（设置 → 查看快照 能恢复），但还是建议先「导出账本」存到手机外面。",
                        size=11,
                        color=ft.Colors.GREY_600,
                    ),
                    field,
                ],
                spacing=10,
                tight=True,
                width=300,
            ),
            actions=[
                ft.TextButton("取消", on_click=lambda _e: page.pop_dialog()),
                button,
            ],
        )
        page.show_dialog(dialog)

    def open_snapshots(self) -> None:
        """列出历史快照，可以恢复某一个（恢复前也会先存一份）。"""
        page = self.app.page
        rows = snapshot_rows()
        if not rows:
            self.app.toast("还没有快照：保存账目时每天会留一份，清空之前也会留一份")
            return

        listing = ft.ListView(height=330, spacing=4)
        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("账本快照", size=18, weight=ft.FontWeight.BOLD),
            content=ft.Column(
                [
                    ft.Text("「自动」是每天保存时留的；「清空前」是最危险那次操作前的样子。",
                            size=11, color=ft.Colors.GREY_600),
                    listing,
                ],
                spacing=6,
                tight=True,
                width=310,
            ),
            actions=[
                ft.TextButton("复制快照目录", on_click=lambda _e: self.app.toast(
                    "快照目录路径已复制" if self.app.copy_text(SNAPSHOT_DIR) else "复制失败")),
                ft.FilledButton("关闭", on_click=lambda _e: page.pop_dialog()),
            ],
        )

        def restore(row: dict) -> None:
            items = read_snapshot(row["path"])
            if not items:
                self.app.toast("这个快照里读不出账目，换一个试试")
                return
            confirm = ft.AlertDialog(
                modal=True,
                title=ft.Text("恢复到这个快照？", size=17, weight=ft.FontWeight.BOLD),
                content=ft.Text(
                    f"{row['when']}（{row['reason'] or '手动'}）的快照，共 {len(items)} 笔。\n"
                    f"恢复会覆盖当前 {len(self.app.records)} 笔账（聊天记录不动），"
                    "恢复前也会先存一份当前账本。",
                    size=12,
                ),
                actions=[
                    ft.TextButton("取消", on_click=lambda _e: page.pop_dialog()),
                    ft.FilledButton("覆盖恢复", on_click=lambda _e: do_restore(row, items)),
                ],
            )

            def do_restore(r: dict, snapshot_items: list[dict]) -> None:
                save_snapshot(self.app.records, self.app.messages, reason="恢复前")
                self.app.records = apply_import(self.app.records, snapshot_items, merge=False)
                save_records(self.app.records)
                self.app.backup_time = write_backup(self.app.records, self.app.messages)
                self.app.ledger_changed()
                page.pop_dialog()
                page.pop_dialog()
                self.app.refresh()
                self.app.toast(f"已恢复 {len(self.app.records)} 笔（原快照 {len(snapshot_items)} 笔）")

            page.show_dialog(confirm)

        for row in rows[:40]:
            listing.controls.append(
                ft.Row(
                    [
                        ft.Column(
                            [
                                ft.Text(row["when"] or row["name"], size=12),
                                ft.Text(f"{row['reason'] or '手动'} · {row['count']} 笔",
                                        size=10, color=ft.Colors.GREY_600),
                            ],
                            spacing=0,
                            expand=True,
                        ),
                        ft.TextButton("恢复", on_click=lambda _e, r=row: restore(r)),
                    ]
                )
            )
        page.show_dialog(dialog)

    def open_add(self) -> None:
        amount_field = ft.TextField(
            label="金额", keyboard_type=ft.KeyboardType.NUMBER,
            border=ft.OutlineInputBorder(border_radius=10),
        )
        category_dropdown = ft.Dropdown(
            label="分类（可以不选）",
            options=[ft.DropdownOption(key="", text="不分类")]
            + [ft.DropdownOption(key=category, text=category) for category in CATEGORIES],
        )
        note_field = ft.TextField(label="备注（可以不填）", border=ft.OutlineInputBorder(border_radius=10))
        date_field = ft.TextField(value=today_str(), label="日期 YYYY-MM-DD",
                                  border=ft.OutlineInputBorder(border_radius=10))
        type_switch = ft.Switch(label="收入", value=False)

        def save(_e=None) -> None:
            try:
                amount = round(float(amount_field.value or 0), 2)
            except (TypeError, ValueError):
                amount = 0
            if amount <= 0:
                self.app.toast("金额要大于 0")
                return
            self.app.records.append(
                {
                    "id": uuid.uuid4().hex[:12],
                    "type": "income" if type_switch.value else "expense",
                    "amount": amount,
                    "category": category_dropdown.value or "",
                    "note": (note_field.value or "").strip()[:24],
                    "date": self.app.safe_date(date_field.value),
                    "created": datetime.now().timestamp(),
                }
            )
            save_records(self.app.records)
            self.app.backup_time = write_backup(self.app.records, self.app.messages)
            self.app.ledger_changed()
            self.app.page.pop_dialog()
            self.app.toast(f"记好了：{'收入' if type_switch.value else '支出'} {money(amount)}")
            self.app.refresh()

        body = ft.Column(
            [
                ft.Container(height=6),
                amount_field,
                category_dropdown,
                note_field,
                ft.Row(
                    [ft.Container(content=date_field, expand=True), type_switch],
                    spacing=12,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
            ],
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )
        self.show_sheet("记一笔", body, self._footer("保存", save))

    # -------------------------------------------------------- 启动

    def open_edit(self, row: dict) -> None:
        amount_field = ft.TextField(value=f"{row.get('amount', 0):.2f}", label="金额",
                                    keyboard_type=ft.KeyboardType.NUMBER)
        category_dropdown = ft.Dropdown(
            value=row.get("category") if row.get("category") in CATEGORIES else "",
            label="分类（可以不选）",
            options=[ft.DropdownOption(key="", text="不分类")]
            + [ft.DropdownOption(key=c, text=c) for c in CATEGORIES],
        )
        note_field = ft.TextField(value=row.get("note", ""), label="备注")
        date_field = ft.TextField(value=row.get("date", today_str()), label="日期 YYYY-MM-DD")
        type_switch = ft.Switch(label="收入", value=row.get("type") == "income")

        def save(_e=None) -> None:
            try:
                amount = float(amount_field.value or 0)
            except (TypeError, ValueError):
                amount = 0
            if amount <= 0:
                return
            row["amount"] = round(amount, 2)
            row["category"] = category_dropdown.value or ""
            row["note"] = (note_field.value or "").strip()[:24]
            row["date"] = self.app.safe_date(date_field.value)
            row["type"] = "income" if type_switch.value else "expense"
            save_records(self.app.records)
            self.app.backup_time = write_backup(self.app.records, self.app.messages)
            self.app.ledger_changed()
            self.app.page.pop_dialog()
            self.app.refresh()

        def remove(_e=None) -> None:
            try:
                self.app.records.remove(row)
            except ValueError:
                pass
            save_records(self.app.records)
            self.app.backup_time = write_backup(self.app.records, self.app.messages)
            self.app.ledger_changed()
            self.app.page.pop_dialog()
            self.app.refresh()

        body = ft.Column(
            [
                ft.Container(height=6),
                amount_field,
                category_dropdown,
                note_field,
                ft.Row(
                    [ft.Container(content=date_field, expand=True), type_switch],
                    spacing=12,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
            ],
            spacing=12,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )
        self.show_sheet("改一笔", body, self._footer("保存", save, on_delete=remove))

    # -------------------------------------------------------- 设置

    def open_import(self) -> None:
        text_field = ft.TextField(
            multiline=True,
            min_lines=6,
            max_lines=10,
            text_size=12,
            hint_text="把「爽记备份」的 JSON 粘贴到这里，或者点下面的「选文件」",
            border=ft.OutlineInputBorder(border_radius=10),
        )
        mode = ft.SegmentedButton(
            segments=[
                ft.Segment(value="merge", label=ft.Text("合并")),
                ft.Segment(value="replace", label=ft.Text("覆盖")),
            ],
            selected=["merge"],
            show_selected_icon=False,
            allow_empty_selection=False,
        )
        status = ft.Text(f"当前账本 {len(self.app.records)} 笔", size=12, color=ft.Colors.GREY_600)
        dialog = ft.AlertDialog(title=ft.Text("导入备份", size=18, weight=ft.FontWeight.BOLD))

        def set_status(text: str) -> None:
            status.value = text
            try:
                self.app.page.update()
            except Exception:
                pass

        def run_import(raw_text) -> None:
            text = (raw_text or "").strip()
            if not text:
                set_status("先粘贴备份内容，或点「选文件」")
                return
            try:
                raw = json.loads(text)
            except Exception:
                set_status("这段不是完整的 JSON，检查有没有漏掉开头或结尾")
                return
            items, err = normalize_imported(raw)
            if err:
                set_status(err)
                return
            merge = (mode.selected or ["merge"])[0] == "merge"
            before = len(self.app.records)
            self.app.records = apply_import(self.app.records, items, merge)
            total = len(self.app.records)
            try:
                self.app.page.pop_dialog()
            except Exception:
                pass
            if merge:
                self.app.toast(f"导入完成：新增 {total - before} 笔，账本共 {total} 笔")
            else:
                self.app.toast(f"已覆盖导入：账本共 {total} 笔（原来 {before} 笔）")
            self.app.refresh()

        def do_import(_e=None) -> None:
            try:
                run_import(text_field.value)
            except Exception as exc:  # noqa: BLE001
                set_status(f"导入失败：{type(exc).__name__}: {exc}")

        def paste(_e=None) -> None:
            async def grab() -> None:
                text = ""
                try:
                    text = await self.app.clipboard.get() or ""
                except Exception:
                    text = ""
                if text.strip():
                    text_field.value = text
                    set_status(f"已从剪贴板粘贴 {len(text)} 个字符")
                else:
                    set_status("剪贴板是空的，或者系统没给剪贴板权限")

            try:
                self.app.page.run_task(grab)
            except Exception:
                set_status("这台设备不支持读剪贴板，请手动粘贴")

        def pick(_e=None) -> None:
            async def choose() -> None:
                files = None
                for kwargs in (
                    {"dialog_title": "选择爽记备份", "allowed_extensions": ["json", "txt"],
                     "file_type": ft.FilePickerFileType.CUSTOM, "allow_multiple": False},
                    {"dialog_title": "选择爽记备份", "allow_multiple": False},
                ):
                    try:
                        files = await self.app.file_picker.pick_files(**kwargs)
                        break
                    except Exception:
                        continue
                if not files:
                    set_status("没选文件（或这台设备打不开文件选择器）")
                    return
                path = getattr(files[0], "path", None)
                if not path:
                    set_status("读不到这个文件的内容，改用「粘贴」吧")
                    return
                try:
                    with open(path, "r", encoding="utf-8-sig") as handle:
                        text_field.value = handle.read()
                    set_status(f"已读入 {getattr(files[0], 'name', '文件')}")
                except Exception as exc:  # noqa: BLE001
                    set_status(f"读文件失败：{exc}")

            try:
                self.app.page.run_task(choose)
            except Exception:
                set_status("这台设备打不开文件选择器，用「粘贴」吧")

        def fill_demo(_e=None) -> None:
            sample = records_payload([
                {"id": "demo1", "type": "expense", "amount": 45, "category": "餐饮",
                 "note": "同事吃饭", "date": today_str(), "created": 0},
            ])
            text_field.value = json.dumps(sample, ensure_ascii=False, indent=1)
            set_status("已填入一条示例，点「导入」试试")

        dialog.content = ft.Column(
            [
                text_field,
                ft.Row(
                    [
                        ft.TextButton("选文件", on_click=pick),
                        ft.TextButton("读剪贴板", on_click=paste),
                        ft.TextButton("示例", on_click=fill_demo),
                    ],
                    spacing=0,
                ),
                ft.Text("导入方式", size=11, color=ft.Colors.GREY_600),
                mode,
                ft.Text("合并＝保留现有账本，只补新的；覆盖＝先清空再导入", size=10, color=ft.Colors.GREY_500),
                status,
            ],
            spacing=6,
            tight=True,
            width=310,
        )
        dialog.actions = [
            ft.TextButton("取消", on_click=lambda _e: self.app.page.pop_dialog()),
            ft.FilledButton("导入", on_click=do_import),
        ]
        self.app.page.show_dialog(dialog)

    def open_memory(self) -> None:
        """查看 / 编辑记忆档案：能看它记了什么，也能一条条删掉。"""
        page = self.app.page
        status = ft.Text("", size=11, color=ft.Colors.GREY_600)
        listing = ft.Column(spacing=4, scroll=ft.ScrollMode.AUTO, height=300)

        def rebuild() -> None:
            rows = load_memory()
            facts = [row for row in rows if row.get("kind", "fact") == "fact"]
            digests = [row for row in rows if row.get("kind") == "digest"]
            controls: list[ft.Control] = []
            if facts:
                controls.append(ft.Text("档案", size=11, color=ft.Colors.GREY_500))
                controls.extend(self._memory_row(row, rebuild) for row in facts)
            if digests:
                controls.append(ft.Text("摘要（自动生成，越长越省 token）", size=11, color=ft.Colors.GREY_500))
                controls.extend(self._memory_row(row, rebuild, digest=True) for row in digests)
            if not controls:
                controls = [ft.Text("它还没记住任何事", size=12, color=ft.Colors.GREY_500)]
            listing.controls = controls
            if rows:
                status.value = (
                    f"档案 {len(facts)} 条（带最近 {self.app.settings.get('profile_limit') or 20} 条）"
                    f" · 摘要 {len(digests)} 段"
                )
            else:
                status.value = ""
            page.update()

        def clear_all(_e=None) -> None:
            count = clear_memory()
            rebuild()
            self.app.toast(f"已清空 {count} 条记忆")

        rebuild()
        dialog = ft.AlertDialog(
            title=ft.Text("记忆档案", size=16, weight=ft.FontWeight.BOLD),
            content=ft.Column(
                [
                    ft.Text("它认为该长期记住的事。删掉就不会再带进对话。", size=11, color=ft.Colors.GREY_600),
                    listing,
                    status,
                ],
                spacing=8,
                tight=True,
                width=320,
            ),
            actions=[
                ft.TextButton("清空全部", on_click=clear_all),
                ft.TextButton("关闭", on_click=lambda _e: page.pop_dialog()),
            ],
        )
        page.show_dialog(dialog)

    def _memory_row(self, row: dict, refresh, digest: bool = False) -> ft.Control:
        def drop(_e=None) -> None:
            forget_memory(row.get("id") or "")
            refresh()

        return ft.Row(
            [
                ft.Text(
                    row.get("text") or "",
                    size=12,
                    expand=True,
                    color=ft.Colors.GREY_600 if digest else None,
                ),
                ft.IconButton(ft.Icons.DELETE_OUTLINE, icon_size=16, on_click=drop, tooltip="删掉这条"),
            ],
            spacing=4,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

    def open_settings(self) -> None:
        """齿轮 = 直接打开「AI 设置」页（旧设置弹窗已并入这个页面）。"""
        self.app.open_ai_settings()
    # -------------------------------------------------------- 导入备份


# ---------------------------------------------------------------- 设置页规格
# 改界面就改这两份清单：SETTING_FIELDS 决定"有哪些字段、什么控件、怎么解析"，
# CARD_SPECS 决定"分几组、每组标题和说明"。保存逻辑只按清单遍历，不认识具体字段名。

SETTING_FIELDS: list[dict] = [
    # A 角色卡
    {"key": "persona", "card": "A", "kind": "text", "hint": "留空就用内置的默认角色卡", "multiline": True},
    {"key": "user_name", "card": "A", "kind": "text", "label": "怎么称呼你", "hint": "比如：老王（它平时怎么叫你）", "half": True},
    {"key": "ai_name", "card": "A", "kind": "text", "label": "它叫什么", "hint": "比如：小账（它自称什么）", "half": True},
    {"key": "greeting", "card": "A", "kind": "text", "label": "开场白", "hint": "打开 App 时它说的第一句话，可留空"},
    # B 对话与记忆
    {"key": "memory_enabled", "card": "B", "kind": "switch", "label": "记住聊过的事"},
    {"key": "history_turns", "card": "B", "kind": "slider", "label": "带最近几轮对话", "min": 2, "max": 10, "divisions": 8},
    {"key": "summary_every", "card": "B", "kind": "slider", "label": "每几条对话自动总结一次", "min": 6, "max": 30, "divisions": 24},
    {"key": "summary_len", "card": "B", "kind": "text", "label": "摘要长度", "hint": "字数，比如 200", "cast": "int", "default": 200, "half": True},
    {"key": "profile_limit", "card": "B", "kind": "text", "label": "档案最多记几条", "hint": "条数，比如 20", "cast": "int", "default": 20, "half": True},
    # C 主动消息
    {"key": "proactive_enabled", "card": "C", "kind": "switch", "label": "它会主动找我说话"},
    {"key": "proactive_time", "card": "C", "kind": "text", "label": "每天几点（可写多个，用逗号隔开）", "hint": "21:30，多个用逗号隔开", "default": "21:30"},
    {"key": "proactive_skip_if_logged", "card": "C", "kind": "switch", "label": "当天已记账就不提醒"},
    {"key": "proactive_source", "card": "C", "kind": "choice", "label": "说什么", "default": "template",
     "options": [("template", "本地模板（不花钱）"), ("model", "让模型现写（约 ¥0.001）")]},
    # D 模型与花费
    {"key": "base_url", "card": "D", "kind": "text", "label": "接口地址（OpenAI 兼容都能填）", "hint": "https://api.deepseek.com", "default": DEFAULT_BASE_URL},
    {"key": "api_key", "card": "D", "kind": "password", "hint": "sk-…"},
    {"key": "chat_model", "card": "D", "kind": "text", "label": "聊天模型", "hint": "deepseek-flash（填模型名，任何兼容接口都行）", "default": DEFAULT_MODEL},
    {"key": "model", "card": "D", "kind": "text", "label": "记账模型", "hint": "deepseek-flash", "default": DEFAULT_MODEL},
    {"key": "temperature_chat", "card": "D", "kind": "slider", "label": "聊天的随机性（温度）", "min": 0, "max": 1.5, "divisions": 15, "decimals": 1},
    {"key": "max_tokens", "card": "D", "kind": "text", "label": "单次回复上限（token）", "hint": "512", "cast": "int", "default": 512},
    {"key": "thinking", "card": "D", "kind": "switch", "label": "思考模式（更准，但更贵更慢）"},
    {"key": "alert_single", "card": "D", "kind": "text", "label": "单次超过 ¥", "hint": "0.05", "cast": "float", "default": 0.05, "half": True},
    {"key": "alert_month", "card": "D", "kind": "text", "label": "每月累计超过 ¥", "hint": "10", "cast": "float", "default": 10.0, "half": True},
]

CARD_SPECS: list[tuple[str, str, str]] = [
    ("A", "A. 角色卡", "它会照这段话来演。写得越像人，越有活人感；大约 200 token 最划算。"),
    ("B", "B. 对话与记忆", "记忆分三层：档案（每轮都带，约 120 token）、最近几轮对话、偶尔生成的摘要。账本永远不预先塞给它，只在你要查的时候去翻；问旧事时会按关键词去翻旧摘要。"),
    ("C", "C. 主动消息", "到设定时间说一句，一天最多 2 条；手机/电脑打包版在后台或关掉后也会弹系统通知，桌面开发版只在应用内提醒。默认本地模板不花钱。"),
    ("D", "D. 模型与花费", "Key 只存在这台设备上。记账用小模型就够，聊天想更像人可以用 pro。"),
    ("E", "E. 导出", "角色卡和账本分开导出，方便分享或换设备。"),
    ("F", "F. 账本与数据", "备份、清空、数据位置都在这里。"),
]
CARD_INDEX = {code: (title, hint) for code, title, hint in CARD_SPECS}


class AiSettingsView:
    """「AI 设置」页：2.2 先做界面和保存，3.0 才真正生效。"""

    def __init__(self, app: "App"):
        self.app = app
        self.page = app.page

    # ------------------------------------------------------------ 小工具
    @staticmethod
    def _hint(text: str) -> ft.Control:
        return ft.Text(text, size=10, color=ft.Colors.GREY_500)

    def _card(self, title: str, hint: str, controls: list[ft.Control]) -> ft.Control:
        return ft.Container(
            bgcolor=ft.Colors.GREY_50,
            border_radius=14,
            padding=ft.Padding(14, 12, 14, 14),
            content=ft.Column(
                [
                    ft.Text(title, size=13, weight=ft.FontWeight.BOLD, color=ft.Colors.GREY_800),
                    self._hint(hint),
                ]
                + controls,
                spacing=10,
            ),
        )

    def _title(self, text: str) -> ft.Control:
        return ft.Text(text, size=11, color=ft.Colors.GREY_600)

    def _field(self, value: str, hint: str, *, multiline: bool = False, password: bool = False) -> ft.TextField:
        return ft.TextField(
            value=value or "",
            hint_text=hint,
            multiline=multiline,
            min_lines=6 if multiline else 1,
            max_lines=12 if multiline else 1,
            text_size=12 if multiline else 14,
            password=password,
            can_reveal_password=password,
            border=ft.OutlineInputBorder(border_radius=10),
        )

    def _dropdown(self, value: str, options: list[tuple[str, str]]) -> ft.Dropdown:
        return ft.Dropdown(
            value=value,
            options=[ft.DropdownOption(key=key, text=text) for key, text in options],
            text_size=13,
            border=ft.OutlineInputBorder(border_radius=10),
        )

    # ------------------------------------------------------------ 控件与取值
    def _format_value(self, spec: dict, value) -> str:
        if spec.get("decimals"):
            try:
                return f"{float(value):.1f}"
            except (TypeError, ValueError):
                return "0.0"
        return str(value)

    def _build_controls(self) -> dict:
        """按 SETTING_FIELDS 生成全部控件。加字段、换控件类型都只改清单。"""
        settings = self.app.settings
        controls: dict = {}
        self._value_labels: dict = {}
        for spec in SETTING_FIELDS:
            key = spec["key"]
            kind = spec["kind"]
            if kind == "slider":
                label = ft.Text(self._format_value(spec, settings.get(key)), size=12, color=ft.Colors.GREY_700)
                controls[key + "_label"] = label
                self._value_labels[key] = label
                controls[key] = ft.Slider(
                    value=float(settings.get(key) if settings.get(key) is not None else spec.get("min", 0)),
                    min=spec["min"],
                    max=spec["max"],
                    divisions=spec["divisions"],
                    label="{value}",
                    on_change=lambda e, lbl=label, sp=spec: self._set_text(lbl, self._format_value(sp, e.control.value)),
                )
            elif kind == "switch":
                controls[key] = ft.Switch(value=bool(settings.get(key)), label=spec.get("label") or "")
            elif kind == "choice":
                controls[key] = self._dropdown(settings.get(key) or spec.get("default"), spec["options"])
            else:
                value = settings.get(key)
                controls[key] = self._field(
                    "" if value is None else str(value),
                    spec.get("hint") or "",
                    multiline=bool(spec.get("multiline")),
                    password=kind == "password",
                )
        return controls

    @staticmethod
    def _read_setting(spec: dict, control) -> object:
        """把控件读回配置值。类型转换只在这里，页面布局怎么改都不影响。"""
        kind = spec["kind"]
        if kind == "switch":
            return bool(control.value)
        if kind == "choice":
            return control.value or spec.get("default")
        if kind == "slider":
            value = float(control.value)
            return round(value, 2) if spec.get("decimals") else int(round(value))
        text = (control.value or "").strip()
        cast = spec.get("cast", "str")
        if cast == "int":
            try:
                return int(float(text))
            except (TypeError, ValueError):
                return int(spec.get("default") or 0)
        if cast == "float":
            try:
                return float(text)
            except (TypeError, ValueError):
                return float(spec.get("default") or 0)
        return text or str(spec.get("default") or "")

    # ------------------------------------------------------------ 打开页面
    def open(self) -> None:
        c = self._build_controls()

        # 提示与状态
        test_status = ft.Text("", size=11, color=ft.Colors.GREY_600)
        preset_row = ft.Row([], spacing=6, wrap=True)

        def pick_tokens(n: int) -> None:
            c["max_tokens"].value = str(n)
            self.page.update()

        for preset in (512, 1024, 2048, 4096):
            preset_row.controls.append(
                ft.OutlinedButton(
                    str(preset),
                    height=30,
                    style=ft.ButtonStyle(padding=ft.Padding(10, 0, 10, 0)),
                    on_click=lambda _e, n=preset: pick_tokens(n),
                )
            )

        def edit_memory(_e=None) -> None:
            self.app.dialogs.open_memory()

        def export_card(_e=None) -> None:
            self.app.export_file("card")

        def export_ledger(_e=None) -> None:
            self.app.export_file("ledger")

        def export_all(_e=None) -> None:
            self.app.export_file("all")

        def import_card(_e=None) -> None:
            self._toast("导入角色卡要等 3.0 一起做，先手动粘贴进角色卡框里也行")

        # -------------------------------------------------- 拼页面
        cards: list[ft.Control] = [
            ft.Container(height=2),
            self._card(
                *CARD_INDEX["A"],
                [
                    c["persona"],
                    ft.Row([ft.Column([self._title("怎么称呼你"), c["user_name"]], spacing=4, expand=True),
                            ft.Column([self._title("它叫什么"), c["ai_name"]], spacing=4, expand=True)], spacing=10),
                    ft.Column([self._title("开场白"), c["greeting"]], spacing=4),
                ],
            ),
            self._card(
                *CARD_INDEX["B"],
                [
                    c["memory_enabled"],
                    ft.Column([ft.Row([self._title("带最近几轮对话"), c["history_turns_label"]], alignment=ft.MainAxisAlignment.SPACE_BETWEEN), c["history_turns"]], spacing=0),
                    ft.Column([ft.Row([self._title("每几条对话自动总结一次"), c["summary_every_label"]], alignment=ft.MainAxisAlignment.SPACE_BETWEEN), c["summary_every"]], spacing=0),
                    ft.Row([ft.Column([self._title("摘要长度"), c["summary_len"]], spacing=4, expand=True),
                            ft.Column([self._title("档案最多记几条"), c["profile_limit"]], spacing=4, expand=True)], spacing=10),
                    ft.Row([ft.TextButton("查看 / 编辑记忆档案", on_click=edit_memory, style=ft.ButtonStyle(padding=ft.Padding(0, 0, 0, 0)))], spacing=0),
                ],
            ),
            self._card(
                *CARD_INDEX["C"],
                [
                    c["proactive_enabled"],
                    ft.Column([self._title("每天几点（可写多个，用逗号隔开）"), c["proactive_time"]], spacing=4),
                    c["proactive_skip_if_logged"],
                    ft.Column([self._title("说什么"), c["proactive_source"]], spacing=4),
                ],
            ),
            self._card(
                *CARD_INDEX["D"],
                [
                    ft.Column([self._title("接口地址（OpenAI 兼容都能填）"), c["base_url"]], spacing=4),
                    c["api_key"],
                    ft.Row([ft.TextButton("测试连接", on_click=lambda _e: self._test(c["api_key"], test_status, c["chat_model"], c["max_tokens"], c["base_url"]), style=ft.ButtonStyle(padding=ft.Padding(0, 0, 0, 0))), test_status], spacing=10),
                    ft.Column([self._title("聊天模型"), c["chat_model"]], spacing=4),
                    ft.Column([self._title("记账模型"), c["model"]], spacing=4),
                    ft.Column([ft.Row([self._title("聊天的随机性（温度）"), c["temperature_chat_label"]], alignment=ft.MainAxisAlignment.SPACE_BETWEEN), c["temperature_chat"]], spacing=0),
                    ft.Row([ft.Column([self._title("单次回复上限（token）"), c["max_tokens"]], spacing=4, expand=True)], spacing=10),
                    preset_row,
                    c["thinking"],
                    ft.Text("花费提醒（超过才提醒，平时不打扰）", size=11, color=ft.Colors.GREY_600),
                    ft.Row([ft.Column([self._title("单次超过 ¥"), c["alert_single"]], spacing=4, expand=True),
                            ft.Column([self._title("每月累计超过 ¥"), c["alert_month"]], spacing=4, expand=True)], spacing=10),
                    self._hint(usage_hint(load_usage())),
                ],
            ),
            self._card(
                *CARD_INDEX["E"],
                [
                    ft.Row([ft.TextButton("导出角色卡", on_click=export_card, style=ft.ButtonStyle(padding=ft.Padding(0, 0, 0, 0))),
                            ft.TextButton("导出账本", on_click=export_ledger, style=ft.ButtonStyle(padding=ft.Padding(0, 0, 0, 0)))], spacing=14),
                    ft.Row([ft.TextButton("导出全部", on_click=export_all, style=ft.ButtonStyle(padding=ft.Padding(0, 0, 0, 0))),
                            ft.TextButton("导入角色卡", on_click=import_card, style=ft.ButtonStyle(padding=ft.Padding(0, 0, 0, 0)))], spacing=14),
                ],
            ),
            self._card(
                *CARD_INDEX["F"],
                [
                    ft.Row(
                        [
                            ft.TextButton("导入备份", on_click=lambda _e: self.app.dialogs.open_import(),
                                          style=ft.ButtonStyle(padding=ft.Padding(0, 0, 0, 0))),
                            ft.TextButton("查看快照", on_click=lambda _e: self.app.dialogs.open_snapshots(),
                                          style=ft.ButtonStyle(padding=ft.Padding(0, 0, 0, 0))),
                            ft.TextButton("清空账本", on_click=lambda _e: self.app.dialogs.open_clear(),
                                          style=ft.ButtonStyle(color=ft.Colors.RED_400, padding=ft.Padding(0, 0, 0, 0))),
                        ],
                        spacing=14,
                    ),
                    self._hint(f"{backup_hint(self.app.backup_time)} · 快照 {len(snapshot_rows())} 份（每天自动留一份，清空前也留）"),
                    ft.Text(f"数据目录：{DATA_DIR}", size=10, color=ft.Colors.GREY_500, selectable=True, max_lines=3),
                ],
            ),
            ft.FilledButton("保存设置", height=46, on_click=lambda _e: self._save(c)),
            self._hint("保存后立即生效。手机/电脑打包版第一次打开主动消息时会申请通知权限。"),
            ft.Container(height=16),
        ]

        view = ft.View(
            route="/settings",
            appbar=ft.AppBar(
                title=ft.Text("设置", size=16, weight=ft.FontWeight.BOLD),
                bgcolor=ft.Colors.GREY_50,
                center_title=False,
                leading=ft.IconButton(ft.Icons.ARROW_BACK, on_click=lambda _e: self.close()),
            ),
            bgcolor=ft.Colors.WHITE,
            padding=0,
            spacing=0,
            controls=[
                ft.ListView(
                    controls=cards,
                    expand=True,
                    spacing=12,
                    padding=ft.Padding(14, 4, 14, 24),
                )
            ],
        )
        self.page.views.append(view)
        self.page.update()

    def close(self) -> None:
        if len(self.page.views) > 1:
            self.page.views.pop()
        self.page.update()

    # ------------------------------------------------------------ 行为
    def _set_text(self, control: ft.Text, value) -> None:
        control.value = str(value)
        try:
            self.page.update()
        except Exception:
            pass

    def _toast(self, text: str) -> None:
        self.page.show_dialog(ft.SnackBar(ft.Text(text), duration=3000))

    def _test(self, key_field, status, chat_model, tokens_field, base_url_field=None) -> None:
        status.value = "正在测试…"
        self.page.update()
        settings = {
            "provider": DEFAULT_PROVIDER,
            "base_url": ((base_url_field.value if base_url_field else "") or DEFAULT_BASE_URL).strip(),
            "model": ((chat_model.value or "").strip() or DEFAULT_MODEL),
            "api_key": (key_field.value or "").strip(),
        }

        def work() -> None:
            try:
                reply = test_key(settings)
                status.value = f"连接正常（{reply[:16]}）"
            except AIError as exc:
                status.value = str(exc)
            except Exception as exc:  # noqa: BLE001
                status.value = f"{type(exc).__name__}: {exc}"
            try:
                self.page.update()
            except Exception:
                pass

        try:
            self.page.run_thread(work)
        except Exception:
            work()

    def _save(self, controls: dict) -> None:
        """按清单把控件读回配置，不认识具体字段名；加字段不用改这里。"""
        for spec in SETTING_FIELDS:
            key = spec["key"]
            control = controls.get(key)
            if control is None:
                continue
            self.app.settings[key] = self._read_setting(spec, control)
        save_settings(self.app.settings)
        self.close()
        self.app.notify.on_settings_saved()
        self._toast("已保存")


class App:
    """应用外壳：持有状态，负责启动、刷新、事件分发。"""

    def __init__(self, page: ft.Page):
        self.page = page
        self.tab = "chat"
        self.month = date.today().replace(day=1)
        self.records = load_records()
        self.backup_time = load_backup_time()
        self.file_picker = ft.FilePicker()
        self.clipboard = ft.Clipboard()
        self.settings = load_settings()
        self.messages: list[Msg] = load_chat()

        self.input_tf = ft.TextField(
            hint_text="说一句话…",
            multiline=True,
            min_lines=1,
            max_lines=4,
            expand=True,
            border=ft.OutlineInputBorder(border_radius=12),
            content_padding=ft.Padding(12, 10, 12, 10),
            on_submit=lambda _e: self.on_send(),
        )
        self.input_row: ft.Control | None = None
        self.body = ft.Container(expand=True)
        self.chat_list = ft.ListView(
            expand=True,
            auto_scroll=True,
            spacing=10,
            padding=ft.Padding(12, 10, 12, 12),
        )
        self.spend_text = ft.Text("¥0.00", size=24, weight=ft.FontWeight.BOLD)
        self.sub_text = ft.Text("", size=11, color=ft.Colors.GREY_600)
        self.tabs = ft.SegmentedButton(
            segments=[
                ft.Segment(value="chat", label=ft.Text("记账")),
                ft.Segment(value="list", label=ft.Text("明细")),
                ft.Segment(value="stats", label=ft.Text("统计")),
            ],
            selected=[self.tab],
            show_selected_icon=False,
            allow_empty_selection=False,
            on_change=self.on_tab_change,
        )

        # 视图对象：各管一块界面，App 只把状态和回调交给它们
        self.chat = ChatController(self)
        self.proactive = Proactive(self)
        self.notify = SystemNotifications(self)
        self.chat_view = ChatView(self)
        self.list_view = ListView(self)
        self.stats_view = StatsView(self)
        self.dialogs = Dialogs(self)
        self.ai_view = AiSettingsView(self)

    def open_ai_settings(self) -> None:
        self.ai_view.open()

    def on_view_pop(self, _e=None) -> None:
        """安卓返回键：从「AI 设置」页退回来。"""
        if len(self.page.views) > 1:
            self.page.views.pop()
            self.page.update()

    def build_add_button(self) -> ft.Control:
        return ft.Container(
            content=ft.Icon(ft.Icons.ADD, size=20, color=ft.Colors.WHITE),
            width=34,
            height=34,
            border_radius=17,
            bgcolor=PRIMARY,
            alignment=ft.Alignment.CENTER,
            tooltip="手动记一笔",
            on_click=lambda _e: self.dialogs.open_add(),
            ink=True,
        )

    def sheet_height(self) -> int:
        """底部面板高度：跟随窗口，但不至于顶到状态栏。"""
        window_height = self.page.height or 800
        return int(max(340, min(560, window_height * 0.62)))

    def setup(self) -> None:
        self.page.title = APP_NAME
        self.page.bgcolor = ft.Colors.WHITE
        self.page.padding = 0
        try:
            self.page.window.width = 430
            self.page.window.height = 900
            self.page.window.min_width = 340
        except Exception:
            pass
        try:
            self.page.on_error = self.on_page_error
        except Exception:
            pass
        try:
            self.page.on_view_pop = self.on_view_pop
        except Exception:
            pass
        for service in (self.file_picker, self.clipboard):
            try:
                self.page.services.append(service)
            except Exception:
                pass

        self.input_row = self.build_input_bar()
        self.page.add(
            ft.SafeArea(
                content=ft.Column(
                    [
                        self.build_header(),
                        ft.Container(
                            content=ft.Row(
                                [
                                    self.tabs,
                                    ft.Container(expand=True),
                                    self.build_add_button(),
                                ],
                                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                            ),
                            padding=ft.Padding(12, 0, 12, 6),
                        ),
                        self.body,
                        self.input_row,
                    ],
                    spacing=0,
                    expand=True,
                ),
                expand=True,
            )
        )
        self.refresh()
        self.schedule_proactive()
        self.notify.attach()
        self.notify.schedule()

    def ledger_changed(self) -> None:
        """账本变了（记过账 / 清空 / 恢复）后刷新系统里的提醒排程。"""
        try:
            self.notify.schedule()
        except Exception:  # noqa: BLE001
            pass

    def schedule_proactive(self) -> None:
        """每分钟看一眼有没有到点；只在页面活着的时候跑。"""
        try:
            self.page.run_task(self._proactive_loop)
        except Exception:
            pass

    async def _proactive_loop(self) -> None:
        while True:
            await asyncio.sleep(45)
            try:
                self.check_proactive()
            except Exception:
                pass

    def check_proactive(self) -> None:
        # 已退到后台且系统通知可用时，到点由系统弹；应用内不再重复插一条。
        if not getattr(self.notify, "foreground", True) and self.notify.available:
            return
        line = self.proactive.due(datetime.now())
        if not line:
            return
        self.messages.append(Msg(role="ai", text=line, kind="chat"))
        save_chat(self.messages)
        self.refresh()

    def build_header(self) -> ft.Control:
        return ft.Container(
            content=ft.Column(
                [
                    ft.Row(
                        [
                            ft.Column(
                                [
                                    ft.Text("本月支出", size=11, color=ft.Colors.GREY_600),
                                    self.spend_text,
                                ],
                                spacing=0,
                            ),
                            ft.Container(expand=True),
                            ft.IconButton(
                                icon=ft.Icons.SETTINGS,
                                icon_size=22,
                                on_click=lambda _e: self.dialogs.open_settings(),
                                tooltip="设置",
                            ),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    self.sub_text,
                ],
                spacing=2,
            ),
            padding=ft.Padding(16, 12, 8, 4),
        )

    def build_input_bar(self) -> ft.Control:
        return ft.Container(
            content=ft.Row(
                [
                    self.input_tf,
                    ft.IconButton(
                        icon=ft.Icons.ARROW_UPWARD,
                        icon_color=ft.Colors.WHITE,
                        bgcolor=PRIMARY,
                        icon_size=20,
                        tooltip="发送",
                        on_click=lambda _e: self.on_send(),
                    ),
                ],
                spacing=8,
                vertical_alignment=ft.CrossAxisAlignment.END,
            ),
            padding=ft.Padding(12, 8, 12, 12),
            border=ft.Border(top=ft.BorderSide(1, ft.Colors.GREY_200)),
        )

    # -------------------------------------------------------- 存储与备份

    def copy_text(self, text: str) -> bool:
        try:
            self.page.run_task(self._copy_text(text))
            return True
        except Exception:
            return False

    async def _copy_text(self, text: str) -> None:
        try:
            await self.clipboard.set(text)
        except Exception:
            pass

    def toast(self, text: str) -> None:
        try:
            self.page.show_dialog(ft.SnackBar(ft.Text(text, size=13), duration=3000))
        except Exception:
            pass

    def export_file(self, kind: str) -> None:
        """导出角色卡 / 账本 / 全部。

        手机 / 网页：弹系统「另存为」，用户自己选位置（手机一般是「下载」）；
        桌面：直接写进应用目录再把完整路径摆出来——桌面的另存为窗口在部分机器上
        会卡住不返回（2026-12-11 实测），宁可少一步也不让按钮点了没反应。
        任何一步失败都会退回「写进应用目录 + 显示路径」。
        """
        name, text = export_payload(kind, self.records, self.settings)

        def fallback(reason: str) -> None:
            path = os.path.join(DATA_DIR, name)
            try:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(text)
            except OSError as exc:
                self.dialogs.show_path("导出失败", f"写文件失败：{exc}", DATA_DIR)
                return
            self.dialogs.show_path(
                "已导出（存在应用目录）",
                f"{reason}，已改存到应用自己的文件夹。可以点「复制内容」直接发给别人，"
                "或用设置里的「导入备份」读回来。",
                path,
                text,
            )

        if not self._can_pick_save_path():
            fallback("桌面版不走系统保存窗口")
            return

        async def choose() -> None:
            try:
                path = await self.file_picker.save_file(
                    dialog_title="保存导出文件",
                    file_name=name,
                    file_type=ft.FilePickerFileType.CUSTOM,
                    allowed_extensions=["json"],
                    src_bytes=text.encode("utf-8"),
                )
            except Exception as exc:  # noqa: BLE001 - 各平台抛的异常不一样
                fallback(f"系统保存窗口打不开（{type(exc).__name__}）")
                return
            if not path:
                self.toast("已取消，没有导出")
                return
            self._ensure_export_written(path, text, name)
            self.dialogs.show_path(
                "已导出",
                "文件已存到你选的位置。要发给别人，可以点「复制内容」粘到微信或备忘录。",
                path,
                text,
            )

        try:
            self.page.run_task(choose)
        except Exception as exc:  # noqa: BLE001
            fallback(f"这台设备不支持选保存位置（{type(exc).__name__}）")

    def _can_pick_save_path(self) -> bool:
        """手机和浏览器里能弹系统保存窗口；桌面版直接落盘，避免保存窗口卡住。"""
        try:
            if self.page.web or self.page.platform.is_mobile():
                return True
            return False
        except Exception:  # noqa: BLE001
            return False

    def _ensure_export_written(self, path: str, text: str, name: str) -> None:
        """有的平台（桌面 / 个别安卓机型）选完位置只给路径、不落盘，这里补写一次。"""
        try:
            if os.path.exists(path) and os.path.getsize(path) > 0:
                return
            if os.path.isdir(path):
                path = os.path.join(path, name)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            pass

    # -------------------------------------------------------- 刷新

    def refresh(self) -> None:
        month_rows = self.list_view.month_records()
        spend = sum(r["amount"] for r in month_rows if r.get("type") == "expense")
        income = sum(r["amount"] for r in month_rows if r.get("type") == "income")
        self.spend_text.value = money(spend)
        self.sub_text.value = f"收入 {money(income)}    结余 {money(income - spend)}"

        if self.tab == "chat":
            self.chat_list.controls = self.chat_view.build_bubbles()
            if self.body.content is not self.chat_list:
                self.body.content = self.chat_list
        elif self.tab == "list":
            self.body.content = self.list_view.build_list()
        else:
            self.body.content = self.stats_view.build_stats()

        if self.input_row is not None:
            self.input_row.visible = self.tab == "chat"
        try:
            self.page.update()
        except Exception:
            pass

    def on_tab_change(self, e: ft.ControlEvent) -> None:
        selected = list(e.control.selected or [])
        if selected:
            self.tab = selected[0]
            self.tabs.selected = [self.tab]
            try:
                save_partial_chat(self.messages)  # 切页时把手里的半截文本落盘
            except Exception:  # noqa: BLE001
                pass
            self.refresh()

    # -------------------------------------------------------- 记账页（聊天）

    def on_send(self, _e=None) -> None:
        text = (self.input_tf.value or "").strip()
        if not text:
            return
        self.input_tf.value = ""
        self.messages.append(Msg(role="user", text=text, ts=datetime.now().isoformat(timespec="seconds")))
        self.start_parse(text)

    def on_retry(self, text: str) -> None:
        if not (text or "").strip():
            return
        self.start_parse(text)

    def replace_message(self, old: Msg, new: Msg) -> None:
        for i, m in enumerate(self.messages):
            if m is old:
                self.messages[i] = new
                return
        self.messages.append(new)

    def start_parse(self, text: str) -> None:
        pending = Msg(role="ai", pending=True, retry=text)
        self.messages.append(pending)
        self.refresh()
        settings = dict(self.settings)
        # 流式刷新节流：每 80ms 最多重画一次；每 2 秒最多落盘一次半截文本
        pacing = {"last_ui": 0.0, "last_save": 0.0}

        def on_delta(full_text: str) -> None:
            pending.text = full_text
            now = time.time()
            if now - pacing["last_ui"] >= 0.08:
                pacing["last_ui"] = now
                self.refresh()
            if now - pacing["last_save"] >= 2.0:
                pacing["last_save"] = now
                try:
                    save_partial_chat(self.messages)  # 中途退出也留下已经收到的那部分
                except Exception:  # noqa: BLE001 - 落盘失败不影响这一轮
                    pass

        def work() -> None:
            notes: list[str] = []
            try:
                reply, items = ai_ask(
                    text,
                    settings,
                    self.records,
                    history=self.chat.history(),
                    on_usage=lambda info: notes.append(info["alert"]) if info.get("alert") else None,
                    on_delta=on_delta,
                )
                if not items:
                    items = recover_missing_draft(text, reply, settings, history=self.chat.history())
                if items:
                    pending.items = items
                    pending.text = reply if reply else ""
                    pending.pending = False
                else:
                    self.replace_message(pending, Msg(role="ai", text=reply, kind="chat"))
                for note in notes:
                    self.messages.append(Msg(role="ai", text=note, kind="notice"))
            except AIError as exc:
                self.replace_message(pending, Msg(role="error", text=str(exc), detail=exc.detail, retry=text))
            except Exception as exc:  # noqa: BLE001
                self.replace_message(
                    pending,
                    Msg(role="error", text="程序出了点问题", detail=f"{type(exc).__name__}: {exc}", retry=text),
                )
            save_chat(self.messages)
            self.refresh()
            try:
                summarize_recent(self.messages, settings)
            except Exception:  # noqa: BLE001 - 摘要失败不影响这轮对话
                pass

        try:
            self.page.run_thread(work)
        except Exception:
            work()

    def on_save(self, index: int) -> None:
        if index >= len(self.messages):
            return
        msg = self.messages[index]
        saved = 0
        for item in msg.items:
            try:
                amount = round(float(item.get("amount") or 0), 2)
            except (TypeError, ValueError):
                continue
            if amount <= 0:
                continue
            self.records.append(
                {
                    "id": uuid.uuid4().hex[:12],
                    "type": "income" if item.get("type") == "income" else "expense",
                    "amount": amount,
                    "category": item.get("category") if item.get("category") in CATEGORIES else "其他",
                    "note": (item.get("note") or "").strip()[:24],
                    "date": self.safe_date(item.get("date")),
                    "created": datetime.now().timestamp(),
                }
            )
            saved += 1
        if not saved:
            msg.role = "error"
            msg.text = "没有金额大于 0 的账"
            self.refresh()
            return
        msg.saved = True
        save_records(self.records)
        self.backup_time = write_backup(self.records, self.messages)
        self.ledger_changed()
        save_chat(self.messages)
        self.refresh()

    def safe_date(self, text) -> str:
        try:
            return datetime.strptime(str(text).strip(), "%Y-%m-%d").date().isoformat()
        except ValueError:
            return today_str()

    def update_item(self, msg_index: int, item_index: int, key: str, value) -> None:
        try:
            item = self.messages[msg_index].items[item_index]
        except (IndexError, TypeError):
            return
        if key == "amount":
            try:
                item["amount"] = round(float(value or 0), 2)
            except (TypeError, ValueError):
                pass
        elif key == "date":
            item["date"] = self.safe_date(value) if value and len(str(value)) == 10 else value
        else:
            item[key] = value

    def toggle_item(self, msg_index: int, item_index: int) -> None:
        try:
            item = self.messages[msg_index].items[item_index]
        except (IndexError, TypeError):
            return
        item["type"] = "income" if item.get("type") != "income" else "expense"
        self.refresh()

    def drop_item(self, msg_index: int, item_index: int) -> None:
        try:
            self.messages[msg_index].items.pop(item_index)
        except (IndexError, TypeError):
            return
        if not self.messages[msg_index].items:
            self.messages.pop(msg_index)
        self.refresh()

    def clear_all(self) -> str:
        """清空账本和聊天；清空前先另存一份独立快照，返回快照路径（失败为空串）。

        顺序很重要：先快照、后清空。backup.json 会被下面的 write_backup 覆盖成空账本，
        所以恢复只能靠快照，不能靠 backup.json。
        """
        snapshot = save_snapshot(self.records, self.messages, reason="清空前")
        self.records.clear()
        save_records(self.records)
        self.messages.clear()
        save_chat([])
        self.backup_time = write_backup(self.records, self.messages)
        self.ledger_changed()
        self.refresh()
        return snapshot

    def on_page_error(self, *args) -> None:
        detail = ""
        try:
            detail = str(getattr(args[0], "data", args[0])) if args else ""
        except Exception:
            detail = ""
        self.messages.append(Msg(role="error", text="程序出了点问题", detail=detail[:800]))
        try:
            self.refresh()
        except Exception:
            pass

    # -------------------------------------------------------- 入口


def main(page: ft.Page) -> None:
    App(page).setup()


def run() -> None:
    ft.run(main, assets_dir="assets")


if __name__ == "__main__":
    run()
