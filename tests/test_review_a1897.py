"""A1897 深审修复回归：确认项逐条留用例。

- 扫描候选携带角色库名；裁决按角色路由，不被空串/遍历覆盖；
- quote 裁决采信的旧原话即使早于工作记忆窗口，新条也直接 active；
- 永久删除后其他行 cross_refs 里的快照与撤销快照同步剔除；
- 语义条目按 created_at 回退时间戳，超出时间窗不报冲突；
- 候选按最新优先取，不再保留最旧 500 条；
- 脱敏导出与备份扫描识别 cross_refs 里的敏感原话快照；
- 未挂载库以只读方式打开，不触发迁移写入。
"""

from __future__ import annotations

import asyncio
import time

import pytest
from temporal_memory import TemporalMemoryPlugin
from temporal_memory.engine import DEFAULT_SETTINGS, MemoryEngine
from temporal_memory.memory_store import MemoryStore


@pytest.fixture()
def engine(tmp_path):
    return MemoryEngine(str(tmp_path / 'memory.db'))


def _make_plugin(tmp_path) -> TemporalMemoryPlugin:
    plugin = TemporalMemoryPlugin.__new__(TemporalMemoryPlugin)
    plugin.ctx = None
    plugin.storage_dir = str(tmp_path)
    plugin._settings = dict(DEFAULT_SETTINGS)
    plugin._engines = {}
    plugin._engine_errors = {}
    plugin._init_lock = asyncio.Lock()
    return plugin


def _seed_conflict(engine: MemoryEngine, tag: str) -> dict[str, object]:
    engine.observe('钥匙改放到第二个抽屉了', ts=1000,
                   source_event_id=f'evt-{tag}')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    engine.cross_check_all()
    return result['anchor']


# ---------------------------------------------------------------- 角色路由

def test_scan_candidate_carries_character_and_resolve_routes(tmp_path):
    """扫描候选挂角色库名；按 character 裁决只落到指定库。"""
    plugin = _make_plugin(tmp_path)
    engine_a = asyncio.run(plugin._ensure_engine('A'))
    engine_b = asyncio.run(plugin._ensure_engine('B'))
    assert engine_a is not None and engine_b is not None
    anchor_a = _seed_conflict(engine_a, 'A')
    _seed_conflict(engine_b, 'B')

    scan = asyncio.run(plugin.cross_check_scan())
    assert scan.ok is True
    characters = {item.get('character') for item in scan.value['candidates']}
    assert characters == {'A', 'B'}

    only_a = asyncio.run(plugin.cross_check_scan(character='A'))
    assert only_a.ok is True
    assert only_a.value['candidates']
    assert all(item['character'] == 'A' for item in only_a.value['candidates'])

    resolved = asyncio.run(plugin.resolve_cross(
        'anchors', str(anchor_a['id']), 'manual', character='A'))
    assert resolved.ok is True

    # 同一条目 id 在 B 库里不存在：不能遍历到 A 误裁决。
    not_found = asyncio.run(plugin.resolve_cross(
        'anchors', str(anchor_a['id']), 'manual', character='B'))
    assert not_found.ok is False


def test_empty_character_treated_as_default_not_wildcard(tmp_path):
    """空串角色按默认库处理，不能退化成遍历所有库。"""
    plugin = _make_plugin(tmp_path)
    default_engine = asyncio.run(plugin._ensure_engine(''))
    assert default_engine is not None
    _seed_conflict(default_engine, 'default')
    scan = asyncio.run(plugin.cross_check_scan(character=''))
    assert scan.ok is True
    assert all(item['character'] == '' for item in scan.value['candidates'])


# ---------------------------------------------------------------- quote 裁决

def test_quote_resolve_new_active_old_archived(engine):
    """quote 分支：新条直接 active（trusted 跳过窗口校验），旧条归档。"""
    engine.observe('钥匙改放到第二个抽屉了', ts=1000, source_event_id='evt-a1')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()

    resolved = engine.resolve_cross('anchors', anchor['id'], 'quote')
    assert resolved['ok'] is True and resolved['decision'] == 'quote'

    old = engine.store.get_memory('anchors', anchor['id'])
    assert old['status'] == 'archived'
    fresh = engine.store.get_memory('anchors', resolved['new_id'])
    assert fresh['status'] == 'active'
    assert fresh['source_kind'] == 'manual'


# ---------------------------------------------------------------- 删除清台账

def test_delete_removes_cross_ref_snapshot(engine):
    """被删条目的引用快照从其他 manual 行的 cross_refs 一并剔除。"""
    quote_row = engine.store.add_anchor(
        summary='生日当天约会', quote='生日当天约会', ts=1000,
        source_kind='chat_turn')
    manual = engine.store.add_anchor(
        summary='普通登记条目', quote='普通登记条目',
        source_kind='manual', status='active')
    engine.store.set_cross_status(
        'anchors', manual['id'],
        cross_refs=[f"anchors:{quote_row['id']}|生日当天约会"],
        record_revision=False)

    engine.store.delete_permanent('anchors', quote_row['id'])

    left = engine.store.get_memory('anchors', manual['id'])
    assert left['cross_refs'] in ('[]', '')


def test_delete_wm_turn_removes_ref_snapshot(engine):
    """工作记忆原话删除后，其他行台账里的 wm 引用快照同步清掉。"""
    engine.observe('钥匙改放到第二个抽屉了', ts=1000, source_event_id='evt-a2')
    turn = next(t for t in engine.store.recent_turns(50) if t['role'] == '用户')
    manual = engine.store.add_anchor(
        summary='普通登记条目', quote='普通登记条目',
        source_kind='manual', status='active')
    engine.store.set_cross_status(
        'anchors', manual['id'],
        cross_refs=[f"wm:{turn['id']}|{turn['content']}"],
        record_revision=False)

    engine.store.delete_working_turn(int(turn['id']))

    left = engine.store.get_memory('anchors', manual['id'])
    assert left['cross_refs'] in ('[]', '')


# ---------------------------------------------------------------- 时间窗

def test_old_semantic_outside_window_not_conflict(engine):
    """语义行按 created_at 回退时间戳；超出时间窗不与今日原话报冲突。"""
    old = engine.store.add_semantic(
        '我喜欢喝咖啡', tags=['咖啡'], source_kind='manual', status='active')
    old_ts = 1640995200  # 2022-01-01
    with engine.store._session() as conn:
        conn.execute('UPDATE semantics SET created_at=? WHERE id=?',
                     (old_ts, old['id']))
    engine.store.add_anchor(
        summary='我不喜欢咖啡', quote='我不喜欢咖啡', ts=int(time.time()),
        source_kind='chat_turn')

    report = engine.cross_check_all()
    hit_on_old = [c for c in report['candidates'] if c['id'] == old['id']]
    assert hit_on_old == []


# ---------------------------------------------------------------- 候选排序

def test_candidates_pick_newest_first(engine):
    """候选按 created_at 倒序取，满额时保留最新条目而非最旧条目。"""
    now = int(time.time())
    old_row = engine.store.add_anchor(
        summary='旧登记条目', quote='旧登记条目', source_kind='manual',
        status='active')
    middle_row = engine.store.add_anchor(
        summary='中登记条目', quote='中登记条目', source_kind='manual',
        status='active')
    new_row = engine.store.add_anchor(
        summary='新登记条目', quote='新登记条目', source_kind='manual',
        status='active')
    with engine.store._session() as conn:
        conn.execute('UPDATE anchors SET created_at=? WHERE id=?',
                     (now - 30 * 86400, old_row['id']))
        conn.execute('UPDATE anchors SET created_at=? WHERE id=?',
                     (now - 10 * 86400, middle_row['id']))
        conn.execute('UPDATE anchors SET created_at=? WHERE id=?',
                     (now, new_row['id']))

    candidates = engine.store.cross_layer_candidates()['manual']
    stamps = [int(row['created_at']) for row in candidates]
    assert stamps == sorted(stamps, reverse=True)
    ids = {row['id'] for row in candidates}
    assert old_row['id'] in ids and new_row['id'] in ids


# ---------------------------------------------------------------- 敏感快照

def test_redacted_export_drops_sensitive_snapshot(engine):
    """正文不敏感、仅 cross_refs 快照命中敏感词：脱敏导出剔除该行并剥离台账。"""
    manual = engine.store.add_anchor(
        summary='普通登记条目', quote='普通登记条目',
        source_kind='manual', status='active')
    engine.store.set_cross_status(
        'anchors', manual['id'],
        cross_refs=['anchors:epi_x|生日当天约会'], record_revision=False)

    redacted = engine.export(include_sensitive=False)
    kept = [a for a in redacted['anchors'] if a['id'] == manual['id']]
    assert kept == []

    included = engine.export(include_sensitive=True)
    kept_full = [a for a in included['anchors'] if a['id'] == manual['id']]
    assert kept_full and 'cross_refs' in kept_full[0]


def test_backup_scan_reads_cross_refs_snapshot(engine):
    """迁移备份扫描不能漏掉 cross_refs 里的敏感原话快照。"""
    from temporal_memory import _backup_has_sensitive

    manual = engine.store.add_anchor(
        summary='普通登记条目', quote='普通登记条目',
        source_kind='manual', status='active')
    engine.store.set_cross_status(
        'anchors', manual['id'],
        cross_refs=['anchors:epi_x|生日当天约会'], record_revision=False)
    engine.store.close()

    assert _backup_has_sensitive(engine.store.db_path) is True


# ---------------------------------------------------------------- 只读打开

def test_readonly_store_does_not_migrate_nonexistent(tmp_path):
    """未挂载库只读打开：不建目录、不跑 initialize，缺库也不在构造期写入。"""
    missing = tmp_path / 'nested' / 'memory.db'
    store = MemoryStore(missing, readonly=True)
    assert not missing.parent.exists()
    store.close()


def test_readonly_store_reads_existing_database(tmp_path, engine):
    """已存在的库以只读方式打开后能正常读取，不触发 DDL 写入。"""
    engine.remember('记住我对猫毛过敏', ts=1_000_000)
    engine.store.close()

    ro = MemoryStore(engine.store.db_path, readonly=True)
    anchors = ro.all_anchors()
    assert anchors and '猫毛过敏' in (anchors[0]['summary'] or '')
    ro.close()
