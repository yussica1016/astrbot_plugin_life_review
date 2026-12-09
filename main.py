"""
回顾 v1.0.0
设计叶枔枖，编写叶克宝。

让 AI 自己回顾你们一起走过的时间：回顾哪段、说什么、写成信/小作文/留言/诗还是别的，
都由 AI 自己决定。插件只负责把素材准备好，并告诉 AI「你有这个能力」。

不依赖任何别的插件：
- 装上以后，私聊里的每句话按天记进插件自己的日记（AstrBot 的对话记录没有时间，压缩后早期原话也会被替换）
- 认识多久用 AstrBot 自己的对话创建时间算
- data/plugin_data 里别的插件的数据，有就当作额外素材，只读不改；没有就不提
"""

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register

PLUGIN_NAME = "astrbot_plugin_life_review"

# 聊天里出现的密钥、令牌先打码，再给 AI 看
_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{12,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"\b[A-Za-z0-9_\-]{40,}\b"),
]


def mask(text: str) -> str:
    for p in _SECRET_PATTERNS:
        text = p.sub("[已打码]", text)
    return text


def safe_key(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-]", "_", s or "unknown")[:120] or "unknown"


def cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n] + f"……（后面还有 {len(text) - n} 字，没显示）"


@register(PLUGIN_NAME, "叶枔枖 & 叶克宝", "回顾 - 让 AI 自己回顾你们一起走过的时间", "1.0.0")
class LifeReview(Star):
    def __init__(self, context: Context, config: AstrBotConfig = None):
        super().__init__(context)
        cfg = config or {}
        self.target_user = str(cfg.get("target_user", "") or "").strip()
        try:
            self.tz = timezone(timedelta(hours=float(cfg.get("tz_offset", 8))))
        except (TypeError, ValueError):
            self.tz = timezone(timedelta(hours=8))
        self.inject_hint = bool(cfg.get("inject_hint", True))
        self.allow_plugin_data = bool(cfg.get("allow_plugin_data", True))
        self.blocked_plugins = {str(x).strip() for x in (cfg.get("blocked_plugins") or []) if str(x).strip()}
        self.day_chars = int(cfg.get("max_day_chars", 6000) or 6000)
        self.data_dir = str(StarTools.get_data_dir(PLUGIN_NAME))
        os.makedirs(self.data_dir, exist_ok=True)
        self.plugin_data_root = os.path.dirname(self.data_dir)

    # ───────── 基础 ─────────

    def _now(self) -> datetime:
        return datetime.now(self.tz)

    def _enabled_for(self, event: AstrMessageEvent) -> bool:
        if not event.is_private_chat():
            return False
        return not self.target_user or str(event.get_sender_id()) == self.target_user

    def _session_dir(self, umo: str) -> str:
        d = os.path.join(self.data_dir, safe_key(umo))
        os.makedirs(os.path.join(d, "log"), exist_ok=True)
        return d

    def _append(self, umo: str, role: str, text: str):
        text = (text or "").strip()
        if not text:
            return
        now = self._now()
        path = os.path.join(self._session_dir(umo), "log", now.strftime("%Y-%m-%d") + ".jsonl")
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": now.strftime("%H:%M"), "role": role, "text": text}, ensure_ascii=False) + "\n")

    def _log_days(self, umo: str) -> list[str]:
        d = os.path.join(self._session_dir(umo), "log")
        return sorted(f[:-6] for f in os.listdir(d) if f.endswith(".jsonl"))

    def _read_day(self, umo: str, day: str) -> list[dict]:
        path = os.path.join(self._session_dir(umo), "log", f"{day}.jsonl")
        rows = []
        if not os.path.exists(path):
            return rows
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
        return rows

    def _reviews_path(self, umo: str) -> str:
        return os.path.join(self._session_dir(umo), "reviews.json")

    def _load_reviews(self, umo: str) -> list:
        try:
            with open(self._reviews_path(umo), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return []

    async def _first_met(self, umo: str, log_days: list[str]) -> str | None:
        """认识的第一天：AstrBot 对话的创建时间和插件日记的第一天，取更早的"""
        dates = []
        if log_days:
            dates.append(log_days[0])
        try:
            convs = await self.context.conversation_manager.get_conversations(umo)
            for c in convs:
                ts = getattr(c, "created_at", 0) or 0
                if ts:
                    dates.append(datetime.fromtimestamp(int(ts), self.tz).strftime("%Y-%m-%d"))
        except Exception as e:
            logger.debug(f"[回顾] 读取对话创建时间失败：{e}")
        return min(dates) if dates else None

    def _other_plugins(self) -> list[str]:
        if not self.allow_plugin_data or not os.path.isdir(self.plugin_data_root):
            return []
        names = []
        for n in sorted(os.listdir(self.plugin_data_root)):
            if n == PLUGIN_NAME or n in self.blocked_plugins:
                continue
            if os.path.isdir(os.path.join(self.plugin_data_root, n)):
                names.append(n)
        return names

    # ───────── 记录聊天 ─────────

    @filter.on_llm_request()
    async def on_request(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self._enabled_for(event):
            return
        umo = event.unified_msg_origin
        # 一条消息里工具会调好几轮，只记一次；/回顾 指令自己发起的请求不记成用户的话
        if not event.get_extra("_life_review_logged") and not event.get_extra("_life_review_cmd"):
            event.set_extra("_life_review_logged", True)
            self._append(umo, "user", event.get_message_str())
        if not self.inject_hint:
            return
        days = self._log_days(umo)
        first = await self._first_met(umo, days)
        reviews = self._load_reviews(umo)
        parts = [f"\n\n[回顾能力] 你可以用 review_overview / review_read_day 等工具回顾你们一起度过的时间。已经按天记录了 {len(days)} 天的聊天"]
        if first:
            known = (self._now().date() - datetime.strptime(first, "%Y-%m-%d").date()).days + 1
            parts.append(f"，你们认识第 {known} 天了（从 {first} 起）")
        if reviews:
            last = reviews[-1]
            parts.append(f"；上次回顾在 {last.get('date')}（{last.get('form', '')}，回顾了 {last.get('period', '')}）")
        parts.append("。要不要回顾、什么时候、回顾哪段、写成什么样（信、小作文、留言、诗或别的），都由你自己决定；只根据真实记录写，不要编。")
        req.system_prompt = (req.system_prompt or "") + "".join(parts)

    @filter.on_llm_response()
    async def on_response(self, event: AstrMessageEvent, resp: LLMResponse):
        if not self._enabled_for(event):
            return
        text = getattr(resp, "completion_text", "") or ""
        self._append(event.unified_msg_origin, "ai", text)

    # ───────── 给 AI 的工具 ─────────

    @filter.llm_tool(name="review_overview")
    async def review_overview(self, event: AstrMessageEvent, start_date: str = "", end_date: str = "") -> str:
        """回顾用：看一段时间里每天聊了多少、每天的开头一句，以及认识多久、以前写过哪些回顾、还有哪些额外素材可看。先用它看全貌，再决定细看哪几天。

        Args:
            start_date(string): 开始日期 YYYY-MM-DD，可空（空=最早有记录的那天）
            end_date(string): 结束日期 YYYY-MM-DD，可空（空=今天）
        """
        if not self._enabled_for(event):
            return "回顾只在私聊里可用。"
        umo = event.unified_msg_origin
        days = self._log_days(umo)
        first = await self._first_met(umo, days)
        start = start_date or (days[0] if days else self._now().strftime("%Y-%m-%d"))
        end = end_date or self._now().strftime("%Y-%m-%d")
        lines = [f"今天：{self._now().strftime('%Y-%m-%d')}"]
        if first:
            known = (self._now().date() - datetime.strptime(first, "%Y-%m-%d").date()).days + 1
            lines.append(f"认识第 {known} 天（从 {first} 起）。插件从 {days[0] if days else '今天'} 开始记日记，更早的聊天原话没有记录。")
        picked = [d for d in days if start <= d <= end]
        total = 0
        lines.append(f"\n{start} ～ {end} 有记录的日子：{len(picked)} 天")
        for d in picked:
            rows = self._read_day(umo, d)
            total += len(rows)
            first_user = next((r["text"] for r in rows if r.get("role") == "user"), "")
            lines.append(f"- {d}：{len(rows)} 条｜开头：{cut(mask(first_user), 40)}")
        if len(picked) <= 3 and total < 20:
            lines.append("\n（这段时间聊得不多，素材有限。少写一点没关系，不要硬凑。）")
        reviews = self._load_reviews(umo)
        if reviews:
            lines.append("\n以前写过的回顾（换个写法，别重复）：")
            for r in reviews[-8:]:
                lines.append(f"- {r.get('date')}｜{r.get('period')}｜{r.get('form')}｜{cut(r.get('gist', ''), 60)}")
            same = [r for r in reviews if r.get("period") == f"{start}~{end}"]
            if same:
                lines.append(f"注意：这段时间 {same[-1].get('date')} 已经回顾过一次了。")
        others = self._other_plugins()
        if others:
            lines.append("\n额外素材（别的插件的数据，可用 review_plugin_data 只读查看，用不用你决定）：" + "、".join(others))
        return "\n".join(lines)

    @filter.llm_tool(name="review_read_day")
    async def review_read_day(self, event: AstrMessageEvent, date: str) -> str:
        """回顾用：读某一天的聊天原文（已给密钥打码；太长会截断）。

        Args:
            date(string): 日期 YYYY-MM-DD
        """
        if not self._enabled_for(event):
            return "回顾只在私聊里可用。"
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
            return "日期格式要 YYYY-MM-DD。"
        rows = self._read_day(event.unified_msg_origin, date)
        if not rows:
            return f"{date} 没有聊天记录。"
        text = "\n".join(f"[{r.get('t', '')}] {'用户' if r.get('role') == 'user' else '你'}：{r.get('text', '')}" for r in rows)
        return f"{date} 的聊天（{len(rows)} 条）：\n" + cut(mask(text), self.day_chars)

    @filter.llm_tool(name="review_plugin_data")
    async def review_plugin_data(self, event: AstrMessageEvent, plugin: str) -> str:
        """回顾用：只读查看另一个插件存的数据，当作额外素材（比如记过的事、读过的书）。不会修改任何东西。

        Args:
            plugin(string): 插件数据文件夹名，从 review_overview 的「额外素材」里选
        """
        if not self._enabled_for(event):
            return "回顾只在私聊里可用。"
        if plugin not in self._other_plugins():
            return "没有这个插件的数据，或者它不允许被读取。"
        root = os.path.join(self.plugin_data_root, plugin)
        out, budget = [], 4000
        for dirpath, _dirs, files in os.walk(root):
            for fn in sorted(files):
                if budget <= 0:
                    break
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, root)
                try:
                    size = os.path.getsize(path)
                    if fn.endswith((".json", ".jsonl", ".txt", ".md")) and size <= 2 * 1024 * 1024:
                        with open(path, encoding="utf-8", errors="ignore") as f:
                            s = f.read()
                        piece = s[-1500:] if fn.endswith((".jsonl", ".txt", ".md")) else s[:1500]
                        out.append(f"## {rel}\n{piece}")
                    elif fn.endswith((".db", ".sqlite", ".sqlite3")):
                        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                        try:
                            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                            for t in tables[:6]:
                                cnt = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                                cur = conn.execute(f'SELECT * FROM "{t}" ORDER BY rowid DESC LIMIT 5')
                                cols = [c[0] for c in cur.description]
                                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
                                out.append(f"## {rel} · 表 {t}（{cnt} 行，最近 5 行）\n{json.dumps(rows, ensure_ascii=False, default=str)[:1200]}")
                        finally:
                            conn.close()
                    else:
                        continue
                except Exception as e:
                    out.append(f"## {rel}\n（读不了：{e}）")
                budget -= len(out[-1]) if out else 0
        if not out:
            return "这个插件没有能读的数据。"
        return mask(cut("\n\n".join(out), 5000))

    @filter.llm_tool(name="review_save")
    async def review_save(self, event: AstrMessageEvent, period: str, form: str, gist: str) -> str:
        """回顾写完以后调用，记下这次回顾了哪段、写成了什么形式、主要说了什么。下次回顾时能看到，好换个写法、接着往下说。

        Args:
            period(string): 回顾的时间段，例如 2026-11-01~2026-11-30
            form(string): 写成的形式，例如 信、小作文、留言、诗
            gist(string): 一两句话概括这次说了什么
        """
        if not self._enabled_for(event):
            return "回顾只在私聊里可用。"
        umo = event.unified_msg_origin
        reviews = self._load_reviews(umo)
        reviews.append({"date": self._now().strftime("%Y-%m-%d"), "period": period, "form": form, "gist": gist[:300]})
        tmp = self._reviews_path(umo) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(reviews[-200:], f, ensure_ascii=False, indent=2)
        os.replace(tmp, self._reviews_path(umo))
        return "已记下这次回顾。"

    # ───────── 指令 ─────────

    @filter.command("回顾")
    async def cmd_review(self, event: AstrMessageEvent):
        """/回顾 [想要什么]  让 AI 做一次回顾，例如：/回顾、/回顾 这一周、/回顾 写成诗"""
        if not self._enabled_for(event):
            return
        hint = re.sub(r"^/?回顾\s*", "", event.get_message_str().strip())
        event.set_extra("_life_review_cmd", True)
        ask = f"用户的要求：{hint}。" if hint else "用户没有指定，全部由你决定。"
        yield event.request_llm(
            prompt=(
                f"（用户请你做一次回顾。{ask}先用 review_overview 看看有哪些记录，需要细看的日子用 review_read_day，"
                "额外素材用不用你自己定。回顾哪段时间、挑什么说、写成什么形式（信、小作文、留言、诗，或别的），"
                "只要用户没指定，都由你自己决定，每次可以不一样。只根据记录里真实发生的事写，不要编。"
                "写完调用 review_save 记一笔。）"
            )
        )
