"""N.E.K.O 插件入口：证据记忆 + 按需召回。

v0.4 取消原版 `push_message` 被动注入：写入只进插件私有库，不再往对话里塞任何
内容；模型只有在用户明确问到过去时，才通过 `recall_temporal_memory` 主动拉取。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

from plugin.sdk.plugin import (
    Err,
    NekoPluginBase,
    Ok,
    SdkError,
    lifecycle,
    llm_tool,
    neko_plugin,
    plugin_entry,
    timer_interval,
    ui,
)

from .engine import (
    DEFAULT_SETTINGS,
    MAX_EXPORT_ROWS_PER_TABLE,
    SENSITIVE_TAGS,
    MemoryEngine,
    is_sensitive_text,
)
from .memory_store import MAX_TOTAL_MEMORIES

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_TURN_CHARS = 4000
MAX_QUERY_CHARS = 200
MAX_ENGINES = 32
MAX_EXPORT_TOTAL_ROWS = 20000
MAX_TAGS = 6


def _backup_has_sensitive(path: str) -> bool | None:
    """只读扫描迁移备份 SQLite：命中敏感词返回 True，干净返回 False。

    打不开、损坏或结构不完整时返回 None，不能当成「无敏感」静默放行；
    调用方会保守删除并单独统计，避免用户看到成功但明文备份还在。
    """
    try:
        uri = Path(path).resolve().as_uri() + '?mode=ro'
    except (OSError, ValueError):
        return None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return None
    try:
        conn.execute('PRAGMA busy_timeout=2000')
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        text_columns = ('quote', 'summary', 'content', 'tags')
        for table in ('anchors', 'semantics', 'wm'):
            if table not in tables:
                continue
            # 旧 schema 可能没有 quote 列：按实际列扫描，缺列跳过而不是整份判为不可读。
            try:
                actual = {row[1] for row in conn.execute(
                    f'PRAGMA table_info({table})').fetchall()}
            except sqlite3.Error:
                return None
            for column in text_columns:
                if column not in actual:
                    continue
                try:
                    rows = conn.execute(f'SELECT {column} FROM {table}')
                except sqlite3.Error:
                    return None
                for row in rows:
                    value = row[0]
                    if column == 'tags':
                        tag_set = {tag.strip().lower()
                                   for tag in str(value or '').replace('，', ',')
                                   .split(',') if tag.strip()}
                        if tag_set & SENSITIVE_TAGS:
                            return True
                    elif is_sensitive_text(value):
                        return True
            if 'cross_refs' in actual:
                try:
                    for (raw_refs,) in conn.execute(
                            f'SELECT cross_refs FROM {table}'):
                        try:
                            refs = json.loads(raw_refs or '[]')
                        except (TypeError, ValueError):
                            refs = []
                        for ref in refs:
                            snapshot = str(ref).partition('|')[2]
                            if snapshot and is_sensitive_text(snapshot):
                                return True
                except sqlite3.Error:
                    return None
            if table == 'anchors' and 'emotion' in actual:
                try:
                    if any(float(row[0] or 0.0) >= 0.75 for row in conn.execute(
                            'SELECT emotion FROM anchors')):
                        return True
                except (sqlite3.Error, TypeError, ValueError):
                    return None
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return False


TAG_RE = re.compile(r'[0-9A-Za-z_\-\u4e00-\u9fff]{1,16}')
_TS_FLOOR = 10 * 365 * 86400
WRITE_LIMIT = 30
WRITE_WINDOW_SECONDS = 60
PENDING_ALERT_DAYS = 7
UNLOADED_PROBE_TTL = 30


def _clamp_ts(value: Any) -> int | None:
    """模型传入的 ts 不可信：拒绝 inf/NaN，并夹在当前时间前后合理区间。"""
    if value is None:
        return None
    try:
        ts = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    now = int(time.time())
    return max(now - _TS_FLOOR, min(ts, now + 86400))


def _sanitize_tags(values: Any) -> list[str]:
    """标签统一走白名单：中文/字母/数字/下划线/短横线，最长 16 字。"""
    if isinstance(values, str):
        values = values.split(',')
    tags: list[str] = []
    for raw in values or []:
        tag = str(raw).strip()
        if tag and len(tag) <= 16 and TAG_RE.fullmatch(tag) and tag not in tags:
            tags.append(tag)
        if len(tags) >= MAX_TAGS:
            break
    return tags

SETTING_RANGES: dict[str, tuple[float, float]] = {
    'anchor_threshold': (0.0, 1.0),
    'max_anchor_summary_chars': (20, 1000),
    'hot_recall_window_days': (1, 365),
    'cold_after_days': (1, 3650),
    'dormancy_event_days': (1, 3650),
    'dormancy_preference_days': (1, 3650),
    'max_recall_anchors': (1, 30),
    'max_recall_semantics': (1, 60),
    'recall_char_budget': (200, 8000),
    'recall_token_budget': (240, 8000),
    'hypothesis_retention_days': (1, 3650),
    'working_window': (0, 50),
    'cross_check_align_sim': (0.2, 1.0),
    'cross_check_window_days': (7, 3650),
}


@neko_plugin
class TemporalMemoryPlugin(NekoPluginBase):
    """分层时序记忆：原话证据、久不确认休眠、矛盾待确认、固定不衰减。"""

    def __init__(self, ctx):
        super().__init__(ctx)
        self._engines: dict[str, MemoryEngine] = {}
        self._settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self._ready = False
        self._legacy_ignored = False
        self._init_lock = asyncio.Lock()
        self._write_times: dict[str, list[float]] = {}
        self._engine_errors: dict[str, str] = {}
        self._maintenance_errors: dict[str, str] = {}
        self._unloaded_cache: tuple[float, list[dict[str, Any]]] | None = None

    # ------------------------------------------------------------------ 生命周期

    @lifecycle(id="startup")
    async def on_startup(self, **_):
        await self._load_settings()
        # 只加载已存在的老库，不主动创建空 memory.db；首个带角色名的调用会按角色建库。
        legacy = self._db_path()
        legacy_ignored = os.path.exists(legacy) and bool(self._character_db_paths())
        self._legacy_ignored = legacy_ignored
        if os.path.exists(legacy) and not legacy_ignored:
            await self._ensure_engine()
        if legacy_ignored:
            self.logger.warning('检测到 memory.db 与角色库并存，已跳过老库加载：%s', legacy)
            for path in self._character_db_paths():
                owner = self._db_owner(path)
                if owner:
                    await self._ensure_engine(owner)
                else:
                    name = os.path.basename(path)[len('memory-'):-len('.db')]
                    # 没有 owner 的旧库名不带哈希；新库若没写 owner 就不自动猜角色。
                    if name and not re.search(r'-[0-9a-f]{8}$', name):
                        await self._ensure_engine(name)
        if self._settings.get('enabled', True):
            # 总开关关闭时和定时器保持同一口径：不做休眠沉降，避免空转
            for character, engine in list(self._engines.items()):
                await self._run_maintenance(character, engine)
        self._ready = True
        self.report_status({'ready': True, 'stats': self._aggregate_stats(),
                            'legacy_ignored': legacy_ignored,
                            'maintenance_errors': dict(self._maintenance_errors)})
        return Ok({'status': 'ready', 'legacy_ignored': legacy_ignored})

    @lifecycle(id="shutdown")
    async def on_shutdown(self, **_):
        self._ready = False
        self._legacy_ignored = False
        self._engines = {}
        return Ok({'status': 'shutdown'})

    @lifecycle(id="config_change")
    async def on_config_change(self, **_):
        await self._load_settings()
        for engine in self._engines.values():
            engine.settings = dict(self._settings)
        return Ok({'status': 'config_updated'})

    # ------------------------------------------------------------------ 写入入口

    @plugin_entry(
        id="observe",
        name="记录一轮对话",
        description=(
            "把一轮用户/助手对话写进本插件私有库，并从用户原话里摘出偏好、事实与事件。"
            "只落库，不主动推送，也不会把记忆塞进下一轮对话；返回值仅供调用方核对证据。"
            "⚠️ 每轮对话结束后调用一次；user_text 必须是原始用户发言，不要改写。"
        ),
        input_schema={
            'type': 'object',
            'properties': {
                'user_text': {'type': 'string', 'description': '用户这一轮的原始发言'},
                'assistant_text': {'type': 'string', 'description': '助手这一轮的回复（可选）'},
                'source_event_id': {'type': 'string', 'description': '宿主事件 id（可选，用于回查原话）'},
                'ts': {'type': 'integer', 'description': 'Unix 秒级时间戳，缺省取当前时间'},
            },
            'required': ['user_text'],
        },
        llm_result_fields=['anchored', 'hypothesis', 'anchor', 'semantics'],
    )
    async def observe(self, user_text: str = '', assistant_text: str = '',
                      source_event_id: str = '', ts: int | None = None, **_):
        if not self._settings.get('enabled', True):
            # 总开关关闭时直接短路，避免为了返回 skipped 给该角色建空库
            return Ok({'ok': True, 'skipped': 'disabled', 'turn_no': 0,
                       'anchored': False, 'hypothesis': False,
                       'anchor': None, 'semantics': []})
        character = self._character(_)
        engine = await self._ensure_engine(character)
        if engine is None:
            return Err(SdkError(self._engine_error(character)))
        user_text = (user_text or '').strip()[:MAX_TURN_CHARS]
        if not user_text:
            return Err(SdkError('user_text 不能为空：请传入这一轮用户的原始发言'))
        raw_source_id = str(source_event_id or '')[:120]
        if raw_source_id.startswith(('chat_turn:', 'manual:')):
            return Err(SdkError(
                'source_event_id 只接受宿主原始事件 id，不要自带 chat_turn: / manual: 前缀'))
        if not self._allow_write(character):
            return Err(SdkError('写入过于频繁，请稍后再试'))
        assistant_text = (assistant_text or '')[:MAX_TURN_CHARS]
        try:
            result = await asyncio.to_thread(
                engine.observe, user_text, assistant_text, _clamp_ts(ts),
                source_event_id=raw_source_id)
        except Exception as exc:
            self.logger.warning('写入记忆失败: %s', exc)
            return Err(SdkError('写入记忆失败，请稍后重试'))
        return Ok(result)

    @plugin_entry(
        id="remember",
        name="记住一件事",
        description=(
            "用户明确要求「记住这件事／别忘」时调用，直接写入一条带原话证据的记忆。"
            "生日、纪念日、婚礼、告白等敏感内容请同时带 `里程碑/生日/情感` 标签，"
            "方便导出过滤和清除；正文命中敏感词时也会自动按敏感处理。"
            "pinned=true 表示用户要求长期保留，不参与自动休眠。"
        ),
        input_schema={
            'type': 'object',
            'properties': {
                'text': {'type': 'string', 'description': '要记住的内容，必须保留用户原话'},
                'source_event_id': {'type': 'string', 'description': '宿主事件 id（可选）'},
                'ts': {'type': 'integer', 'description': '事件发生时间（Unix 秒），缺省为当前时间'},
                'pinned': {'type': 'boolean', 'description': '是否长期保留，默认 false；只有用户明确要求长期保留才传 true'},
                'tags': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'description': '可选标签，每个限中文/字母/数字/下划线/短横线，最长 16 字，最多 6 个',
                },
            },
            'required': ['text'],
        },
        llm_result_fields=['anchor', 'kind'],
    )
    async def remember(self, text: str = '', source_event_id: str = '',
                       ts: int | None = None, pinned: bool = False,
                       tags: list[str] | None = None, **_):
        if not self._settings.get('enabled', True):
            # 同上：关闭时不建空库，只回报跳过
            return Ok({'ok': True, 'skipped': 'disabled', 'anchor': None,
                       'kind': '', 'semantics': []})
        character = self._character(_)
        engine = await self._ensure_engine(character)
        if engine is None:
            return Err(SdkError(self._engine_error(character)))
        text = (text or '').strip()[:MAX_TURN_CHARS]
        if not text:
            return Err(SdkError('text 不能为空：请传入需要记住的原话'))
        if not self._allow_write(character):
            return Err(SdkError('写入过于频繁，请稍后再试'))
        safe_tags = _sanitize_tags(tags)
        try:
            result = await asyncio.to_thread(
                engine.remember, text, _clamp_ts(ts), safe_tags,
                pinned=bool(pinned), source_event_id=str(source_event_id or '')[:120])
        except Exception as exc:
            self.logger.warning('写入锚点失败: %s', exc)
            return Err(SdkError('写入记忆失败，请稍后重试'))
        return Ok(result)

    # ------------------------------------------------------------------ 读取入口

    @llm_tool(
        name='recall_temporal_memory',
        description=(
            '按需检索本插件私有库里的长期时序记忆。仅当用户提到「上次」「之前」「你还记得吗」，'
            '或当前问题确实需要旧偏好、旧决定、跨天上下文时调用。'
            '只查本插件保存的用户原话证据和确认过的条目；不要用它查宿主聊天记录或本体记忆，'
            '那是 recall_memory 的职责，两个工具不要混用。'
            '返回 active 条目及原话证据；休眠、待确认冲突、假设区和已移除条目不会返回。'
            '标「插件推断」的条目不是用户原句，请用推测口吻；没有记录就说「不记得」，不要补写。'
            '不要逐字念给用户听。'
        ),
        parameters={
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'description': '当前话题的关键词或一句话'},
            },
            'required': ['query'],
        },
    )
    async def recall_tool(self, query: str = '', **_):
        character = self._character(_)
        if not self._settings.get('enabled', True):
            return {'text': '', 'chars': 0, 'tokens': 0, 'token_budget': 0,
                    'anchors': 0, 'semantics': 0,
                    'disabled': True, 'reason': 'memory_disabled'}
        engine = await self._ensure_engine(character)
        query = (query or '').strip()[:MAX_QUERY_CHARS]
        if engine is None:
            return {'text': '', 'chars': 0, 'tokens': 0, 'token_budget': 0,
                    'anchors': 0, 'semantics': 0,
                    'error': self._engine_error(character)}
        if not query:
            return {'text': '', 'chars': 0, 'tokens': 0, 'token_budget': 0,
                    'anchors': 0, 'semantics': 0}
        try:
            result = await asyncio.to_thread(engine.recall, query)
        except Exception as exc:
            self.logger.warning('召回失败，返回空结果: %s', exc)
            return {'text': '', 'chars': 0, 'tokens': 0, 'token_budget': 0,
                    'anchors': 0, 'semantics': 0}
        return {
            'text': result.get('prompt_block', ''),
            'chars': result.get('chars', 0),
            'tokens': result.get('tokens', 0),
            'token_budget': result.get('token_budget', 0),
            'anchors': len(result.get('anchors') or []),
            'semantics': len(result.get('semantics') or []),
        }

    @plugin_entry(
        id="recall",
        name="预览召回",
        description="只给设置页做召回预览；agent_hidden，不向模型暴露。",
        input_schema={
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'description': '当前问题里的关键词或一句话'},
            },
            'required': ['query'],
        },
        metadata={'agent_hidden': True},
        llm_result_fields=['prompt_block', 'chars'],
    )
    async def recall(self, query: str = '', **_):
        character = self._character(_)
        if not self._settings.get('enabled', True):
            return Err(SdkError('记忆总开关已关闭：写入和召回都已停用'))
        engine = await self._ensure_engine(character)
        if engine is None:
            return Err(SdkError(self._engine_error(character)))
        query = (query or '').strip()[:MAX_QUERY_CHARS]
        if not query:
            return Err(SdkError('query 不能为空：请传入当前问题里的关键词'))
        try:
            result = await asyncio.to_thread(
                engine.recall, query, count_as_recall=False)
        except Exception as exc:
            self.logger.warning('召回预览失败: %s', exc)
            return Err(SdkError('召回失败，请稍后重试'))
        return Ok(result)

    @plugin_entry(
        id="timeline",
        name="读取时间线",
        description="设置页按时间段查看锚点；agent_hidden，不向模型暴露。",
        input_schema={
            'type': 'object',
            'properties': {
                'start_ts': {'type': 'integer', 'description': '起始时间（Unix 秒），可省略表示从头'},
                'end_ts': {'type': 'integer', 'description': '结束时间（Unix 秒），缺省为现在'},
                'limit': {'type': 'integer', 'description': '最多返回多少个锚点，默认 30'},
            },
        },
        metadata={'agent_hidden': True},
        llm_result_fields=['count', 'text'],
    )
    async def timeline(self, start_ts: int | None = None,
                       end_ts: int | None = None, limit: int = 30, **_):
        character = self._character(_)
        engine = await self._ensure_engine(character)
        if engine is None:
            return Err(SdkError(self._engine_error(character)))
        try:
            limit = max(1, min(int(limit or 30), 200))
        except (TypeError, ValueError):
            return Err(SdkError('limit 必须是数字'))
        try:
            result = await asyncio.to_thread(engine.timeline, start_ts, end_ts, limit)
        except Exception as exc:
            self.logger.warning('读取时间线失败: %s', exc)
            return Err(SdkError('读取时间线失败，请稍后重试'))
        return Ok(result)

    # ------------------------------------------------------------------ UI

    @ui.context(id="settings")
    async def settings_context(self):
        return await asyncio.to_thread(self._settings_snapshot)

    def _settings_snapshot(self) -> dict[str, Any]:
        memories: list[dict[str, Any]] = []
        archived: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        orphans: list[dict[str, Any]] = []
        working: list[dict[str, Any]] = []
        cross: list[dict[str, Any]] = []
        orphan_truncated = False
        archived_truncated = False
        read_errors: list[str] = []
        window = self._working_window()
        # 遍历期间可能有新角色库在事件循环里挂上：先拷贝一份，避免 dict 变化中断整次刷新
        for character, engine in list(self._engines.items()):
            # 单个库读失败只跳过它：面板其余角色照常刷新，坏库名报到状态里
            marks = (len(memories), len(archived), len(conflicts),
                     len(orphans), len(working), len(cross))
            flags = (orphan_truncated, archived_truncated)
            try:
                for item in engine.list_memories(
                        300, statuses=('active', 'dormant', 'hypothesis')):
                    item['character'] = character
                    memories.append(item)
                batch = engine.list_memories(121, statuses=('archived',))
                if len(batch) > 120:
                    archived_truncated = True
                    batch = batch[:120]
                for item in batch:
                    item['character'] = character
                    archived.append(item)
                if window > 0:
                    for turn in engine.store.recent_turns(window):
                        turn['character'] = character
                        working.append(turn)
                for item in engine.store.pending_conflicts():
                    item['character'] = character
                    item['table'] = item.pop('table_name', item.get('table') or '')
                    item['text'] = item.get('content') or ''
                    conflicts.append(item)
                batch = engine.store.orphan_pending(121)
                if len(batch) > 120:
                    orphan_truncated = True
                    batch = batch[:120]
                for item in batch:
                    item['character'] = character
                    item['table'] = item.pop('table_name', item.get('table') or '')
                    item['text'] = item.get('content') or ''
                    orphans.append(item)
                for item in engine.store.cross_status_items():
                    item['character'] = character
                    item['table'] = item.pop('_table', item.get('table') or '')
                    item['text'] = item.get('summary') or item.get('content') or ''
                    cross.append(item)
            except Exception as exc:
                # 回滚这个库已经追加的部分和截断标志，避免面板出现“半个角色”
                for name, count in zip(
                        (memories, archived, conflicts, orphans, working, cross),
                        marks,
                        strict=True):
                    del name[count:]
                orphan_truncated, archived_truncated = flags
                read_errors.append(character)
                self.logger.warning(
                    '读取角色库失败(%s): %s', character or '默认库', exc)
        memories.sort(key=lambda item: (item.get('pinned') not in (1, True),
                                        item.get('status') != 'active',
                                        -int(item.get('ts') or 0)))
        archived.sort(key=lambda item: -int(item.get('ts') or 0))
        visible_conflicts: list[dict[str, Any]] = []
        conflict_groups: set[tuple[str, str]] = set()
        conflict_truncated = False
        for item in conflicts:
            group = str(item.get('conflict_group') or item.get('id'))
            key = (str(item.get('character') or ''), group)
            if key not in conflict_groups:
                if len(conflict_groups) >= 120:
                    conflict_truncated = True
                    continue
                conflict_groups.add(key)
            visible_conflicts.append(item)
        orphans.sort(key=lambda item: int(item.get('ts') or 0))
        now = int(time.time())
        overdue_after = PENDING_ALERT_DAYS * 86400
        waiting = [now - int(item.get('ts') or 0)
                   for item in (*visible_conflicts, *orphans)
                   if now - int(item.get('ts') or 0) > overdue_after]
        unloaded = self._unloaded_databases()
        return {
            'config': dict(self._settings),
            'status': {'ready': self._ready, 'stats': self._aggregate_stats(),
                       'legacy_ignored': self._legacy_ignored,
                       'maintenance_errors': dict(self._maintenance_errors)},
            'capacity': {'per_role': MAX_TOTAL_MEMORIES, 'max_engines': MAX_ENGINES},
            'read_errors': read_errors,
            'maintenance_errors': dict(self._maintenance_errors),
            'memories': memories[:240],
            'memories_truncated': len(memories) > 240,
            'archived': archived,
            'archived_truncated': archived_truncated,
            'working_memory': working,
            'conflicts': visible_conflicts,
            'conflicts_truncated': conflict_truncated,
            'orphan_pending': orphans[:120],
            'orphan_pending_truncated': orphan_truncated or len(orphans) > 120,
            'cross_conflicts': cross[:120],
            'cross_conflicts_truncated': len(cross) > 120,
            'pending_alert_days': PENDING_ALERT_DAYS,
            'pending_overdue': len(waiting),
            'pending_oldest_days': round(max(waiting) / 86400, 1) if waiting else 0,
            'unloaded_databases': unloaded,
        }

    @ui.action(label='保存设置', tone='primary', refresh_context=True)
    @plugin_entry(
        id='update_settings',
        name='保存记忆设置',
        description='保存时序记忆的写入、休眠与召回参数。由设置面板的「保存设置」按钮调用。',
        input_schema={
            'type': 'object',
            'properties': {
                'config': {'type': 'object', 'description': '要更新的设置键值'},
            },
            'required': ['config'],
        },
        metadata={'agent_hidden': True},
    )
    async def update_settings(self, config: dict | None = None, **_):
        if not isinstance(config, dict):
            return Err(SdkError('config 必须是对象'))
        merged = {**DEFAULT_SETTINGS, **dict(self._settings)}
        for key, default in DEFAULT_SETTINGS.items():
            if key not in config:
                continue
            try:
                if isinstance(default, bool):
                    raw = config[key]
                    merged[key] = (raw.strip().lower() in {'1', 'true', 'yes', 'on'}
                                   if isinstance(raw, str) else bool(raw))
                else:
                    merged[key] = type(default)(config[key])
            except (TypeError, ValueError, OverflowError):
                return Err(SdkError(f'{key} 的取值无法转换为 {type(default).__name__}'))
            if key in SETTING_RANGES:
                low, high = SETTING_RANGES[key]
                try:
                    if not low <= merged[key] <= high:
                        return Err(SdkError(
                            f'{key} 超出允许范围 {low}~{high}，未保存'))
                except TypeError:
                    return Err(SdkError(f'{key} 的取值不在合法范围内'))
        self._settings = merged
        for engine in self._engines.values():
            engine.settings = dict(merged)
        try:
            await self.config.update({'settings': merged}, timeout=5.0)
        except Exception as exc:
            self.logger.warning('保存设置失败: %s', exc)
            return Err(SdkError('设置已应用但保存失败，请稍后重试'))
        return Ok({'status': 'saved', 'settings': merged})

    @ui.action(label='确认这条', refresh_context=True)
    @plugin_entry(
        id='confirm_memory',
        name='确认记忆',
        description='用户核对原话后确认有效，刷新确认时间，退出待确认/休眠状态。',
        input_schema={
            'type': 'object',
            'properties': {
                'table': {'type': 'string', 'enum': ['anchors', 'semantics']},
                'id': {'type': 'string'},
            },
            'required': ['table', 'id'],
        },
        metadata={'agent_hidden': True},
    )
    async def confirm_memory(self, table: str = '', id: str = '', **_):
        return await self._memory_action('confirm', table, id)

    @ui.action(label='固定/取消固定', refresh_context=True)
    @plugin_entry(
        id='pin_memory',
        name='手动保留',
        description='固定后不参与自动休眠与衰减；再次调用可取消。',
        input_schema={
            'type': 'object',
            'properties': {
                'table': {'type': 'string', 'enum': ['anchors', 'semantics']},
                'id': {'type': 'string'},
                'pinned': {'type': 'boolean'},
            },
            'required': ['table', 'id', 'pinned'],
        },
        metadata={'agent_hidden': True},
    )
    async def pin_memory(self, table: str = '', id: str = '', pinned: bool = True, **_):
        return await self._memory_action('pin', table, id, pinned=bool(pinned))

    @ui.action(label='保存纠正', refresh_context=True)
    @plugin_entry(
        id='correct_memory',
        name='纠正记忆',
        description='修正摘要/内容、类型或标签；原话证据只读，改动可撤销。',
        input_schema={
            'type': 'object',
            'properties': {
                'table': {'type': 'string', 'enum': ['anchors', 'semantics']},
                'id': {'type': 'string'},
                'text': {'type': 'string', 'description': '纠正后的摘要/内容'},
                'kind': {'type': 'string', 'enum': ['event', 'preference', 'decision', 'fact']},
                'tags': {'type': 'string', 'description': '逗号分隔的标签'},
            },
            'required': ['table', 'id'],
        },
        metadata={'agent_hidden': True},
    )
    async def correct_memory(self, table: str = '', id: str = '', text: str = '',
                             kind: str = '', tags: str | None = None, **_):
        fields: dict[str, Any] = {}
        if text:
            fields['summary' if table == 'anchors' else 'content'] = text
        if kind:
            fields['kind'] = kind
        if tags is not None:
            fields['tags'] = _sanitize_tags(tag.strip() for tag in tags.split(','))
        return await self._memory_action('correct', table, id, **fields)

    @ui.action(label='移除', refresh_context=True)
    @plugin_entry(
        id='archive_memory',
        name='移除记忆',
        description='从召回中移除，但保留原话与撤销记录；可通过「撤销上一步」恢复。',
        input_schema={
            'type': 'object',
            'properties': {
                'table': {'type': 'string', 'enum': ['anchors', 'semantics']},
                'id': {'type': 'string'},
            },
            'required': ['table', 'id'],
        },
        metadata={'agent_hidden': True},
    )
    async def archive_memory(self, table: str = '', id: str = '', **_):
        return await self._memory_action('archive', table, id)

    @ui.action(label='采用这条', refresh_context=True)
    @plugin_entry(
        id='resolve_conflict',
        name='处理矛盾',
        description='在待确认冲突里选一条保留，其余归档；可撤销。',
        input_schema={
            'type': 'object',
            'properties': {
                'group': {'type': 'string'},
                'keep_id': {'type': 'string'},
                'character': {'type': 'string'},
            },
            'required': ['group', 'keep_id'],
        },
        metadata={'agent_hidden': True},
    )
    async def resolve_conflict(self, group: str = '', keep_id: str = '',
                               character: str | None = None, **_):
        if not group or not keep_id:
            return Err(SdkError('group 与 keep_id 都不能为空'))
        try:
            if character is not None:
                engine = self._engines.get(character)
                if engine is None:
                    return Err(SdkError('没有找到这个角色的记忆库'))
                engines = [engine]
            else:
                engines = list(self._engines.values())
            results = []
            reasons = []
            for engine in engines:
                result = await asyncio.to_thread(engine.resolve_conflict, group, keep_id)
                if result.get('ok'):
                    results.append(result)
                else:
                    reasons.append(result.get('reason'))
            if not results:
                if 'keep_not_in_group' in reasons:
                    return Err(SdkError('keep_id 不在这组冲突里'))
                return Err(SdkError('没有找到这组冲突'))
            return Ok(results[0])
        except Exception as exc:
            self.logger.warning('处理矛盾失败: %s', exc)
            return Err(SdkError('处理矛盾失败，请稍后重试'))

    @ui.action(label='处理未分组待确认', refresh_context=True)
    @plugin_entry(
        id='resolve_orphan',
        name='处理未分组待确认',
        description='保留或归档没有冲突组的待确认条目，避免只占容量却从面板消失。',
        input_schema={
            'type': 'object',
            'properties': {
                'table': {'type': 'string', 'enum': ['anchors', 'semantics']},
                'id': {'type': 'string'},
                'keep': {'type': 'boolean'},
            },
            'required': ['table', 'id', 'keep'],
        },
        metadata={'agent_hidden': True},
    )
    async def resolve_orphan(self, table: str = '', id: str = '',
                             keep: bool = True, **_):
        if table not in {'anchors', 'semantics'} or not id:
            return Err(SdkError('table 与 id 都必填'))
        capacity_hit = False
        not_orphan = False
        try:
            for engine in self._engines.values():
                result = await asyncio.to_thread(
                    engine.resolve_orphan, table, id, bool(keep))
                if result.get('ok'):
                    return Ok(result)
                if result.get('reason') == 'capacity':
                    capacity_hit = True
                elif result.get('reason') == 'not_orphan':
                    not_orphan = True
        except Exception as exc:
            self.logger.warning('处理未分组待确认失败: %s', exc)
            return Err(SdkError('处理失败，请稍后重试'))
        if capacity_hit:
            return Err(SdkError('活跃/待确认记忆已达上限，请先移除或清理旧记忆'))
        if not_orphan:
            return Err(SdkError('这条不是未分组的待确认记忆'))
        return Err(SdkError('没有找到这条待确认记忆'))

    @ui.action(label='扫描跨层分歧', refresh_context=True)
    @plugin_entry(
        id='cross_check_scan',
        name='扫描登记层与原话层分歧',
        description='批量对照登记事实与原话证据，列出疑似矛盾；不回写待核对状态，引用台账随命中落库，是否标 suspected 由设置决定。',
        input_schema={
            'type': 'object',
            'properties': {
                'character': {'type': 'string', 'description': '角色库；空串或不传表示默认库'},
            },
        },
        metadata={'agent_hidden': True},
    )
    async def cross_check_scan(self, character: str | None = None, **_):
        try:
            character = character or None
            if character is not None:
                engine = self._engines.get(character)
                if engine is None:
                    return Err(SdkError('没有找到这个角色的记忆库'))
                engine_pairs = [(character, engine)]
            else:
                engine_pairs = list(self._engines.items())
            reports = []
            candidates: list[dict[str, Any]] = []
            for owner, engine in engine_pairs:
                report = await asyncio.to_thread(engine.cross_check_all)
                reports.append(report)
                for candidate in report.get('candidates') or []:
                    candidate['character'] = owner
                    candidates.append(candidate)
            return Ok({
                'ok': True,
                'scanned_manual': sum(int(r.get('scanned_manual') or 0) for r in reports),
                'scanned_quotes': sum(int(r.get('scanned_quotes') or 0) for r in reports),
                'reported': sum(int(r.get('reported') or 0) for r in reports),
                'write_suspected': bool(reports[0].get('write_suspected')) if reports else False,
                'candidates': candidates,
            })
        except Exception as exc:
            self.logger.warning('跨层扫描失败: %s', exc)
            return Err(SdkError('跨层扫描失败，请稍后重试'))

    @ui.action(label='处理跨层分歧', refresh_context=True)
    @plugin_entry(
        id='resolve_cross',
        name='裁决跨层分歧',
        description='对疑似矛盾三选一：manual 信登记层（原话层不动）、quote 信原话层（旧条归档并按原话生成新条）、both 两条都保留。',
        input_schema={
            'type': 'object',
            'properties': {
                'table': {'type': 'string', 'enum': ['anchors', 'semantics']},
                'id': {'type': 'string'},
                'decision': {'type': 'string', 'enum': ['manual', 'quote', 'both']},
                'note': {'type': 'string', 'description': '裁决备注（可选）'},
                'character': {'type': 'string', 'description': '角色库；空串或不传表示默认库'},
            },
            'required': ['table', 'id', 'decision'],
        },
        metadata={'agent_hidden': True},
    )
    async def resolve_cross(self, table: str = '', id: str = '', decision: str = '',
                            note: str = '', character: str | None = None, **_):
        if table not in {'anchors', 'semantics'} or not id:
            return Err(SdkError('table 与 id 都必填'))
        if decision not in {'manual', 'quote', 'both'}:
            return Err(SdkError('decision 必须是 manual / quote / both'))
        reason = ''
        try:
            character = character or None
            if character is not None:
                engine = self._engines.get(character)
                if engine is None:
                    return Err(SdkError('没有找到这个角色的记忆库'))
                engines = [engine]
            else:
                engines = list(self._engines.values())
            for engine in engines:
                result = await asyncio.to_thread(
                    engine.resolve_cross, table, id, decision, note)
                if result.get('ok'):
                    return Ok(result)
                current = str(result.get('reason') or '')
                # 多库遍历时保留最具体的失败原因，不被最后一个 not_found 覆盖。
                if current != 'not_found' or not reason:
                    reason = current
            if reason == 'quote_layer_readonly':
                return Err(SdkError('原话证据层条目不可裁决'))
            if reason == 'no_quote':
                return Err(SdkError('找不到可采信的原话证据'))
            if reason == 'hypothesis_quote':
                return Err(SdkError('这条是假设/角色扮演台词，不能采信为事实'))
            if reason == 'already_decided':
                return Err(SdkError('这条分歧已经裁决过，不能重复处理'))
            if reason == 'remember_failed':
                return Err(SdkError('按原话生成新条目失败，旧条未归档'))
            if reason == 'new_pending':
                return Err(SdkError('新条目仍在待确认，旧条未归档，请在待确认区保留'))
            if reason == 'disabled':
                return Err(SdkError('记忆写入总开关已关闭，无法采信原话'))
            if reason == 'bad_decision':
                return Err(SdkError('裁决分支必须是 manual / quote / both'))
            return Err(SdkError('没有找到这条跨层分歧'))
        except Exception as exc:
            self.logger.warning('跨层裁决失败: %s', exc)
            return Err(SdkError('裁决失败，请稍后重试'))

    @ui.action(label='撤销上一步', refresh_context=True)
    @plugin_entry(
        id='undo_last',
        name='撤销上一步',
        description='撤销最近一次面板纠正、固定、移除或冲突处理。',
        input_schema={'type': 'object', 'properties': {}},
        metadata={'agent_hidden': True},
    )
    async def undo_last(self, **_):
        candidates = []
        try:
            for engine in self._engines.values():
                revision = await asyncio.to_thread(engine.store.last_revision)
                if revision:
                    candidates.append((int(revision['ts']), revision['id'], engine))
            if not candidates:
                return Err(SdkError('没有可撤销的操作'))
            _, _, engine = max(candidates, key=lambda item: (item[0], item[1]))
            result = await asyncio.to_thread(engine.undo)
        except Exception as exc:
            self.logger.warning('撤销失败: %s', exc)
            return Err(SdkError('撤销失败，请稍后重试'))
        if not result.get('ok'):
            reason = result.get('reason')
            if reason == 'capacity':
                return Err(SdkError('活跃/待确认记忆已达上限，请先移除或清理旧记忆'))
            if reason == 'target_missing':
                return Err(SdkError('目标记忆已不存在或已被清理，无法撤销'))
            return Err(SdkError('没有可撤销的操作'))
        return Ok(result)

    @ui.action(label='导出 JSON', refresh_context=False)
    @plugin_entry(
        id='export_memories',
        name='导出记忆',
        description='导出记忆与原话证据（JSON），只含本插件私有库；默认不导出里程碑/情感类条目。',
        input_schema={
            'type': 'object',
            'properties': {
                'include_sensitive': {
                    'type': 'boolean',
                    'description': '是否包含里程碑/情感类条目，默认 false',
                },
            },
        },
        metadata={'agent_hidden': True},
    )
    async def export_memories(self, include_sensitive: bool | None = None, **_):
        if include_sensitive is None:
            include_sensitive = bool(self._settings.get('export_sensitive_by_default', False))
        payload: dict[str, Any] = {'exported_at': 0, 'schema': 5,
                                   'anchors': [], 'semantics': [],
                                   'clarifications': [],
                                   'working_memory': [], 'redacted_sensitive': 0,
                                   'include_sensitive': bool(include_sensitive)}
        truncated = {'anchors': False, 'semantics': False, 'total': False}
        failures: list[str] = []
        databases = 0
        loaded = {os.path.abspath(engine.store.db_path): engine
                  for engine in self._engines.values()}
        try:
            # 未挂载的角色库也导出：临时打开、读完就关，跟清空一样按需处理，
            # 否则用户会以为导出的就是全部，其实漏了没加载的角色。
            for path in self._db_file_paths():
                engine = loaded.get(path)
                opened = None
                try:
                    if engine is None:
                        opened = await asyncio.to_thread(
                            MemoryEngine, path, dict(self._settings), readonly=True)
                        engine = opened
                    one = await asyncio.to_thread(
                        engine.export, include_sensitive=bool(include_sensitive))
                    character = engine.store.get_owner() or ''
                except Exception as exc:
                    failures.append(os.path.basename(path))
                    self.logger.warning('导出时读取记忆库失败(%s): %s',
                                        os.path.basename(path), exc)
                    continue
                finally:
                    if opened is not None:
                        await asyncio.to_thread(opened.store.close)
                databases += 1
                payload['exported_at'] = max(payload['exported_at'], one['exported_at'])
                payload['redacted_sensitive'] += int(one.get('redacted_sensitive') or 0)
                one_truncated = one.get('truncated') or {}
                for table in ('anchors', 'semantics'):
                    truncated[table] = truncated[table] or bool(one_truncated.get(table))
                    remaining = MAX_EXPORT_TOTAL_ROWS - len(payload['anchors']) \
                        - len(payload['semantics'])
                    if remaining <= 0:
                        if one[table]:
                            truncated['total'] = True
                        continue
                    batch = one[table][:remaining]
                    if len(one[table]) > remaining:
                        truncated['total'] = True
                    for item in batch:
                        item['character'] = character
                        payload[table].append(item)
                for turn in one.get('working_memory') or []:
                    turn['character'] = character
                    payload['working_memory'].append(turn)
                for clarification in one.get('clarifications') or []:
                    clarification['character'] = character
                    payload['clarifications'].append(clarification)
        except Exception as exc:
            self.logger.warning('导出记忆失败: %s', exc)
            return Err(SdkError('导出失败，请稍后重试'))
        payload['databases'] = databases
        payload['truncated'] = truncated
        if failures:
            payload['failed_databases'] = failures
            payload['warning_failed'] = (
                f'有 {len(failures)} 个记忆库打不开，导出里不含它们的条目：'
                + '、'.join(failures))
        if any(truncated.values()):
            payload['warning'] = (
                f'导出超过上限只保留部分条目（单表 {MAX_EXPORT_ROWS_PER_TABLE} 条、'
                f'合计 {MAX_EXPORT_TOTAL_ROWS} 条）；建议先清理旧记忆再导出完整数据。'
            )
        return Ok(payload)

    @ui.action(label='永久删除', tone='danger', refresh_context=True)
    @plugin_entry(
        id='delete_memory',
        name='永久删除单条记忆',
        description='立即永久删除一条记忆、关联和撤销快照；不可撤销，需面板二次确认。',
        input_schema={
            'type': 'object',
            'properties': {
                'table': {'type': 'string', 'enum': ['anchors', 'semantics']},
                'id': {'type': 'string'},
                'character': {'type': 'string',
                              'description': '条目所属角色库；空串或不传表示默认库，不会遍历所有库'},
                'confirmed': {'type': 'boolean'},
            },
            'required': ['table', 'id', 'confirmed'],
        },
        metadata={'agent_hidden': True},
    )
    async def delete_memory(self, table: str = '', id: str = '',
                            character: str | None = None,
                            confirmed: bool = False, **_):
        if table not in {'anchors', 'semantics'} or not id:
            return Err(SdkError('table 与 id 都必填'))
        if not confirmed:
            return Err(SdkError('永久删除需要二次确认'))
        # 显式传 null 等同于没传：一律落到默认库，禁止退化成“遍历所有库”误删同 id 条目
        character = '' if character is None else str(character)
        loaded = {os.path.abspath(engine.store.db_path): engine
                  for engine in self._engines.values()}
        try:
            candidates = self._delete_candidates(character, loaded)
        except Exception as exc:
            self.logger.warning('永久删除定位失败: %s', exc)
            return Err(SdkError('永久删除失败，请稍后重试'))
        failures: list[str] = []
        for path in candidates:
            engine = loaded.get(path)
            opened = None
            try:
                if engine is None:
                    opened = await asyncio.to_thread(
                        MemoryEngine, path, dict(self._settings))
                    engine = opened
                before = await asyncio.to_thread(engine.store.get_memory, table, id)
                result = await asyncio.to_thread(
                    engine.delete_permanent, table, id)
            except Exception as exc:
                # 目标库只有这一个：打不开只记账并给出明确错误，不静默当成“没这条”
                failures.append(os.path.basename(path))
                self.logger.warning('永久删除失败(%s): %s', os.path.basename(path), exc)
                continue
            finally:
                if opened is not None:
                    await asyncio.to_thread(opened.store.close)
            if result.get('ok'):
                payload = dict(result)
                payload['working_memory_hits'] = []
                if before:
                    # 工作记忆里可能还留着同一句原话：删记忆不等于删原话，先提示再让用户决定
                    quote = str(before.get('quote') or before.get('summary')
                                or before.get('content') or '')
                    try:
                        hits = await asyncio.to_thread(
                            engine.store.workmem_hits, quote)
                        payload['working_memory_hits'] = [
                            {**hit, 'character': character}
                            for hit in hits]
                    except Exception as exc:
                        self.logger.warning('查工作记忆联动提示失败: %s', exc)
                if failures:
                    payload['failed_databases'] = failures
                return Ok(payload)
        if failures:
            self.logger.warning('永久删除未完成，失败库: %s', ', '.join(failures))
            return Err(SdkError(
                '目标记忆库打不开（{}），未删除'.format(', '.join(failures))))
        return Err(SdkError('没有找到这条记忆'))

    @ui.action(label='永久删除', tone='danger', refresh_context=True)
    @plugin_entry(
        id='delete_working_turn',
        name='永久删除一条工作记忆',
        description='立即永久删除工作记忆里的一条原话，不受窗口滚动限制；不可撤销，需面板二次确认。',
        input_schema={
            'type': 'object',
            'properties': {
                'id': {'type': 'integer', 'description': '工作记忆条目 id'},
                'character': {
                    'type': 'string',
                    'description': '条目所属角色库；空串或不传表示默认库，不会遍历所有库',
                },
                'confirmed': {'type': 'boolean'},
            },
            'required': ['id', 'confirmed'],
        },
        metadata={'agent_hidden': True},
    )
    async def delete_working_turn(self, id: int = 0, character: str = '',
                                  confirmed: bool = False, **_):
        try:
            turn_id = int(id or 0)
        except (TypeError, ValueError):
            turn_id = 0
        if turn_id <= 0:
            return Err(SdkError('id 必填：请传入面板上的工作记忆条目 id'))
        if not confirmed:
            return Err(SdkError('永久删除需要二次确认'))
        # 显式传 null 等同于没传：wm.id 每库自增，跨库遍历会删到别的角色库同 id 的行
        character = '' if character is None else str(character)
        loaded = {os.path.abspath(engine.store.db_path): engine
                  for engine in self._engines.values()}
        failures: list[str] = []
        try:
            candidates = self._delete_candidates(character, loaded)
        except Exception as exc:
            self.logger.warning('删除工作记忆定位失败: %s', exc)
            return Err(SdkError('删除失败，请稍后重试'))
        # 空串必须是「默认库」：wm.id 是每库自增，跨库遍历会删到别的库同 id 的行
        for path in candidates:
            engine = loaded.get(path)
            opened = None
            try:
                if engine is None:
                    opened = await asyncio.to_thread(
                        MemoryEngine, path, dict(self._settings))
                    engine = opened
                result = await asyncio.to_thread(
                    engine.delete_working_turn, turn_id)
            except Exception as exc:
                failures.append(os.path.basename(path))
                self.logger.warning('删除工作记忆失败(%s): %s',
                                    os.path.basename(path), exc)
                continue
            finally:
                if opened is not None:
                    await asyncio.to_thread(opened.store.close)
            if result.get('ok'):
                return Ok(result)
        if failures:
            return Err(SdkError(
                '目标记忆库打不开（{}），未删除'.format(', '.join(failures))))
        return Err(SdkError('没有找到这条工作记忆'))

    @ui.action(label='载入角色库', refresh_context=True)
    @plugin_entry(
        id='attach_database',
        name='载入角色库',
        description=(
            '把面板「未加载角色库」里的库挂到当前记忆列表，按需读取；'
            '不改变启动时的加载行为，也不全量挂载磁盘上的所有库。'
        ),
        input_schema={
            'type': 'object',
            'properties': {
                'path': {'type': 'string', 'description': '面板列表里的库文件完整路径'},
            },
            'required': ['path'],
        },
        metadata={'agent_hidden': True},
    )
    async def attach_database(self, path: str = '', **_):
        target = os.path.abspath(path or '')
        if not target:
            return Err(SdkError('path 必填：请传入面板列表里的库文件路径'))
        if target not in {os.path.abspath(item) for item in self._db_file_paths()}:
            return Err(SdkError('只能载入本插件数据目录里列出的记忆库'))
        if any(os.path.abspath(engine.store.db_path) == target
               for engine in self._engines.values()):
            return Ok({'ok': True, 'already_loaded': True, 'path': target})
        character = self._db_owner(target)
        if not character:
            return Err(SdkError(
                '这个库里没有角色标记，无法挂载；可以先用「导出 JSON」核对内容'))
        if os.path.abspath(self._db_path(character)) != target:
            return Err(SdkError(
                '这个库的文件名和角色对不上（可能是 0.4.9 的旧命名），'
                '先启动一次让插件按角色迁移，再从这里载入'))
        engine = await self._ensure_engine(character)
        if engine is None:
            return Err(SdkError(self._engine_error(character)))
        self._unloaded_cache = None
        return Ok({'ok': True, 'path': target, 'character': character})

    @plugin_entry(
        id='preview_clear_sensitive_memories',
        name='预览待清除条目',
        description='只统计命中数量并返回前几条预览，不删除任何数据。',
        input_schema={
            'type': 'object',
            'properties': {},
        },
        metadata={'agent_hidden': True},
    )
    async def preview_clear_sensitive_memories(self, **_):
        result: dict[str, Any] = {'ok': True, 'anchors': 0, 'semantics': 0,
                                  'working': 0, 'total': 0, 'databases': 0,
                                  'failed': 0, 'backups': 0,
                                  'backups_unreadable': 0, 'backups_failed': 0,
                                  'samples': []}
        loaded = {os.path.abspath(engine.store.db_path): engine
                  for engine in self._engines.values()}
        for path in self._db_file_paths():
            engine = loaded.get(path)
            opened = None
            try:
                if engine is None:
                    opened = await asyncio.to_thread(
                        MemoryEngine, path, dict(self._settings), readonly=True)
                    engine = opened
                one = await asyncio.to_thread(engine.preview_sensitive)
            except Exception as exc:
                result['failed'] += 1
                self.logger.warning('预览敏感条目失败: %s', exc)
                continue
            finally:
                if opened is not None:
                    await asyncio.to_thread(opened.store.close)
            result['databases'] += 1
            for key in ('anchors', 'semantics', 'working', 'total'):
                result[key] += int(one.get(key) or 0)
            for sample in one.get('samples') or []:
                if len(result['samples']) >= 10:
                    break
                result['samples'].append(sample)
        backup_stats = await asyncio.to_thread(
            self._scan_sensitive_migration_backups)
        result['backups'] = int(backup_stats.get('backups') or 0)
        result['backups_unreadable'] = int(
            backup_stats.get('backups_unreadable') or 0)
        result['backups_failed'] = int(backup_stats.get('failed') or 0)
        result['ok'] = result['failed'] == 0
        return Ok(result)

    @ui.action(label='清除里程碑/情感条目', tone='danger', refresh_context=True)
    @plugin_entry(
        id='clear_sensitive_memories',
        name='清除里程碑/情感条目',
        description='永久清除所有角色库里的里程碑/情感类条目；不可撤销，需面板二次确认。',
        input_schema={
            'type': 'object',
            'properties': {'confirmed': {'type': 'boolean'}},
            'required': ['confirmed'],
        },
        metadata={'agent_hidden': True},
    )
    async def clear_sensitive_memories(self, confirmed: bool = False, **_):
        if not confirmed:
            return Err(SdkError('清除里程碑/情感条目需要二次确认'))
        total: dict[str, Any] = {'ok': True, 'anchors': 0, 'semantics': 0,
                                 'working': 0, 'backups': 0,
                                 'backups_unreadable': 0, 'backups_failed': 0,
                                 'total': 0, 'databases': 0, 'failed': 0}
        loaded = {os.path.abspath(engine.store.db_path): engine
                  for engine in self._engines.values()}
        for path in self._db_file_paths():
            engine = loaded.get(path)
            opened = None
            try:
                if engine is None:
                    opened = await asyncio.to_thread(
                        MemoryEngine, path, dict(self._settings))
                    engine = opened
                one = await asyncio.to_thread(engine.clear_sensitive)
            except Exception as exc:
                total['failed'] += 1
                self.logger.warning('清除敏感条目失败: %s', exc)
                continue
            finally:
                if opened is not None:
                    await asyncio.to_thread(opened.store.close)
            total['databases'] += 1
            for key in ('anchors', 'semantics', 'working', 'total'):
                total[key] += int(one.get(key) or 0)
        backup_stats = await asyncio.to_thread(
            self._purge_sensitive_migration_backups)
        total['backups'] = int(backup_stats.get('removed') or 0)
        total['backups_unreadable'] = int(backup_stats.get('unreadable') or 0)
        total['backups_failed'] = int(backup_stats.get('failed') or 0)
        total['ok'] = total['failed'] == 0 and total['backups_failed'] == 0
        self._unloaded_cache = None
        return Ok(total)

    @ui.action(label='清空全部记忆', tone='danger', refresh_context=True)
    @plugin_entry(
        id='clear_memories',
        name='清空全部记忆',
        description='永久清空所有角色库的记忆、工作记忆、关联和撤销快照；不可撤销。',
        input_schema={
            'type': 'object',
            'properties': {'confirmed': {'type': 'boolean'}},
            'required': ['confirmed'],
        },
        metadata={'agent_hidden': True},
    )
    async def clear_memories(self, confirmed: bool = False, **_):
        if not confirmed:
            return Err(SdkError('清空全部记忆需要二次确认'))
        total: dict[str, Any] = {'ok': True, 'anchors': 0, 'semantics': 0,
                                 'working_turns': 0, 'revisions': 0,
                                 'databases': 0, 'failed': 0, 'reclaimed': True}
        loaded = {os.path.abspath(engine.store.db_path): engine
                  for engine in self._engines.values()}
        for path in self._db_file_paths():
            engine = loaded.get(path)
            opened = None
            try:
                if engine is None:
                    opened = await asyncio.to_thread(
                        MemoryEngine, path, dict(self._settings))
                    engine = opened
                one = await asyncio.to_thread(engine.clear_all)
            except Exception as exc:
                total['failed'] += 1
                self.logger.warning('清空记忆失败: %s', exc)
                continue
            finally:
                if opened is not None:
                    await asyncio.to_thread(opened.store.close)
            total['databases'] += 1
            if not one.get('reclaimed'):
                total['reclaimed'] = False
            for key in ('anchors', 'semantics', 'working_turns', 'revisions'):
                total[key] += int(one.get(key) or 0)
        total['ok'] = total['failed'] == 0
        total['backup_files'] = 0
        if total['ok']:
            total['backup_files'] = self._remove_migration_backups()
        self._unloaded_cache = None
        return Ok(total)

    def _remove_migration_backups(self) -> int:
        """清空全部成功后，连带删掉迁移留下的 *.migrated：里面是旧库全文。"""
        parent = os.path.dirname(self._db_path())
        try:
            names = os.listdir(parent)
        except OSError:
            names = []
        removed = 0
        for name in names:
            if '.db.migrated' not in name:
                continue
            try:
                os.remove(os.path.join(parent, name))
            except OSError as exc:
                self.logger.warning('删除迁移备份失败(%s): %s', name, exc)
                continue
            removed += 1
        return removed

    def _scan_sensitive_migration_backups(self) -> dict[str, int]:
        """只读统计会被清除连带的迁移备份，不删除文件。"""
        stats = {'backups': 0, 'backups_unreadable': 0, 'failed': 0}
        parent = os.path.dirname(self._db_path())
        try:
            names = os.listdir(parent)
        except OSError as exc:
            self.logger.warning('扫描迁移备份目录失败: %s', exc)
            stats['failed'] = 1
            return stats
        for name in names:
            if '.db.migrated' not in name:
                continue
            path = os.path.join(parent, name)
            try:
                sensitive = _backup_has_sensitive(path)
            except Exception as exc:
                self.logger.warning('预览迁移备份失败(%s): %s', name, exc)
                stats['failed'] += 1
                continue
            if sensitive is None:
                stats['backups'] += 1
                stats['backups_unreadable'] += 1
            elif sensitive:
                stats['backups'] += 1
        return stats

    def _purge_sensitive_migration_backups(self) -> dict[str, int]:
        """清除敏感条目后，连带删除含敏感明文的迁移备份；无敏感的备份保留。

        无法读取的备份按「内容未知」保守删除，并单列计数，避免损坏文件
        被当成无敏感而静默留下。返回值区分 removed/unreadable/failed。
        """
        stats = {'removed': 0, 'unreadable': 0, 'failed': 0}
        parent = os.path.dirname(self._db_path())
        try:
            names = os.listdir(parent)
        except OSError as exc:
            self.logger.warning('扫描迁移备份目录失败: %s', exc)
            stats['failed'] = 1
            return stats
        for name in names:
            if '.db.migrated' not in name:
                continue
            path = os.path.join(parent, name)
            sensitive: bool | None = None
            try:
                sensitive = _backup_has_sensitive(path)
                if sensitive is False:
                    continue
                os.remove(path)
            except OSError as exc:
                self.logger.warning('删除含敏感内容的迁移备份失败(%s): %s', name, exc)
                stats['failed'] += 1
                continue
            stats['removed'] += 1
            if sensitive is None:
                stats['unreadable'] += 1
        return stats

    @ui.action(label='清理旧记忆', refresh_context=True)
    @plugin_entry(
        id='purge_memories',
        name='清理旧记忆',
        description=(
            '永久删除所有已加载角色库中已移除超过 30 天或距最后一次确认超过 365 天的记忆，释放容量名额。'
            '只删未固定的条目，不可撤销；执行前建议先导出 JSON。'
        ),
        input_schema={'type': 'object', 'properties': {}},
        metadata={'agent_hidden': True},
    )
    async def purge_memories(self, **_):
        total: dict[str, Any] = {'ok': True, 'anchors': 0, 'semantics': 0,
                                 'total': 0, 'databases': 0, 'failed': 0}
        for engine in list(self._engines.values()):
            try:
                one = await asyncio.to_thread(engine.purge_stale)
            except Exception as exc:
                # 单个库清理失败不整体报错：其余库照常清理，失败数回给面板
                total['failed'] += 1
                self.logger.warning('清理旧记忆失败: %s', exc)
                continue
            total['databases'] += 1
            for key in ('anchors', 'semantics', 'total'):
                total[key] += int(one.get(key) or 0)
        total['ok'] = total['failed'] == 0
        return Ok(total)

    async def _memory_action(self, action: str, table: str, memory_id: str, **kwargs):
        if table not in {'anchors', 'semantics'} or not memory_id:
            return Err(SdkError('table 与 id 都必填'))
        if action == 'correct' and not kwargs:
            return Err(SdkError('没有需要纠正的字段'))
        results = []
        capacity_hit = False
        for engine in self._engines.values():
            try:
                if action == 'confirm':
                    result = await asyncio.to_thread(engine.confirm, table, memory_id)
                elif action == 'pin':
                    result = await asyncio.to_thread(
                        engine.pin, table, memory_id, bool(kwargs.get('pinned')))
                elif action == 'correct':
                    result = await asyncio.to_thread(
                        engine.correct, table, memory_id, **kwargs)
                else:
                    result = await asyncio.to_thread(engine.archive, table, memory_id)
            except Exception as exc:
                self.logger.warning('面板记忆操作 %s 失败: %s', action, exc)
                continue
            if result.get('ok'):
                results.append(result)
            elif result.get('reason') == 'capacity':
                capacity_hit = True
        if results:
            return Ok(results[0])
        if capacity_hit:
            return Err(SdkError('活跃/待确认记忆已达上限，请先移除或清理旧记忆'))
        return Err(SdkError('没有找到这条记忆'))

    # ------------------------------------------------------------------ 定时维护

    @timer_interval(id='maintenance', seconds=3600, name='休眠与分层维护', auto_start=True)
    async def on_maintenance_timer(self, **_):
        """每小时把久未确认的事件/偏好降为休眠，再重算热温冷。"""
        if not self._settings.get('enabled', True):
            # 总开关关闭 = 写入与召回全停，休眠沉降也一起暂停，避免无人使用时空转
            return Ok({'skipped': 'disabled', 'slept': {'anchors': 0, 'semantics': 0},
                       'moved': {'hot': 0, 'warm': 0, 'cold': 0}})
        slept = {'anchors': 0, 'semantics': 0}
        moved = {'hot': 0, 'warm': 0, 'cold': 0}
        for character, engine in list(self._engines.items()):
            result = await self._run_maintenance(character, engine)
            if not result:
                continue
            for key, value in (result.get('slept') or {}).items():
                slept[key] = slept.get(key, 0) + int(value or 0)
            for key, value in (result.get('retier') or {}).items():
                moved[key] = moved.get(key, 0) + int(value or 0)
        return Ok({'slept': slept, 'moved': moved})

    # ------------------------------------------------------------------ 内部

    async def _run_maintenance(
        self, character: str, engine: MemoryEngine,
    ) -> dict[str, Any] | None:
        """跑单个库的维护。坏库只记警告，不让启动或定时器整体失败。"""
        if not hasattr(self, '_maintenance_errors'):
            # 手写 __new__ 构造的实例没有跑过 __init__，这里补一次，避免容错路径本身炸掉
            self._maintenance_errors = {}
        try:
            result = await asyncio.to_thread(engine.maintenance)
        except Exception as exc:  # noqa: BLE001 - 单库失败不能拖垮启动和定时器
            self._maintenance_errors[character] = str(exc)
            self.logger.warning(
                '维护失败，已跳过该库（其他库继续）：%s %s', character or '(default)', exc)
            return None
        self._maintenance_errors.pop(character, None)
        return result if isinstance(result, dict) else None

    def _working_window(self) -> int:
        """工作记忆行数，跟随设置（引擎写入与面板展示用同一个数）。"""
        value = self._settings.get('working_window', 8)
        if value is None:
            value = 8
        try:
            window = int(value)
        except (TypeError, ValueError):
            return 8
        return max(0, min(window, 50))

    def _character(self, kwargs: dict | None = None) -> str:
        """取角色名：优先宿主作用域 `ctx.current_lanlan`，再认宿主注入的 `_ctx`。"""
        ctx = getattr(self, 'ctx', None)
        name = getattr(ctx, 'current_lanlan', None) if ctx is not None else None
        if not name and isinstance(ctx, dict):
            name = ctx.get('lanlan_name')
        if name:
            return str(name)
        info = (kwargs or {}).get('_ctx')
        if isinstance(info, dict) and 'host_reply' in info and info.get('lanlan_name'):
            return str(info['lanlan_name'])
        return ''

    async def _load_settings(self) -> None:
        merged = dict(DEFAULT_SETTINGS)
        try:
            cfg = await self.config.dump(timeout=5.0)
            raw = (cfg or {}).get('settings') or {}
        except Exception as exc:
            self.logger.warning(f'读取配置失败，使用默认值: {exc}')
            self._settings = merged
            return
        if not isinstance(raw, dict):
            self.logger.warning('配置 settings 不是对象，使用默认值')
            self._settings = merged
            return
        for key, default in DEFAULT_SETTINGS.items():
            if key not in raw:
                continue
            try:
                if isinstance(default, bool):
                    value = (str(raw[key]).strip().lower() in {'1', 'true', 'yes', 'on'}
                             if isinstance(raw[key], str) else bool(raw[key]))
                else:
                    value = type(default)(raw[key])
            except (TypeError, ValueError, OverflowError):
                self.logger.warning(f'配置 {key} 类型不合法，保留默认值')
                continue
            if key in SETTING_RANGES:
                low, high = SETTING_RANGES[key]
                if not low <= value <= high:
                    self.logger.warning(f'配置 {key} 超出范围 {low}~{high}，保留默认值')
                    continue
            merged[key] = value
        self._settings = merged

    def _db_path(self, character: str = '') -> str:
        name = 'memory.db'
        if character:
            safe = re.sub(r'[^0-9A-Za-z\u4e00-\u9fff_-]', '_', character)[:24] or 'default'
            digest = hashlib.sha256(character.encode('utf-8')).hexdigest()[:8]
            name = f'memory-{safe}-{digest}.db'
        data_dir = getattr(self, 'data_path', None)
        if callable(data_dir):
            return str(data_dir(name))
        storage = getattr(self, 'storage_dir', None) or PLUGIN_DIR
        return os.path.join(str(storage), 'data', name)

    def _legacy_db_path(self, character: str) -> str:
        """0.4.9 及以前的角色库名，没有哈希后缀。"""
        safe = re.sub(r'[^0-9A-Za-z\u4e00-\u9fff_-]', '_', character)[:24] or 'default'
        data_dir = getattr(self, 'data_path', None)
        if callable(data_dir):
            return str(data_dir(f'memory-{safe}.db'))
        storage = getattr(self, 'storage_dir', None) or PLUGIN_DIR
        return os.path.join(str(storage), 'data', f'memory-{safe}.db')

    @staticmethod
    def _db_owner(path: str) -> str:
        try:
            conn = sqlite3.connect(path, timeout=5)
            try:
                row = conn.execute(
                    "SELECT v FROM meta WHERE k='character'").fetchone()
                return str(row[0]) if row else ''
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            return ''

    @staticmethod
    def _move_db_files(source: str, target: str) -> None:
        try:
            os.replace(source, target)
        except OSError:
            shutil.copy2(source, target)
            try:
                os.replace(source, source + '.migrated')
            except OSError:
                pass
        for suffix in ('-wal', '-shm'):
            side = source + suffix
            if os.path.exists(side):
                try:
                    os.replace(side, target + suffix)
                except OSError:
                    pass

    def _character_db_paths(self) -> list[str]:
        parent = os.path.dirname(self._db_path())
        try:
            names = os.listdir(parent)
        except OSError:
            return []
        return [os.path.join(parent, name) for name in names
                if name.startswith('memory-') and name.endswith('.db')]

    def _db_file_paths(self) -> list[str]:
        """所有可能存在的插件库：已加载的、未加载的角色库和老 memory.db。"""
        paths = {os.path.abspath(engine.store.db_path)
                 for engine in self._engines.values()}
        parent = os.path.dirname(self._db_path())
        legacy = os.path.abspath(self._db_path())
        if os.path.exists(legacy):
            paths.add(legacy)
        try:
            names = os.listdir(parent)
        except OSError:
            names = []
        for name in names:
            if name.startswith('memory-') and name.endswith('.db'):
                paths.add(os.path.abspath(os.path.join(parent, name)))
        return sorted(paths)

    def _probe_database(self, path: str) -> dict[str, Any]:
        """只读探针：不建 MemoryEngine、不跑 initialize，读完就关。

        只为让面板看见「没有挂载的角色库」，所以用 mode=ro 打开，绝不触发
        迁移或建索引这类写操作；库里表结构不认识时如实回报 ok=False。
        """
        info: dict[str, Any] = {'path': path, 'name': os.path.basename(path),
                                'character': '', 'anchors': 0, 'semantics': 0,
                                'pending': 0, 'conflict_groups': 0,
                                'working_turns': 0, 'last_activity': 0, 'ok': True}
        try:
            uri = Path(path).resolve().as_uri() + '?mode=ro'
            conn = sqlite3.connect(uri, uri=True, timeout=2)
        except (sqlite3.Error, OSError, ValueError) as exc:
            info['ok'] = False
            info['error'] = str(exc)[:80]
            return info
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT v FROM meta WHERE k='character'").fetchone()
            if row:
                info['character'] = str(row[0])
            info['anchors'] = int(conn.execute(
                'SELECT COUNT(*) FROM anchors').fetchone()[0])
            info['semantics'] = int(conn.execute(
                'SELECT COUNT(*) FROM semantics').fetchone()[0])
            info['pending'] = int(conn.execute(
                'SELECT COUNT(*) FROM ('
                'SELECT status FROM anchors UNION ALL SELECT status FROM semantics'
                ") WHERE status='pending'").fetchone()[0])
            info['conflict_groups'] = int(conn.execute(
                'SELECT COUNT(DISTINCT conflict_group) AS n FROM ('
                "SELECT conflict_group FROM anchors WHERE status='pending' "
                "AND conflict_group!='' UNION ALL "
                "SELECT conflict_group FROM semantics WHERE status='pending' "
                "AND conflict_group!='')").fetchone()[0])
            info['working_turns'] = int(conn.execute(
                'SELECT COUNT(*) FROM wm').fetchone()[0])
            info['last_activity'] = int(conn.execute(
                'SELECT MAX(created_at) FROM anchors').fetchone()[0] or 0)
        except (sqlite3.Error, ValueError) as exc:
            info['ok'] = False
            info['error'] = str(exc)[:80]
        finally:
            conn.close()
        return info

    def _unloaded_databases(self) -> list[dict[str, Any]]:
        """磁盘上存在但没挂载的库：只读快照，带 30 秒缓存防止面板刷新反复打开。"""
        now = time.monotonic()
        if self._unloaded_cache and now - self._unloaded_cache[0] < UNLOADED_PROBE_TTL:
            return [dict(item) for item in self._unloaded_cache[1]]
        loaded = {os.path.abspath(engine.store.db_path)
                  for engine in list(self._engines.values())}
        result = [self._probe_database(path) for path in self._db_file_paths()
                  if path not in loaded]
        self._unloaded_cache = (now, result)
        return [dict(item) for item in result]

    def _delete_candidates(self, character: str,
                           loaded: dict[str, Any]) -> list[str]:
        """只查这个角色对应的库；空串是默认库。绝不返回“所有库”的列表。

        历史入口曾用 None 表示“没指定角色”，而 null 会退化成遍历所有库：
        wm.id 与记忆 id 都是每库自增，遍历就会删到别的角色库里的同 id 行。
        现在两个入口都先把 None 归一化成空串，本函数只接受字符串。
        """
        target = os.path.abspath(self._db_path(character))
        return [target] if target in loaded or os.path.exists(target) else []

    def _migrate_legacy_role_db(self, character: str, target: str) -> None:
        legacy = self._legacy_db_path(character)
        if os.path.exists(target) or not os.path.exists(legacy):
            return
        owner = self._db_owner(legacy)
        if owner and owner != character:
            return
        self._move_db_files(legacy, target)

    def _adopt_legacy_db(self, target: str) -> None:
        legacy = self._db_path()
        if not os.path.exists(legacy):
            return
        engine = self._engines.pop('', None)
        if engine is not None:
            # 先把老库连接关掉并 checkpoint，否则 Windows 上 os.replace 会失败，
            # 复制主文件又会丢掉还在 WAL 里的最近写入。
            try:
                engine.store.close()
            except Exception as exc:
                self.logger.warning('关闭待迁移老库失败: %s', exc)
        try:
            os.replace(legacy, target)
        except OSError:
            shutil.copy2(legacy, target)
            try:
                os.replace(legacy, legacy + '.migrated')
            except OSError:
                pass
        for suffix in ('-wal', '-shm'):
            source = legacy + suffix
            if not os.path.exists(source):
                continue
            try:
                os.replace(source, target + suffix)
            except OSError:
                pass

    def _aggregate_stats(self) -> dict[str, Any]:
        total: dict[str, Any] = {'anchors': 0, 'semantics': 0, 'edges': 0,
                                 'working_turns': 0, 'turn_no': 0,
                                 'characters': len(self._engines),
                                 'fts_mode': 'unknown', 'pending_conflicts': 0,
                                 'cross_suspected': 0,
                                 'unique_index_skipped': [], 'stats_errors': []}
        tiers = {'hot': 0, 'warm': 0, 'cold': 0}
        statuses: dict[str, int] = {}
        max_role_used = 0
        skipped: list[str] = []
        # 拷贝一份：面板刷新在 worker 线程跑，可能遇上新库挂载
        for character, engine in list(self._engines.items()):
            try:
                stats = engine.store.stats()
            except Exception as exc:
                # 单库统计失败不能拖垮整张状态卡：跳过它并记下角色名
                total['stats_errors'].append(character)
                self.logger.warning(
                    '统计角色库失败(%s): %s', character or '默认库', exc)
                continue
            for key in ('anchors', 'semantics', 'edges', 'working_turns', 'turn_no',
                        'pending_conflicts', 'cross_suspected'):
                total[key] += int(stats.get(key) or 0)
            total['fts_mode'] = stats.get('fts_mode') or total['fts_mode']
            for name in stats.get('unique_index_skipped') or []:
                if name not in skipped:
                    skipped.append(name)
            for key, value in (stats.get('tiers') or {}).items():
                tiers[key] = tiers.get(key, 0) + int(value or 0)
            engine_statuses = stats.get('statuses') or {}
            max_role_used = max(
                max_role_used,
                int(engine_statuses.get('active') or 0)
                + int(engine_statuses.get('pending') or 0),
            )
            for key, value in engine_statuses.items():
                statuses[key] = statuses.get(key, 0) + int(value or 0)
        total['tiers'] = tiers
        total['statuses'] = statuses
        total['max_role_used'] = max_role_used
        total['unique_index_skipped'] = skipped
        return total

    def _engine_error(self, character: str) -> str:
        if self._engine_errors.get(character) == 'capacity':
            return f'角色记忆库数量已达上限 {MAX_ENGINES}，请先导出并清理旧角色库'
        return '记忆引擎初始化失败，请检查插件数据目录是否可写'

    def _allow_write(self, character: str) -> bool:
        """每角色每分钟最多 30 次写入，防止模型刷条目把库撑爆。"""
        now = time.monotonic()
        recent = [stamp for stamp in self._write_times.get(character, [])
                  if now - stamp < WRITE_WINDOW_SECONDS]
        if len(recent) >= WRITE_LIMIT:
            self._write_times[character] = recent
            return False
        recent.append(now)
        self._write_times[character] = recent
        return True

    async def _ensure_engine(self, character: str = '') -> MemoryEngine | None:
        engine = self._engines.get(character)
        if engine is None and not character and len(self._engines) == 1:
            # 与老库迁移共用锁：迁移过程中不要把半个状态交给无角色调用
            async with self._init_lock:
                if len(self._engines) == 1:
                    return next(iter(self._engines.values()))
                engine = self._engines.get(character)
        if engine is not None:
            return engine
        async with self._init_lock:
            engine = self._engines.get(character)
            if engine is not None:
                return engine
            if len(self._engines) >= MAX_ENGINES:
                self.logger.warning('角色记忆库数量已达上限 %s，拒绝继续创建', MAX_ENGINES)
                self._engine_errors[character] = 'capacity'
                return None
            try:
                db_path = self._db_path(character)
                if character and not os.path.exists(db_path):
                    self._migrate_legacy_role_db(character, db_path)
                if character and not os.path.exists(db_path):
                    self._adopt_legacy_db(db_path)
                os.makedirs(os.path.dirname(db_path), exist_ok=True)
                engine = await asyncio.to_thread(MemoryEngine, db_path, dict(self._settings))
                if character and not engine.store.get_owner():
                    engine.store.set_owner(character)
                self._engines[character] = engine
                self._engine_errors.pop(character, None)
                self._ready = True
            except Exception as exc:
                self.logger.error(f'初始化记忆库失败: {exc}')
                self._ready = False
                return None
        return engine
