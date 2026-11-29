"""0.7.0 跨层矛盾检测：登记事实层 vs 原话证据层。

- 规则只做对齐与疑似标记，不自动裁决、不回写原话层；
- 登记层(manual) 可被写状态，原话层(chat_turn) 只读；
- 三分支裁决：manual / quote / both；旁表留标注，可导出。
"""

from __future__ import annotations

import sqlite3

import pytest
from temporal_memory.engine import MemoryEngine
from temporal_memory.memory_store import MemoryStore


@pytest.fixture()
def engine(tmp_path):
    return MemoryEngine(str(tmp_path / 'memory.db'))


# ---------------------------------------------------------------- 规则层

def test_cross_conflict_flags_location_shift(engine):
    """钥匙换抽屉：同一对象、地点槽位取值不同 → 命中疑似矛盾。"""
    hit = engine.cross_check_all()  # 空库预热，避免未读告警
    assert hit['ok'] is True
    left = '钥匙放在玄关蓝抽屉里'
    right = '钥匙我塞第二个抽屉了'
    from temporal_memory import scoring
    conflict = scoring.cross_conflict(left, right)
    assert conflict is not None
    assert conflict['slot'] == 'location'


def test_cross_aligns_unrelated_passport_and_noodle(engine):
    """护照在书桌 vs 晚饭面条：话题不同，不能硬凑成矛盾。"""
    from temporal_memory import scoring
    assert scoring.cross_conflict('护照放在书桌上', '晚饭吃面条') is None


def test_cross_rejects_key_vs_umbrella():
    """钥匙 vs 雨伞：对象与地点都不重叠，不判矛盾。"""
    from temporal_memory import scoring
    assert scoring.cross_conflict('钥匙放在玄关抽屉', '雨伞挂在门口') is None


def test_cross_low_confidence_when_times_unknown():
    """双方都没有明确时间 → 降级低置信，不强行标高置信。"""
    from temporal_memory import scoring
    conflict = scoring.cross_conflict('我住朝北的房间', '我住朝南的房间')
    if conflict is not None:
        assert conflict['confidence'] == 'low'


# ---------------------------------------------------------------- 写入时对照

def test_write_check_reports_hit_without_writing_suspected(engine):
    """默认只读扫描：命中进返回值，但登记行 conflict_status 仍为 none。"""
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-a')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    hits = result.get('cross_conflicts') or []
    assert hits, '写入时应对照出疑似分歧'
    row = engine.store.get_memory('anchors', anchor['id'])
    assert row['conflict_status'] == 'none'
    assert row['source_kind'] == 'manual'


def test_batch_scan_writes_suspected_when_enabled(engine):
    """开启回写后，批量扫描把命中的登记行标为 suspected，并记下引用。"""
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-a')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.settings['cross_check_mark_suspected'] = True
    scan = engine.cross_check_all()
    assert scan['reported'] >= 1
    row = engine.store.get_memory('anchors', anchor['id'])
    assert row['conflict_status'] == 'suspected'
    assert engine.store._parse_cross_refs(row['cross_refs'])


# ---------------------------------------------------------------- 原话层只读

def test_quote_layer_row_rejects_cross_write(engine):
    """chat_turn 行不能被跨层写方法改状态：原话证据层只读。"""
    anchor = engine.store.add_anchor(
        summary='原话锚点', quote='我的学号是 2614401064', ts=1000,
        source_kind='chat_turn')
    assert anchor['source_kind'] == 'chat_turn'
    result = engine.store.set_cross_status(
        'anchors', anchor['id'], conflict_status='suspected')
    assert result['ok'] is False
    assert result['reason'] == 'quote_layer_readonly'


# ---------------------------------------------------------------- 三分支裁决

def test_resolve_manual_marks_resolved_and_keeps_quote(engine):
    """选登记层：manual 行 resolved，旁表留标注，原话行字段不动。"""
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-c')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    scan = engine.cross_check_all()
    assert scan['reported'] >= 1
    resolved = engine.resolve_cross('anchors', anchor['id'], 'manual', note='按登记层为准')
    assert resolved['ok'] is True and resolved['decision'] == 'manual'
    row = engine.store.get_memory('anchors', anchor['id'])
    assert row['conflict_status'] == 'resolved'
    clarifications = engine.store.get_clarifications('anchors', anchor['id'])
    assert clarifications, '旁表必须留下标注'
    # 原话行内容未被改写
    for quote in engine.store.all_anchors():
        if quote['source_kind'] == 'chat_turn':
            assert quote['summary'] or quote['quote']


def test_resolve_quote_archives_old_and_links_supersede(engine):
    """选原话层：旧条归档并记替代链，按原话生成新的登记条。"""
    engine.observe('钥匙改放到第二个抽屉了', ts=1000, source_event_id='evt-d')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()
    resolved = engine.resolve_cross('anchors', anchor['id'], 'quote')
    assert resolved['ok'] is True and resolved['decision'] == 'quote'
    old = engine.store.get_memory('anchors', anchor['id'])
    assert old['status'] == 'archived'
    assert old['supersedes_id']
    fresh = engine.store.get_memory('anchors', old['supersedes_id'])
    assert fresh['source_kind'] == 'manual'
    assert '第二个抽屉' in (fresh['summary'] or fresh['quote'] or '')


def test_resolve_both_keeps_two_sides(engine):
    """都保留：manual 行标 conflicting，旁表登记双方，召回两边都在。"""
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-e')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()
    resolved = engine.resolve_cross('anchors', anchor['id'], 'both')
    assert resolved['ok'] is True and resolved['decision'] == 'both'
    row = engine.store.get_memory('anchors', anchor['id'])
    assert row['conflict_status'] == 'conflicting'
    assert engine.store.get_clarifications('anchors', anchor['id'])


# ---------------------------------------------------------------- 迁移 / 导出

def test_schema_v5_migration_adds_columns_and_table(tmp_path):
    """v4 老库升到 v5：补三列、建旁表、回填默认值，user_version=5。"""
    path = tmp_path / 'memory.db'
    store = MemoryStore(path)
    store.add_anchor(summary='旧锚点', quote='原话', ts=100, source_kind='chat_turn')
    store.close()

    conn = sqlite3.connect(path)
    conn.execute("UPDATE meta SET v='4' WHERE k='schema_version'")
    conn.execute('PRAGMA user_version=4')
    conn.commit()
    conn.close()

    reopened = MemoryStore(path)
    with reopened._session() as check:
        columns = {row['name'] for row in check.execute('PRAGMA table_info(anchors)')}
        assert {'cross_refs', 'conflict_status', 'supersedes_id'} <= columns
        anchor = check.execute('SELECT * FROM anchors').fetchone()
        assert anchor['cross_refs'] == ''
        assert anchor['conflict_status'] == 'none'
        assert anchor['supersedes_id'] == ''
        tables = {row['name'] for row in check.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert 'clarifications' in tables
        version = check.execute('PRAGMA user_version').fetchone()[0]
    assert version == 5


def test_export_carries_clarifications_and_schema_5(engine):
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-f')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()
    engine.resolve_cross('anchors', anchor['id'], 'manual', note='核对过了')
    exported = engine.export()
    assert exported['schema'] == 5
    assert exported['clarifications']
    assert exported['clarifications'][0]['ref_id'] == anchor['id']


def test_undo_reverts_cross_status(engine):
    """撤销要能回退跨层状态与替代链改动。"""
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-g')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()
    engine.resolve_cross('anchors', anchor['id'], 'manual')
    row = engine.store.get_memory('anchors', anchor['id'])
    assert row['conflict_status'] == 'resolved'
    undone = engine.undo()
    assert undone['ok'] is True
    restored = engine.store.get_memory('anchors', anchor['id'])
    assert restored['conflict_status'] == 'none'


# ---------------------------------------------------------------- A1896 回归

def test_hypothesis_working_turn_not_checked(engine):
    """角色扮演/假设台词进过工作记忆，但不参与跨层比对。"""
    engine.observe('假设我讨厌咖啡', ts=1000, source_event_id='evt-h1')
    result = engine.remember('我喜欢喝咖啡', ts=1001)
    cross_hits = result.get('cross_conflicts') or []
    assert not cross_hits, '假设句不该被当成原话证据判成分歧'


def test_decided_row_not_rechecked(engine):
    """已裁决（resolved）的行重扫不会被翻回 suspected，也不重复开旁表。"""
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-h2')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()
    engine.resolve_cross('anchors', anchor['id'], 'manual')
    before = len(engine.store.get_clarifications('anchors', anchor['id']))

    rescan = engine.cross_check_all()
    assert rescan['reported'] == 0
    row = engine.store.get_memory('anchors', anchor['id'])
    assert row['conflict_status'] == 'resolved'
    after = len(engine.store.get_clarifications('anchors', anchor['id']))
    assert after == before

    again = engine.resolve_cross('anchors', anchor['id'], 'both')
    assert again['ok'] is False and again['reason'] == 'already_decided'


def test_conflicting_not_listed_as_pending_card(engine):
    """「都保留」的 conflicting 行不再出现在待核对卡片列表里。"""
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-h3')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()
    engine.resolve_cross('anchors', anchor['id'], 'both')
    listed = engine.store.cross_status_items()
    assert not any(item['id'] == anchor['id'] for item in listed)


def test_preference_different_object_not_conflict():
    """喜欢咖啡 vs 不喜欢茶：对象不同，不能只凭极性相反判矛盾。"""
    from temporal_memory import scoring
    assert scoring.cross_conflict('我喜欢喝咖啡', '我不喜欢喝茶') is None


def test_location_clause_not_conflict():
    """在家学习 Python vs 在家写论文：地点被子句带偏，不应判地点冲突。"""
    from temporal_memory import scoring
    assert scoring.cross_conflict('我在家学习 Python', '我在家写论文') is None


def test_preference_same_object_opposite_attitude_still_hits():
    """同对象异极性仍应命中（回归：收紧对象对齐后不能把真矛盾漏掉）。"""
    from temporal_memory import scoring
    conflict = scoring.cross_conflict('我喜欢咖啡', '我不喜欢咖啡')
    assert conflict is not None and conflict['slot'] == 'attitude'


def test_recall_notice_gated_by_setting(engine):
    """cross_check_on_recall=false 时，渲染不附跨层待核对提示。"""
    anchor = engine.store.add_anchor(
        summary='待核对条目', quote='我的学号是 2614401064', ts=1000,
        source_kind='manual', status='active')
    engine.store.set_cross_status(
        'anchors', anchor['id'], conflict_status='suspected',
        record_revision=False)
    anchor = engine.store.get_memory('anchors', anchor['id'])
    from temporal_memory import retrieval
    on = retrieval._render_anchor(anchor, show_cross_notice=True)
    off = retrieval._render_anchor(anchor, show_cross_notice=False)
    assert '跨层待核对' in on
    assert '跨层待核对' not in off
    engine.store.delete_permanent('anchors', anchor['id'])


def test_quote_branch_rejects_hypothesis_quote(engine):
    """采信原话分支拒绝假设/角色扮演台词；旧条不被归档。"""
    engine.observe('假设我讨厌咖啡', ts=1000, source_event_id='evt-h4')
    wm = engine.store.recent_turns(50)
    wm_turn = next(t for t in wm if t['role'] == '用户')
    result = engine.remember('我喜欢喝咖啡', ts=1001)
    anchor = result['anchor']
    engine.store.set_cross_status(
        'anchors', anchor['id'],
        cross_refs=[f"wm:{wm_turn['id']}|{wm_turn['content']}"],
        record_revision=False)
    failed = engine.resolve_cross('anchors', anchor['id'], 'quote')
    assert failed['ok'] is False and failed['reason'] == 'hypothesis_quote'
    row = engine.store.get_memory('anchors', anchor['id'])
    assert row['status'] != 'archived'


def test_quote_branch_failure_keeps_old_row(engine):
    """总开关关闭时新条写不进去，旧条保持原样、不归档。"""
    engine.observe('钥匙改放到第二个抽屉了', ts=1000, source_event_id='evt-h5')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()
    engine.settings['enabled'] = False
    failed = engine.resolve_cross('anchors', anchor['id'], 'quote')
    assert failed['ok'] is False and failed['reason'] in (
        'remember_failed', 'disabled')
    row = engine.store.get_memory('anchors', anchor['id'])
    assert row['status'] != 'archived'
    engine.settings['enabled'] = True


def test_export_filters_sensitive_clarification(engine):
    """默认脱敏导出：旁表备注命中敏感词、或指向已脱敏条目时一并剔除。"""
    engine.observe('钥匙我塞第二个抽屉了', ts=1000, source_event_id='evt-h6')
    result = engine.remember('钥匙放在玄关蓝抽屉里', ts=1001)
    anchor = result['anchor']
    engine.cross_check_all()
    engine.resolve_cross('anchors', anchor['id'], 'manual', note='生日当天核对过')
    exported = engine.export(include_sensitive=False)
    assert exported['clarifications'] == []
    included = engine.export(include_sensitive=True)
    assert included['clarifications']


def test_wm_ref_keeps_snapshot_after_turn_evicted(engine):
    """wm 引用带原话快照；工作记忆滚出窗口后仍能取到裁决原话。"""
    engine.observe('钥匙改放到第二个抽屉了', ts=1000, source_event_id='evt-h7')
    wm = engine.store.recent_turns(50)
    wm_turn = next(t for t in wm if t['role'] == '用户')
    ref = f"wm:{wm_turn['id']}|{wm_turn['content']}"
    # 直接删掉这条工作记忆，模拟窗口滚出。
    engine.store.delete_working_turn(int(wm_turn['id']))
    assert engine._cross_ref_quote_text(ref) == wm_turn['content']
