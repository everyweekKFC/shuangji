"""爽记 —— 一句话记账。

v1.0（2026-12）：只接 DeepSeek，聊天式界面。本地规则解析已封存到
`local_parser_backup.py`，本文件不再调用。

运行：python main.py
打包：把整个文件夹传到 GitHub，Actions 会自动出 APK。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import flet as ft

APP_NAME = "爽记"
DEFAULT_PROVIDER = "DeepSeek"
DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"

DEFAULT_SETTINGS = {
    "provider": DEFAULT_PROVIDER,
    "base_url": DEFAULT_BASE_URL,
    "model": DEFAULT_MODEL,
    "api_key": "",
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


# ---------------------------------------------------------------- 存储


def data_dir() -> str:
    candidates = []
    env_dir = os.getenv("FLET_APP_STORAGE_DATA")
    temp_root = os.path.abspath(tempfile.gettempdir()).lower()
    # 手机上 flet 把这里指向 App 自己的沙盒目录；桌面上 flet 默认塞进临时目录，
    # 那就不要用，改用 %APPDATA%，否则数据会随临时文件夹被清掉。
    if env_dir and not os.path.abspath(env_dir).lower().startswith(temp_root):
        candidates.append(env_dir)
    appdata = os.getenv("APPDATA")
    if appdata:
        candidates.append(os.path.join(appdata, "Shuangji"))
    candidates.append(os.path.join(os.path.expanduser("~"), ".shuangji"))
    if env_dir:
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


def money(value: float) -> str:
    return f"¥{value:,.2f}"


def today_str() -> str:
    return date.today().isoformat()


# ---------------------------------------------------------------- AI


class AIError(Exception):
    def __init__(self, message: str, detail: str = ""):
        super().__init__(message)
        self.detail = detail


def _post_json(url: str, payload: dict, api_key: str, timeout: int = 45) -> dict:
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
        detail = f"HTTP {exc.code}\n{raw[:600]}"
        if exc.code == 401:
            raise AIError("Key 不对或已失效，去设置里重新填", detail) from exc
        if exc.code == 402:
            raise AIError("账户余额不足，去 platform.deepseek.com 充点钱", detail) from exc
        if exc.code == 429:
            raise AIError("请求太频繁了，等几秒再发", detail) from exc
        if 500 <= exc.code < 600:
            raise AIError("DeepSeek 服务器出错了，稍后再试", detail) from exc
        raise AIError(f"请求失败（HTTP {exc.code}）", detail) from exc
    except urllib.error.URLError as exc:
        raise AIError("网络连不上，检查网络或 VPN", f"{exc}") from exc
    except TimeoutError as exc:
        raise AIError("等了太久没响应，检查网络或 VPN", f"{exc}") from exc
    except json.JSONDecodeError as exc:
        raise AIError("返回的不是 JSON", f"{exc}") from exc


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


def ai_parse(text: str, settings: dict, today: date | None = None) -> list[dict]:
    today = today or date.today()
    api_key = (settings.get("api_key") or "").strip()
    if not api_key:
        raise AIError("还没填 API Key，点右上角齿轮去填一个")
    base_url = (settings.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    model = (settings.get("model") or DEFAULT_MODEL).strip()
    user_text = (
        f"{text}\n\n今天是 {today.isoformat()}（{WEEKDAYS[today.weekday()]}）。"
        "请按规定 JSON 输出。"
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_text},
        ],
        "temperature": 0,
        "max_tokens": 900,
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
    parsed = _extract_json(content)
    items = _normalize_items(parsed, today)
    if not items:
        raise AIError("这句话里没认出金额", content[:600] or json.dumps(data, ensure_ascii=False)[:600])
    return items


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

    def to_dict(self) -> dict:
        return {
            "role": self.role,
            "text": self.text,
            "items": self.items,
            "detail": self.detail,
            "retry": self.retry,
            "saved": self.saved,
            "ts": self.ts,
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
        )


# ---------------------------------------------------------------- 界面


class App:
    def __init__(self, page: ft.Page):
        self.page = page
        self.tab = "chat"
        self.month = date.today().replace(day=1)
        self.records: list[dict] = load_json(RECORDS_FILE, [])
        if not isinstance(self.records, list):
            self.records = []
        settings = load_json(SETTINGS_FILE, {})
        self.settings = {**DEFAULT_SETTINGS, **(settings if isinstance(settings, dict) else {})}
        raw_chat = load_json(CHAT_FILE, {"messages": []})
        raw_msgs = raw_chat.get("messages") if isinstance(raw_chat, dict) else []
        self.messages: list[Msg] = [Msg.from_dict(m) for m in (raw_msgs or [])][-2:]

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

    # -------------------------------------------------------- 启动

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

        self.input_row = self.build_input_bar()
        self.page.add(
            ft.SafeArea(
                content=ft.Column(
                    [
                        self.build_header(),
                        ft.Container(content=self.tabs, padding=ft.Padding(12, 0, 12, 6)),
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
                                on_click=lambda _e: self.open_settings(),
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

    # -------------------------------------------------------- 刷新

    def refresh(self) -> None:
        month_rows = self.month_records()
        spend = sum(r["amount"] for r in month_rows if r.get("type") == "expense")
        income = sum(r["amount"] for r in month_rows if r.get("type") == "income")
        self.spend_text.value = money(spend)
        self.sub_text.value = f"收入 {money(income)}    结余 {money(income - spend)}"

        if self.tab == "chat":
            self.body.content = self.build_chat()
        elif self.tab == "list":
            self.body.content = self.build_list()
        else:
            self.body.content = self.build_stats()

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
            self.refresh()

    # -------------------------------------------------------- 记账页（聊天）

    def build_chat(self) -> ft.Control:
        bubbles: list[ft.Control] = []
        for index, msg in enumerate(self.messages):
            bubbles.append(self.build_bubble(index, msg))
        if not bubbles:
            bubbles.append(ft.Container(height=8))
        return ft.ListView(
            controls=bubbles,
            expand=True,
            auto_scroll=True,
            spacing=10,
            padding=ft.Padding(12, 10, 12, 12),
        )

    def build_bubble(self, index: int, msg: Msg) -> ft.Control:
        if msg.role == "user":
            return ft.Row(
                [
                    ft.Container(expand=True),
                    ft.Container(
                        content=ft.Text(msg.text, size=14, color=ft.Colors.WHITE),
                        bgcolor=PRIMARY,
                        padding=ft.Padding(12, 8, 12, 8),
                        border_radius=14,
                    ),
                ]
            )

        if msg.pending:
            return ft.Row(
                [
                    ft.Container(
                        content=ft.Row(
                            [
                                ft.ProgressRing(width=14, height=14, stroke_width=2, color=ft.Colors.GREY_500),
                                ft.Text("正在记账…", size=12, color=ft.Colors.GREY_600),
                            ],
                            spacing=8,
                        ),
                        padding=ft.Padding(12, 8, 12, 8),
                    )
                ]
            )

        if msg.role == "error":
            return ft.Container(
                content=ft.Column(
                    [
                        ft.Row(
                            [
                                ft.Icon(ft.Icons.INFO_OUTLINE, size=16, color=ft.Colors.GREY_600),
                                ft.Text(msg.text or "出错了", size=13, color=ft.Colors.GREY_800, expand=True),
                            ],
                            spacing=6,
                        ),
                        self.muted_detail(msg.detail),
                        ft.Row(
                            [
                                ft.TextButton(
                                    "重试",
                                    icon=ft.Icons.REFRESH,
                                    on_click=lambda _e, text=msg.retry: self.on_retry(text),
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
            )

        # AI 气泡
        controls: list[ft.Control] = []
        if msg.items:
            titles = "、".join(dict.fromkeys(i.get("category", "其他") for i in msg.items))
            controls.append(
                ft.Text(
                    f"{'已记账' if msg.saved else '拆出'} {len(msg.items)} 笔 · {titles}",
                    size=13,
                    weight=ft.FontWeight.BOLD,
                )
            )
            for item_index, item in enumerate(msg.items):
                controls.append(self.build_draft_editor(index, item_index, item, msg.saved))
            if not msg.saved:
                controls.append(
                    ft.Row(
                        [
                            ft.Container(expand=True),
                            ft.FilledButton(
                                f"保存这 {len(msg.items)} 笔",
                                height=38,
                                on_click=lambda _e, i=index: self.on_save(i),
                            ),
                        ]
                    )
                )
            else:
                controls.append(ft.Text("已保存", size=11, color=ft.Colors.GREY_500))
        else:
            controls.append(ft.Text(msg.text or "好的", size=13))

        return ft.Container(
            content=ft.Column(controls, spacing=8),
            bgcolor=ft.Colors.GREY_100,
            padding=ft.Padding(12, 10, 12, 10),
            border_radius=14,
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
            on_change=lambda e, i=item_index: self.update_item(msg_index, i, "amount", e.control.value),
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
            on_select=lambda e, i=item_index: self.update_item(msg_index, i, "category", e.control.value),
        )
        type_button = ft.TextButton(
            "支出" if not is_income else "收入",
            disabled=disabled,
            style=ft.ButtonStyle(color=color, text_style=ft.TextStyle(size=12)),
            on_click=lambda _e, i=item_index: self.toggle_item(msg_index, i),
        )
        note_field = ft.TextField(
            value=item.get("note", ""),
            hint_text="备注",
            text_size=13,
            expand=True,
            disabled=disabled,
            content_padding=ft.Padding(8, 6, 8, 6),
            border=ft.OutlineInputBorder(border_radius=10),
            on_change=lambda e, i=item_index: self.update_item(msg_index, i, "note", e.control.value),
        )
        date_field = ft.TextField(
            value=item.get("date", today_str()),
            text_size=11,
            width=118,
            disabled=disabled,
            content_padding=ft.Padding(8, 6, 8, 6),
            border=ft.OutlineInputBorder(border_radius=10),
            on_change=lambda e, i=item_index: self.update_item(msg_index, i, "date", e.control.value),
        )
        remove_btn = ft.IconButton(
            icon=ft.Icons.CLOSE,
            icon_size=16,
            visible=not saved,
            tooltip="删掉这笔",
            on_click=lambda _e, i=item_index: self.drop_item(msg_index, i),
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

        def work() -> None:
            try:
                pending.items = ai_parse(text, settings)
                pending.text = text
                pending.pending = False
            except AIError as exc:
                self.replace_message(pending, Msg(role="error", text=str(exc), detail=exc.detail, retry=text))
            except Exception as exc:  # noqa: BLE001
                self.replace_message(
                    pending,
                    Msg(role="error", text="程序出了点问题", detail=f"{type(exc).__name__}: {exc}", retry=text),
                )
            self.save_chat()
            self.refresh()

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
        save_json(RECORDS_FILE, self.records)
        self.save_chat()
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

    def clear_all(self) -> None:
        self.records.clear()
        save_json(RECORDS_FILE, self.records)
        self.messages.clear()
        save_json(CHAT_FILE, {"messages": []})
        self.refresh()

    def save_chat(self) -> None:
        save_json(CHAT_FILE, {"messages": [m.to_dict() for m in self.messages[-2:]]})

    def trim_messages(self) -> None:
        if len(self.messages) > 200:
            self.messages = self.messages[-200:]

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

    # -------------------------------------------------------- 明细

    def month_records(self) -> list[dict]:
        prefix = self.month.strftime("%Y-%m")
        rows = [r for r in self.records if str(r.get("date", "")).startswith(prefix)]
        rows.sort(key=lambda r: (str(r.get("date", "")), r.get("created", 0)), reverse=True)
        return rows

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

    def build_month_bar(self) -> ft.Control:
        label = self.month.strftime("%Y 年 %m 月")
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
        year, month = self.month.year, self.month.month + delta
        while month < 1:
            month += 12
            year -= 1
        while month > 12:
            month -= 12
            year += 1
        self.month = date(year, month, 1)
        self.refresh()

    def build_record_row(self, row: dict) -> ft.Control:
        is_income = row.get("type") == "income"
        color = INCOME_COLOR if is_income else EXPENSE_COLOR
        sign = "+" if is_income else "-"
        return ft.Container(
            content=ft.Row(
                [
                    ft.Container(width=8, height=8, border_radius=4,
                                 bgcolor=CATEGORY_COLORS.get(row.get("category"), ft.Colors.GREY_400)),
                    ft.Column(
                        [
                            ft.Text(row.get("note") or row.get("category"), size=14, max_lines=1,
                                    overflow=ft.TextOverflow.ELLIPSIS),
                            ft.Text(row.get("category", "其他"), size=11, color=ft.Colors.GREY_600),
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
            on_click=lambda _e, r=row: self.open_edit(r),
            ink=True,
        )

    # -------------------------------------------------------- 统计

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
            key = row.get("category", "其他")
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
                    ft.Text(value, size=15, weight=ft.FontWeight.BOLD, color=color),
                ],
                spacing=2,
            ),
            padding=10,
            border_radius=12,
            bgcolor=ft.Colors.with_opacity(0.06, color),
            expand=True,
        )

    def build_trend(self) -> list[ft.Control]:
        months: list[tuple[str, float]] = []
        cursor = self.month
        for _ in range(6):
            prefix = cursor.strftime("%Y-%m")
            total = sum(r["amount"] for r in self.records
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

    def open_edit(self, row: dict) -> None:
        amount_field = ft.TextField(value=f"{row.get('amount', 0):.2f}", label="金额",
                                    keyboard_type=ft.KeyboardType.NUMBER)
        category_dropdown = ft.Dropdown(
            value=row.get("category") if row.get("category") in CATEGORIES else "其他",
            label="分类",
            options=[ft.DropdownOption(key=c, text=c) for c in CATEGORIES],
        )
        note_field = ft.TextField(value=row.get("note", ""), label="备注")
        date_field = ft.TextField(value=row.get("date", today_str()), label="日期 YYYY-MM-DD")
        type_switch = ft.Switch(label="这笔是收入", value=row.get("type") == "income")

        dialog = ft.AlertDialog(title=ft.Text("改一笔", size=18, weight=ft.FontWeight.BOLD))

        def save(_e=None) -> None:
            try:
                amount = float(amount_field.value or 0)
            except (TypeError, ValueError):
                amount = 0
            if amount <= 0:
                return
            row["amount"] = round(amount, 2)
            row["category"] = category_dropdown.value or "其他"
            row["note"] = (note_field.value or "").strip()[:24]
            row["date"] = self.safe_date(date_field.value)
            row["type"] = "income" if type_switch.value else "expense"
            save_json(RECORDS_FILE, self.records)
            self.page.pop_dialog()
            self.refresh()

        def remove(_e=None) -> None:
            try:
                self.records.remove(row)
            except ValueError:
                pass
            save_json(RECORDS_FILE, self.records)
            self.page.pop_dialog()
            self.refresh()

        dialog.content = ft.Column(
            [amount_field, category_dropdown, note_field, date_field, type_switch],
            spacing=8,
            tight=True,
            width=290,
        )
        dialog.actions = [
            ft.TextButton("删除", on_click=remove, style=ft.ButtonStyle(color=ft.Colors.RED_400)),
            ft.TextButton("取消", on_click=lambda _e: self.page.pop_dialog()),
            ft.FilledButton("保存", on_click=save),
        ]
        self.page.show_dialog(dialog)

    # -------------------------------------------------------- 设置

    def open_settings(self) -> None:
        key_field = ft.TextField(
            value=self.settings.get("api_key") or "",
            label="API Key",
            password=True,
            can_reveal_password=True,
            hint_text="sk-…",
            border=ft.OutlineInputBorder(border_radius=10),
        )
        status = ft.Text("", size=12, color=ft.Colors.GREY_600)
        dialog = ft.AlertDialog(title=ft.Text("设置", size=18, weight=ft.FontWeight.BOLD))

        def collect() -> dict:
            return {
                "provider": DEFAULT_PROVIDER,
                "base_url": DEFAULT_BASE_URL,
                "model": DEFAULT_MODEL,
                "api_key": (key_field.value or "").strip(),
            }

        def do_test(_e=None) -> None:
            status.value = "正在测试…"
            self.page.update()

            def work() -> None:
                try:
                    reply = test_key(collect())
                    status.value = f"连接正常（{reply[:20]}）"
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

        def save_cfg(_e=None) -> None:
            self.settings.update(collect())
            save_json(SETTINGS_FILE, self.settings)
            self.page.pop_dialog()
            self.refresh()

        def export(_e=None) -> None:
            path = os.path.join(DATA_DIR, "records_backup.json")
            save_json(path, self.records)
            status.value = f"已导出 {len(self.records)} 笔到 {path}"

        def wipe(_e=None) -> None:
            self.clear_all()
            status.value = "账本和聊天记录都已清空"
            try:
                self.page.update()
            except Exception:
                pass

        dialog.content = ft.Column(
            [
                key_field,
                status,
                ft.Row(
                    [
                        ft.TextButton("测试连接", on_click=do_test),
                        ft.TextButton("导出备份", on_click=export),
                    ],
                    spacing=0,
                ),
                ft.Row(
                    [
                        ft.TextButton(
                            "清空账本",
                            on_click=wipe,
                            style=ft.ButtonStyle(color=ft.Colors.RED_400),
                        )
                    ],
                    spacing=0,
                ),
                ft.Text(
                    f"数据目录：{DATA_DIR}",
                    size=10,
                    color=ft.Colors.GREY_500,
                    selectable=True,
                    max_lines=3,
                ),
            ],
            spacing=4,
            tight=True,
            width=300,
        )
        dialog.actions = [
            ft.TextButton("取消", on_click=lambda _e: self.page.pop_dialog()),
            ft.FilledButton("保存", on_click=save_cfg),
        ]
        self.page.show_dialog(dialog)


def main(page: ft.Page) -> None:
    App(page).setup()


def run() -> None:
    ft.run(main, assets_dir="assets")


if __name__ == "__main__":
    run()
