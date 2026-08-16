"""BroadcasterCore 测试 — stdlib sqlite3 实现 SqlStore"""

import sqlite3

import pytest

from do_logic import BroadcasterCore


class SqliteStore:
    def __init__(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row

    def exec(self, query: str, *params):
        cur = self.conn.execute(query, params)
        self.conn.commit()
        return [dict(r) for r in cur.fetchall()]


@pytest.fixture
def core():
    return BroadcasterCore(SqliteStore(), secret="s3cret", backlog=5)


def _sig(n):
    return {"trace_id": f"tid_{n}", "signal_type": "open_long", "ts": n}


# ── api_key 校验 ────────────────────────────────────────────────────

def test_verify_secret_fallback(core):
    assert core.verify_api_key("s3cret")
    assert not core.verify_api_key("wrong")
    assert not core.verify_api_key("")


def test_registry_overrides_secret(core):
    core.add_worker("客户A", "key_A")
    assert core.verify_api_key("key_A")
    assert not core.verify_api_key("s3cret")  # 注册表非空后 secret 失效
    core.toggle_worker("客户A")  # disabled
    assert not core.verify_api_key("key_A")


# ── 注册 / replay / pull ────────────────────────────────────────────

def test_register_replay_and_pull(core):
    for i in range(1, 4):
        core.append_signal(_sig(i))
    reg = core.register("s3cret", "w1", last_seq=1)
    assert reg["worker_id"] == "w1"
    assert [e["seq"] for e in reg["replay"]] == [2, 3]

    core.append_signal(_sig(4))
    result = core.pull("s3cret", reg["conn_token"], after_seq=3)
    assert result["disconnect"] is None
    assert [e["seq"] for e in result["entries"]] == [4]
    assert result["entries"][0]["signal"]["trace_id"] == "tid_4"


def test_supersede_old_connection(core):
    reg1 = core.register("s3cret", "w1", 0)
    reg2 = core.register("s3cret", "w1", 0)
    assert core.pull("s3cret", reg1["conn_token"], 0)["disconnect"] == "superseded"
    assert core.pull("s3cret", reg2["conn_token"], 0)["disconnect"] is None


def test_disable_kicks_connection(core):
    core.add_worker("w1", "key_1")
    reg = core.register("key_1", "w1", 0)
    core.toggle_worker("w1")
    assert core.pull("key_1", reg["conn_token"], 0)["disconnect"] == "disabled"


def test_worker_id_mismatch_rejected(core):
    core.add_worker("registered_name", "key_1")
    assert core.register("key_1", "impostor", 0) is None
    reg = core.register("key_1", "registered_name", 0)
    assert reg["worker_id"] == "registered_name"
    # 不传 worker_id 用注册表规范名
    reg2 = core.register("key_1", "", 0)
    assert reg2["worker_id"] == "registered_name"


# ── backlog / seq ───────────────────────────────────────────────────

def test_backlog_trim_keeps_seq_monotonic(core):
    for i in range(1, 9):  # backlog=5
        core.append_signal(_sig(i))
    assert core.signal_count == 8
    reg = core.register("s3cret", "w1", 0)
    assert [e["seq"] for e in reg["replay"]] == [4, 5, 6, 7, 8]


# ── 历史 / 去重 ─────────────────────────────────────────────────────

def test_history_rolling(core):
    for i in range(15):
        core.append_history(f"msg{i}")
    hist = core.recent_history()
    assert len(hist) == 10
    assert hist[0] == "msg5" and hist[-1] == "msg14"


def test_event_dedup(core):
    assert not core.seen_event("evt_1")
    assert core.seen_event("evt_1")
    assert not core.seen_event("")  # 空 id 不去重


# ── Worker CRUD ─────────────────────────────────────────────────────

def test_worker_crud_and_masking(core):
    core.add_worker("客户A", "gwk_1234567890abcdef")
    listed = core.masked_workers()
    assert listed[0]["api_key"] == "gwk_12****cdef"
    assert core.delete_worker("客户A")
    assert not core.delete_worker("客户A")
    assert core.masked_workers() == []


def test_online_workers_after_pull(core):
    reg = core.register("s3cret", "w1", 0)
    core.pull("s3cret", reg["conn_token"], 0)
    online = core.online_workers()
    assert len(online) == 1
    assert online[0]["worker_id"] == "w1"


# ── 源管理 ──────────────────────────────────────────────────────────

def test_source_discovery_and_toggle(core):
    assert core.touch_source("Telegram", "telegram") == "active"
    assert core.touch_source("Telegram", "telegram") == "active"
    sources = core.list_sources()
    assert len(sources) == 1
    assert sources[0]["msg_count"] == 2

    toggled = core.toggle_source("Telegram")
    assert toggled["status"] == "disabled"
    assert core.touch_source("Telegram", "telegram") == "disabled"  # 计数仍增但状态停用
    assert core.toggle_source("不存在") is None


def test_source_empty_name_falls_back_to_type(core):
    assert core.touch_source("", "lark") == "active"
    assert core.list_sources()[0]["name"] == "lark"


# ── 自定义规则 KV ───────────────────────────────────────────────────

def test_custom_rules_roundtrip(core):
    assert core.get_custom_rules() == {}
    core.set_custom_rules({"open_long": [r"梭哈\s*(\d+)"]})
    assert core.get_custom_rules() == {"open_long": ["梭哈\\s*(\\d+)"]}
    core.set_custom_rules({})
    assert core.get_custom_rules() == {}


# ── 遥测与控制回执 ──────────────────────────────────────────────────

def test_telemetry_save_and_get(core):
    assert core.get_telemetry("w1") is None
    core.save_telemetry("w1", '{"equity": 10000, "mt5_connected": true}')
    t = core.get_telemetry("w1")
    assert t["data"]["equity"] == 10000
    core.save_telemetry("w1", '{"equity": 9999}')  # 覆盖更新
    assert core.get_telemetry("w1")["data"]["equity"] == 9999


def test_control_result_roundtrip(core):
    assert core.get_control_result("c1") is None
    core.save_control_result("c1", "w1", True, "Telegram → live")
    r = core.get_control_result("c1")
    assert r["ok"] is True and r["worker_id"] == "w1"
