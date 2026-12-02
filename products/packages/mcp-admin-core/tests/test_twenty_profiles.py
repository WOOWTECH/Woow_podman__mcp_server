"""20 帳號的持久設定、容量縮減、還原與日誌隔離。"""
from __future__ import annotations

import dataclasses
import json

import pytest
from fastapi import HTTPException

from mcp_admin_core import profiles, request_budget, restore_guard
from mcp_admin_core.config.store import ConfigStore
from mcp_admin_core.launch_policy import LaunchPolicy, set_launch_policy
from mcp_admin_core.routers import logs


@pytest.fixture
def twenty_policy(monkeypatch):
    policy = LaunchPolicy(command="test-child", max_extra_profiles=19, profile_child_memory_mib=100,
                          profile_memory_reserve_mib=request_budget.minimum_gateway_memory_mib(),
                          connection_keys=frozenset({"odoo_username", "odoo_password"}))
    set_launch_policy(policy)
    monkeypatch.setattr(profiles, "_memory_limit_mib", lambda: 3072)
    return policy


async def populated(fresh_store):
    await fresh_store.load()
    await fresh_store.update({"mcp_auth_token": "fixture-existing-default",
                              "connection": {"odoo_username": "owner", "odoo_password": "fixture-owner-key"}})
    registry = profiles.ProfileRegistry(fresh_store)
    for number in range(1, 20):
        row = await registry.create(f"User {number}")
        store = registry.store_for(row["id"])
        assert await store.get("connection") == {"odoo_username": "", "odoo_password": ""}
        await store.patch("connection", {"odoo_username": f"user-{number}", "odoo_password": f"fixture-key-{number}"})
    return registry


async def test_twenty_accounts_survive_reload_with_unchanged_credentials(fresh_store, twenty_policy):
    registry = await populated(fresh_store)
    rows = await registry.list()
    assert len(rows) == 20 and all(row["disabled_reason"] is None for row in rows)
    assert len({row["port"] for row in rows}) == 20
    before = {row["id"]: await registry.store_for(row["id"]).load() for row in rows}
    assert len({cfg["mcp_auth_token"] for cfg in before.values()}) == 20
    with pytest.raises(HTTPException) as exc:
        await registry.create("User 21")
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "profile_limit_reached"
    reloaded = profiles.ProfileRegistry(ConfigStore(fresh_store.path))
    assert await reloaded.list() == rows
    for profile_id, config in before.items():
        assert await reloaded.store_for(profile_id).load() == config
        assert await reloaded.resolve_token(config["mcp_auth_token"]) == profile_id
    assert before["default"]["mcp_auth_token"] == "fixture-existing-default"
    assert await reloaded.resolve_token("fixture-unknown") is None


async def test_lower_memory_preserves_all_twenty_accounts_and_refuses_only_excess_children(
        fresh_store, twenty_policy, monkeypatch):
    registry = await populated(fresh_store)
    files = {p: p.read_bytes() for p in fresh_store.path.parent.rglob("config.json")}
    monkeypatch.setattr(profiles, "_memory_limit_mib", lambda: 1024)
    reloaded = profiles.ProfileRegistry(ConfigStore(fresh_store.path))
    rows = await reloaded.list()
    assert len(rows) == 20
    assert sum(row["disabled_reason"] is None for row in rows) == 4
    for row in rows[4:]:
        assert row["disabled_reason"] == "memory_capacity"
        assert not await reloaded.may_start(row["id"])
    assert rows[-1]["required_memory_mib"] == 2546
    assert {p: p.read_bytes() for p in files} == files
    monkeypatch.setattr(profiles, "_memory_limit_mib", lambda: 3072)
    assert all(row["disabled_reason"] is None for row in await reloaded.list())


async def test_twenty_account_restore_preserves_backend_and_revokes_every_mcp_token(
        fresh_store, twenty_policy, tmp_path):
    registry = await populated(fresh_store)
    before = {row["id"]: await registry.store_for(row["id"]).load() for row in await registry.list()}
    destination = tmp_path.parent / (tmp_path.name + "-restored")
    restore_guard.prepare(fresh_store.path.parent, destination)
    for profile_id, config in before.items():
        relative = "config.json" if profile_id == "default" else f"profiles/{profile_id}/config.json"
        restored = json.loads((destination / relative).read_text())
        assert restored["connection"] == config["connection"]
        assert restored["mcp_server"] == config["mcp_server"]
        assert restored["mcp_auth_token"] == ""
        assert restored["mcp_auth_revoked"] is True
        assert (await registry.store_for(profile_id).load())["mcp_auth_token"] == config["mcp_auth_token"]
    assert json.loads((destination / "config.json").read_text())["profile_index"] == before["default"]["profile_index"]


def test_twenty_live_log_buffers_survive_deleted_account_churn(monkeypatch):
    ids = ["default", *(f"{i:024x}" for i in range(1, 20))]
    monkeypatch.setattr(profiles, "existing_profile_ids", lambda: set(ids))
    buffer = logs._ProfileLogBuffers(logs.PROFILE_LOG_LINES, logs.PROFILE_LOG_MESSAGE_BYTES, logs.MAX_LOG_PROFILES)
    monkeypatch.setattr(logs, "_log_buffer", buffer)
    for profile_id in ids:
        logs._append_log_line_sync(f"record-{profile_id}", profile_id=profile_id)
    for i in range(50, 80):
        logs._append_log_line_sync("deleted", profile_id=f"{i:024x}")
    for profile_id in ids:
        assert [row["message"] for row in buffer.entries(profile_id)] == [f"record-{profile_id}"]


@pytest.mark.parametrize("value", [-1, 20, True, 19.5, "19"])
def test_invalid_profile_ceiling_is_rejected(value):
    with pytest.raises(ValueError, match="max_extra_profiles"):
        LaunchPolicy(command="test-child", max_extra_profiles=value)


def test_three_gib_request_budget_accounts_for_twenty_children(twenty_policy, monkeypatch):
    monkeypatch.setattr(request_budget, "_memory_limit_mib", lambda: 3072)
    assert request_budget.runtime_inputs(3072) == (20, 100)
    budget = request_budget.BudgetLimits.from_env()
    reserved = 20 * 100 + request_budget.GATEWAY_BASELINE_MIB + request_budget.SAFETY_MARGIN_MIB
    assert reserved + budget.total / request_budget.MIB * request_budget.AMPLIFICATION <= 3072
    # Lower ceilings for other products still apply, even though the core can index twenty accounts.
    smaller = dataclasses.replace(twenty_policy, max_extra_profiles=2, profile_child_memory_mib=300)
    assert profiles.current_profile_capacity(3072, smaller).limit == 2


@pytest.mark.parametrize("ceiling,accounts", [(646, 1), (745, 1), (746, 2), (1024, 4), (1536, 9), (2048, 15),
                                               (2256, 17), (2545, 19), (2546, 20), (3072, 20)])
def test_admitted_odoo_accounts_leave_the_minimum_request_budget_and_safety_margin(
        twenty_policy, monkeypatch, ceiling, accounts):
    monkeypatch.setattr(request_budget, "_memory_limit_mib", lambda: ceiling)
    assert request_budget.runtime_inputs(ceiling) == (accounts, 100)
    limits = request_budget.BudgetLimits.from_env()
    used = accounts * 100 + request_budget.GATEWAY_BASELINE_MIB + request_budget.SAFETY_MARGIN_MIB
    assert used + limits.total / request_budget.MIB * request_budget.AMPLIFICATION <= ceiling
    assert profiles.current_profile_capacity(ceiling).required_memory_mib(accounts - 1) <= ceiling


async def test_default_profile_keeps_legacy_startup_below_the_full_gateway_reserve(
        fresh_store, twenty_policy, monkeypatch):
    await fresh_store.load()
    registry = profiles.ProfileRegistry(fresh_store)
    for ceiling in (495, 496, 512, 645):
        monkeypatch.setattr(profiles, "_memory_limit_mib", lambda: ceiling)
        assert registry.capacity().limit == 0
        assert registry.capacity().required_memory_mib(0) == 646
        assert await registry.may_start("default")
        assert (await registry.list())[0]["disabled_reason"] is None


async def test_memory_refusal_reports_the_odoo_reserve(fresh_store, twenty_policy, monkeypatch):
    monkeypatch.setattr(profiles, "_memory_limit_mib", lambda: 1024)
    registry = profiles.ProfileRegistry(fresh_store)
    for number in range(3):
        await registry.create(f"User {number}")
    with pytest.raises(HTTPException) as exc:
        await registry.create("One too many for 1g")
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "profile_memory_insufficient"
    assert exc.value.detail["required_memory_mib"] == 1046
    assert "546 MiB reserve" in exc.value.detail["message"]
    assert "另保留 546 MiB" in exc.value.detail["message"]


@pytest.mark.parametrize("value", [255, 16385, True, 546.5, "546"])
def test_invalid_gateway_reserve_is_rejected(value):
    with pytest.raises(ValueError, match="profile_memory_reserve_mib"):
        LaunchPolicy(command="test-child", profile_memory_reserve_mib=value)


def test_unmodified_products_keep_their_original_memory_admission():
    policy = LaunchPolicy(command="test-child", max_extra_profiles=2, profile_child_memory_mib=300)
    capacity = profiles.current_profile_capacity(1024, policy)
    assert capacity.limit == 1
    assert capacity.memory_reserve_mib == 256
