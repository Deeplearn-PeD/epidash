"""MCP tools: direct function tests + real protocol round-trip.

The tool functions are exercised directly (FastMCP's @tool decorator
returns the original function) and once through an in-memory MCP client
session to prove the wire-level surface works.
"""

import json
from contextlib import asynccontextmanager

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import (
    create_connected_server_and_client_session as make_session,
)

from epidash.mcpsrv import auth as mcp_auth
from epidash.mcpsrv import server as mcp_server


@asynccontextmanager
async def keyed_context(store):
    """Point the tools at the store and fake an authenticated dk_ key."""
    mcp_server.set_store(store)
    token = mcp_auth._current_key.set(
        {"key_id": 1, "name": "tests", "key_prefix": "dk_tests"}
    )
    try:
        yield
    finally:
        mcp_auth._current_key.reset(token)


@pytest.fixture()
def env(store, settings):
    return store, settings


class TestDashboardWorkflow:
    """create → add charts → publish round trip via MCP tools."""

    async def test_full_workflow(self, env):
        store, settings = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Dengue RJ", description="weekly")
            assert d["status"] == "draft" and d["slug"]

            chart = await mcp_server.add_chart(
                d["id"], "line", title="cases",
                data={"columns": ["week", "cases"], "rows": [["2024-01", 10], ["2024-02", 15]]},
                position={"order": 1},
            )
            assert chart["dashboard_id"] == d["id"]

            got = await mcp_server.get_dashboard(d["id"])
            assert [c["id"] for c in got["charts"]] == [chart["id"]]

            published = await mcp_server.publish_dashboard(d["id"], confirm=True)
            assert published["status"] == "published"
            assert published["url"] == f"{settings.base_url}/#/d/{d['slug']}"

            stats = await mcp_server.get_view_stats(d["id"])
            assert stats["views"] == 0

    async def test_create_attributes_dashboard_to_key_name(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Dengue RJ")
        assert d["created_by"] == "tests"

    async def test_create_author_overrides_key_name(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Dengue RJ", author="fccoelho")
        assert d["created_by"] == "fccoelho"

    async def test_update_dashboard_can_correct_author(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Dengue RJ")
            assert d["created_by"] == "tests"
            updated = await mcp_server.update_dashboard(d["id"], author="fccoelho")
        assert updated["created_by"] == "fccoelho"
        assert store.get_dashboard(d["id"])["created_by"] == "fccoelho"

    async def test_create_and_update_language(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Casos de dengue", language="pt-BR")
            assert d["language"] == "pt-BR"
            updated = await mcp_server.update_dashboard(d["id"], language="en")
        assert updated["language"] == "en"
        assert store.get_dashboard(d["id"])["language"] == "en"

    async def test_owner_sub_round_trip(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Dengue RJ", owner_sub="sub-abc")
            assert d["owner_sub"] == "sub-abc"
            updated = await mcp_server.update_dashboard(d["id"], owner_sub="sub-xyz")
        assert updated["owner_sub"] == "sub-xyz"
        assert store.get_dashboard(d["id"])["owner_sub"] == "sub-xyz"

    async def test_list_dashboards_and_audit_log(self, env):
        store, _ = env
        async with keyed_context(store):
            await mcp_server.create_dashboard("A", slug="a")
            await mcp_server.create_dashboard("B", slug="b")
            listed = await mcp_server.list_dashboards()
            assert {d["slug"] for d in listed} == {"a", "b"}

            audit = await mcp_server.get_audit_log()
            actions = [row["action"] for row in audit]
            assert actions.count("create_dashboard") == 2
            assert all(row["key_id"] == 1 for row in audit)

    async def test_update_dashboard_partial(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Old", description="keep me")
            out = await mcp_server.update_dashboard(d["id"], title="New")
            assert out["title"] == "New"
            assert out["description"] == "keep me"

    async def test_missing_dashboard_raises_tool_error(self, env):
        store, _ = env
        async with keyed_context(store):
            with pytest.raises(ToolError, match="not found"):
                await mcp_server.get_dashboard(12345)
            with pytest.raises(ToolError, match="not found"):
                await mcp_server.publish_dashboard(12345, confirm=True)
            with pytest.raises(ToolError, match="not found"):
                await mcp_server.delete_dashboard(12345, confirm=True)

    async def test_delete_dashboard_removes_charts(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Doomed", slug="doomed")
            chart = await mcp_server.add_chart(
                d["id"], "line",
                data={"columns": ["w", "c"], "rows": [["2024-01", 1]]},
            )
            deleted = await mcp_server.delete_dashboard(d["id"], confirm=True)
            assert deleted["id"] == d["id"]
            assert deleted["slug"] == "doomed"
            assert store.get_dashboard(d["id"]) is None
            assert store.get_chart(chart["id"]) is None
            assert store.list_charts(d["id"]) == []
            # The deletion is audited as 'ok'.
            audit = await mcp_server.get_audit_log()
            row = next(r for r in audit if r["action"] == "delete_dashboard")
            assert row["result"] == "ok"
            assert row["target_id"] == str(d["id"])


class TestConfirmGating:
    """Destructive/outward actions must be refused without confirm=true."""

    async def test_publish_requires_confirm(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D", slug="c1")
            with pytest.raises(ToolError, match="Refused"):
                await mcp_server.publish_dashboard(d["id"], confirm=False)
            assert store.get_dashboard(d["id"])["status"] == "draft"
            # The refusal is audited as 'refused'.
            audit = await mcp_server.get_audit_log()
            assert audit[0]["action"] == "publish_dashboard"
            assert audit[0]["result"] == "refused"

    async def test_unpublish_requires_confirm(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D", slug="c2")
            await mcp_server.publish_dashboard(d["id"], confirm=True)
            with pytest.raises(ToolError, match="Refused"):
                await mcp_server.unpublish_dashboard(d["id"], confirm=False)
            assert store.get_dashboard(d["id"])["status"] == "published"
            await mcp_server.unpublish_dashboard(d["id"], confirm=True)
            assert store.get_dashboard(d["id"])["status"] == "draft"

    async def test_remove_chart_requires_confirm(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D")
            c = await mcp_server.add_chart(d["id"], "kpi", data={"value": 1})
            with pytest.raises(ToolError, match="Refused"):
                await mcp_server.remove_chart(c["id"], confirm=False)
            assert store.get_chart(c["id"]) is not None
            removed = await mcp_server.remove_chart(c["id"], confirm=True)
            assert removed["id"] == c["id"]

    async def test_delete_dashboard_requires_confirm(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D", slug="d3l")
            await mcp_server.add_chart(d["id"], "kpi", data={"value": 1})
            with pytest.raises(ToolError, match="Refused"):
                await mcp_server.delete_dashboard(d["id"], confirm=False)
            assert store.get_dashboard(d["id"]) is not None
            await mcp_server.delete_dashboard(d["id"], confirm=True)
            assert store.get_dashboard(d["id"]) is None


class TestAuthorAttribution:
    """EPIDASH_REQUIRE_AUTHOR: dashboards must belong to a person."""

    async def test_unattributed_ok_when_not_required(self, env):
        store, settings = env
        assert settings.require_author is False
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D")
            assert d["created_by"] == "tests"  # key-name fallback, allowed

    async def test_unattributed_rejected_when_required(self, env):
        store, settings = env
        settings.require_author = True
        async with keyed_context(store):
            # key-name fallback ('tests') must NOT count as attribution
            with pytest.raises(ToolError, match="author attribution required"):
                await mcp_server.create_dashboard("No owner")

    async def test_author_satisfies_requirement(self, env):
        store, settings = env
        settings.require_author = True
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Owned", author="alice")
            assert d["created_by"] == "alice"

    async def test_owner_sub_satisfies_requirement(self, env):
        store, settings = env
        settings.require_author = True
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Owned", owner_sub="sub-1")
            assert d["owner_sub"] == "sub-1"

    async def test_blank_author_rejected_when_required(self, env):
        store, settings = env
        settings.require_author = True
        async with keyed_context(store):
            with pytest.raises(ToolError, match="author attribution required"):
                await mcp_server.create_dashboard("No owner", author="   ")


class TestChartValidation:
    """Per-kind data envelopes are validated before persistence."""

    async def _dashboard(self, store):
        return await mcp_server.create_dashboard("D")

    async def test_line_envelope_ok(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await self._dashboard(store)
            chart = await mcp_server.add_chart(
                d["id"], "line", data={"columns": ["x", "y"], "rows": [["a", 1]]}
            )
            assert chart["id"] > 0

    @pytest.mark.parametrize("kind", ["scatter", "area", "histogram", "box", "heatmap"])
    async def test_plot_kinds_round_trip(self, env, kind):
        store, _ = env
        async with keyed_context(store):
            d = await self._dashboard(store)
            chart = await mcp_server.add_chart(
                d["id"], kind, data={"columns": ["x", "y"], "rows": [[1, 2]]}
            )
            assert chart["kind"] == kind
            updated = await mcp_server.update_chart(chart["id"], title="renamed")
            assert updated["title"] == "renamed"

    async def test_missing_columns_rejected(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await self._dashboard(store)
            with pytest.raises(ToolError, match="columns"):
                await mcp_server.add_chart(d["id"], "bar", data={"rows": [[1]]})

    async def test_ragged_rows_rejected(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await self._dashboard(store)
            with pytest.raises(ToolError, match="row 0"):
                await mcp_server.add_chart(
                    d["id"], "pie",
                    data={"columns": ["a", "b"], "rows": [["only-one"]]},
                )

    async def test_kpi_requires_value(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await self._dashboard(store)
            with pytest.raises(ToolError, match="value"):
                await mcp_server.add_chart(d["id"], "kpi", data={"label": "no value"})
            ok = await mcp_server.add_chart(d["id"], "kpi", data={"value": 42})
            assert ok["data"]["value"] == 42

    async def test_choropleth_requires_uf_values(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await self._dashboard(store)
            with pytest.raises(ToolError, match="values"):
                await mcp_server.add_chart(d["id"], "choropleth", data={})
            with pytest.raises(ToolError, match="UF codes"):
                await mcp_server.add_chart(
                    d["id"], "choropleth", data={"values": {"BRA": 1}}
                )
            ok = await mcp_server.add_chart(
                d["id"], "choropleth", data={"values": {"SP": 10, "RJ": 5}}
            )
            assert ok["data"]["values"]["SP"] == 10

    async def test_update_chart_validates_against_new_kind(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await self._dashboard(store)
            c = await mcp_server.add_chart(d["id"], "kpi", data={"value": 1})
            with pytest.raises(ToolError, match="columns"):
                await mcp_server.update_chart(c["id"], kind="line", data={"value": 2})
            # valid against the *existing* kind when kind is unchanged
            out = await mcp_server.update_chart(c["id"], data={"value": 3})
            assert out["data"]["value"] == 3

    async def test_update_missing_chart(self, env):
        store, _ = env
        async with keyed_context(store):
            with pytest.raises(ToolError, match="not found"):
                await mcp_server.update_chart(999, title="x")


class TestProtocolRoundTrip:
    """Full MCP protocol: initialize, list tools, call a tool."""

    async def test_list_and_call_over_the_wire(self, store):
        mcp_server.set_store(store)
        async with make_session(mcp_server.mcp) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            assert {
                "create_dashboard", "update_dashboard", "publish_dashboard",
                "unpublish_dashboard", "add_chart", "update_chart",
                "remove_chart", "list_dashboards", "get_dashboard",
                "get_view_stats", "get_audit_log",
            } <= names

            result = await session.call_tool(
                "create_dashboard", {"title": "Wire", "slug": "wire"}
            )
            assert not result.isError
            payload = json.loads(result.content[0].text)
            assert payload["slug"] == "wire"

            result = await session.call_tool(
                "add_chart",
                {"dashboard_id": payload["id"], "kind": "bar",
                 "data": {"columns": ["a"], "rows": [[1]]}},
            )
            assert not result.isError

    async def test_tool_error_over_the_wire(self, store):
        mcp_server.set_store(store)
        async with make_session(mcp_server.mcp) as session:
            await session.initialize()
            result = await session.call_tool(
                "add_chart",
                {"dashboard_id": 999, "kind": "line",
                 "data": {"columns": ["a"], "rows": [[1]]}},
            )
            assert result.isError


class TestDataSourceTools:
    """attach/get/refresh/remove data sources via MCP tools."""

    async def _chart(self, store):
        d = await mcp_server.create_dashboard("D", slug="ds-dash")
        return await mcp_server.add_chart(
            d["id"], "line", title="t",
            data={"columns": ["m", "v"], "rows": [["Jan", 1]]},
        )

    async def test_attach_refreshes_immediately(self, env, monkeypatch):
        store, _ = env
        async with keyed_context(store):
            chart = await self._chart(store)

            async def fake_refresh(s, chart_id, client=None):
                s.update_chart_data(chart_id, {"columns": ["m", "v"], "rows": [["Fev", 9]]})
                s.record_data_source_refresh(chart_id, "ok")
                return {"status": "ok"}

            monkeypatch.setattr("epidash.refresher.refresh_source", fake_refresh)
            src = await mcp_server.attach_data_source(
                chart["id"], "url_json", "https://x.test/data", 60
            )
            assert src["kind"] == "url_json" and src["last_refresh"]["status"] == "ok"
            got = await mcp_server.get_data_source(chart["id"])
            assert got["refresh_interval_s"] == 60

    async def test_attach_validation(self, env):
        store, _ = env
        async with keyed_context(store):
            chart = await self._chart(store)
            with pytest.raises(ToolError, match="at least 30"):
                await mcp_server.attach_data_source(chart["id"], "url_json", "u", 5)
            with pytest.raises(ToolError, match="needs a url"):
                await mcp_server.attach_data_source(chart["id"], "url_json")

    async def test_attach_postgres_source(self, env, monkeypatch):
        import os

        store, _ = env
        monkeypatch.setenv("EPIDASH_PG_DSN_DENGUE", "postgres://ro@db.test/dengue")
        async with keyed_context(store):
            chart = await self._chart(store)

            async def fake_refresh(s, chart_id, client=None):
                s.record_data_source_refresh(chart_id, "ok")
                return {"status": "ok"}

            monkeypatch.setattr("epidash.refresher.refresh_source", fake_refresh)
            src = await mcp_server.attach_data_source(
                chart["id"], "postgres", source="dengue",
                sql="SELECT month, cases FROM weekly", refresh_interval_s=60,
            )
            assert src["kind"] == "postgres"
            # DSN never stored — only the logical name
            assert store.get_data_source(chart["id"])["spec"] == {
                "source": "dengue", "sql": "SELECT month, cases FROM weekly"
            }

            with pytest.raises(ToolError, match="unknown postgres source"):
                await mcp_server.attach_data_source(
                    chart["id"], "postgres", source="nope", sql="SELECT 1"
                )
            with pytest.raises(ToolError, match="'sql'"):
                await mcp_server.attach_data_source(
                    chart["id"], "postgres", source="dengue"
                )

    async def test_get_missing_source(self, env):
        store, _ = env
        async with keyed_context(store):
            with pytest.raises(ToolError, match="no data source"):
                await mcp_server.get_data_source(999)

    async def test_remove_requires_confirm(self, env):
        store, _ = env
        async with keyed_context(store):
            chart = await self._chart(store)
            store.set_data_source(chart["id"], "url_json", {"url": "u"})
            with pytest.raises(ToolError, match="NOT executed"):
                await mcp_server.remove_data_source(chart["id"])
            out = await mcp_server.remove_data_source(chart["id"], confirm=True)
            assert out["removed"] is True
            assert store.get_data_source(chart["id"]) is None

    async def test_duplicate_dashboard_tool(self, env):
        store, settings = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("Dengue", slug="orig")
            await mcp_server.add_chart(
                d["id"], "kpi", title="total", data={"value": 3}
            )
            copy = await mcp_server.duplicate_dashboard(
                d["id"], new_title="Copy", author="fccoelho"
            )
            assert copy["status"] == "draft"
            assert copy["title"] == "Copy"
            assert copy["created_by"] == "fccoelho"
            assert copy["url"].endswith(f"/#/d/{copy['slug']}")
            got = await mcp_server.get_dashboard(copy["id"])
            assert len(got["charts"]) == 1

    async def test_duplicate_missing(self, env):
        store, _ = env
        async with keyed_context(store):
            with pytest.raises(ToolError, match="not found"):
                await mcp_server.duplicate_dashboard(999)

    async def test_style_charts_tool(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D")
            envelope = {"columns": ["m", "v"], "rows": [["Jan", 1]]}
            c1 = await mcp_server.add_chart(d["id"], "line", title="a", data=envelope)
            c2 = await mcp_server.add_chart(d["id"], "bar", title="b", data=envelope)
            out = await mcp_server.style_charts(d["id"], {"color": "#4ade80"})
            assert out["charts_styled"] == 2
            charts = (await mcp_server.get_dashboard(d["id"]))["charts"]
            assert charts[0]["spec"]["color"] == "#4ade80"
            assert charts[1]["spec"]["color"] == "#4ade80"

    async def test_style_charts_rejects_empty(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D")
            with pytest.raises(ToolError, match="non-empty"):
                await mcp_server.style_charts(d["id"], {})

    async def test_markdown_chart_envelope(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D")
            c = await mcp_server.add_chart(
                d["id"], "markdown", title="Notes",
                data={"text": "## Resumo\n- caso 1\n- caso 2"},
            )
            assert c["kind"] == "markdown"
            got = await mcp_server.get_dashboard(d["id"])
            assert "Resumo" in got["charts"][0]["data"]["text"]

    async def test_markdown_validation(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D")
            with pytest.raises(ToolError, match="'text'"):
                await mcp_server.add_chart(d["id"], "markdown", data={})
            with pytest.raises(ToolError, match="too long"):
                await mcp_server.add_chart(
                    d["id"], "markdown", data={"text": "x" * 10_001}
                )

    async def test_audit_log_filters(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D", slug="af")
            await mcp_server.publish_dashboard(d["id"], confirm=True)
            everything = await mcp_server.get_audit_log()
            assert len(everything) >= 2
            only_create = await mcp_server.get_audit_log(action="create_dashboard")
            assert {r["action"] for r in only_create} == {"create_dashboard"}
            only_this = await mcp_server.get_audit_log(dashboard_id=d["id"])
            assert all(r["target_id"] == str(d["id"]) for r in only_this)


class TestAccessTools:
    """set_dashboard_access + share token lifecycle via MCP."""

    async def test_set_visibility_requires_confirm(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D", slug="vis")
            with pytest.raises(ToolError, match="NOT executed"):
                await mcp_server.set_dashboard_access(d["id"], "unlisted")
            out = await mcp_server.set_dashboard_access(
                d["id"], "restricted", confirm=True
            )
            assert out["visibility"] == "restricted"

    async def test_invalid_visibility(self, env):
        store, _ = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D", slug="vis2")
            with pytest.raises(ToolError, match="invalid visibility"):
                await mcp_server.set_dashboard_access(d["id"], "secret", confirm=True)

    async def test_share_token_lifecycle(self, env):
        store, settings = env
        async with keyed_context(store):
            d = await mcp_server.create_dashboard("D", slug="share")
            with pytest.raises(ToolError, match="NOT executed"):
                await mcp_server.create_share_token(d["id"])
            out = await mcp_server.create_share_token(
                d["id"], expires_in_days=7, confirm=True
            )
            assert out["token"].startswith("st_")
            assert f"?t={out['token']}#/d/" in out["url"]
            listed = await mcp_server.list_share_tokens(d["id"])
            assert [r["token"] for r in listed] == [out["token"]]
            revoked = await mcp_server.revoke_share_token(out["token"], confirm=True)
            assert revoked["revoked"] is True
            with pytest.raises(ToolError, match="not found"):
                await mcp_server.revoke_share_token(out["token"], confirm=True)

    async def test_create_share_token_missing_dashboard(self, env):
        store, _ = env
        async with keyed_context(store):
            with pytest.raises(ToolError, match="not found"):
                await mcp_server.create_share_token(999, confirm=True)
