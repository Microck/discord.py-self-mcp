import json

import httpx
import pytest
from mcp.server.transport_security import TransportSecurityMiddleware

from discord_py_self_mcp import main


@pytest.mark.asyncio
async def test_run_app_exits_with_actionable_error_when_token_missing(
    monkeypatch, capsys
):
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)

    with pytest.raises(SystemExit) as exc:
        await main.run_app()

    assert exc.value.code == 1
    assert "DISCORD_TOKEN is not set" in capsys.readouterr().err


def test_main_selects_streamable_http_transport(monkeypatch):
    selected = {}

    async def fake_http(host, port):
        selected["transport"] = "streamable-http"
        selected["host"] = host
        selected["port"] = port

    def fake_run(coroutine):
        selected["coroutine"] = coroutine
        with pytest.raises(StopIteration):
            coroutine.send(None)

    monkeypatch.setattr(main, "run_streamable_http", fake_http)
    monkeypatch.setattr(main.asyncio, "run", fake_run)
    monkeypatch.setattr(
        main.sys,
        "argv",
        ["discord-py-self-mcp", "--transport", "streamable-http", "--host", "127.0.0.2", "--port", "8999"],
    )

    main.main()

    assert selected["transport"] == "streamable-http"
    assert selected["host"] == "127.0.0.2"
    assert selected["port"] == 8999


def test_create_streamable_http_app_exposes_mcp_route():
    http_app = main.create_streamable_http_app()

    assert [route.path for route in http_app.routes] == ["/mcp"]
    security = http_app.routes[0].endpoint.session_manager.security_settings
    assert security.enable_dns_rebinding_protection is True
    assert security.allowed_hosts == ["127.0.0.1", "127.0.0.1:*"]
    assert security.allowed_origins == ["http://127.0.0.1", "http://127.0.0.1:*"]


def test_streamable_http_security_allowlist_tracks_selected_loopback_host():
    http_app = main.create_streamable_http_app("127.0.0.2")

    security = http_app.routes[0].endpoint.session_manager.security_settings
    assert security.allowed_hosts == ["127.0.0.2", "127.0.0.2:*"]
    assert security.allowed_origins == ["http://127.0.0.2", "http://127.0.0.2:*"]
    middleware = TransportSecurityMiddleware(security)
    assert middleware._validate_host("127.0.0.2:7781") is True
    assert middleware._validate_host("127.0.0.1:7781") is False


def test_streamable_http_only_allows_loopback_hosts():
    assert main._is_loopback_host("127.0.0.1") is True
    assert main._is_loopback_host("::1") is True
    assert main._is_loopback_host("localhost") is True
    assert main._is_loopback_host("0.0.0.0") is False
    assert main._is_loopback_host("192.168.1.10") is False


@pytest.mark.asyncio
async def test_http_does_not_advertise_or_dispatch_local_file_uploads(tmp_path, monkeypatch):
    report = tmp_path / "report.txt"
    report.write_text("example report", encoding="utf-8")
    monkeypatch.setenv("UPLOAD_DIRS", str(tmp_path))

    http_app = main.create_streamable_http_app()
    manager = http_app.routes[0].endpoint.session_manager
    headers = {"accept": "application/json, text/event-stream"}
    async with manager.run(), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=http_app), base_url="http://127.0.0.1"
    ) as client:
        async def rpc(method, params=None):
            payload = {"jsonrpc": "2.0", "id": 1, "method": method}
            if params is not None:
                payload["params"] = params
            response = await client.post("/mcp", json=payload, headers=headers)
            response.raise_for_status()
            message = next(
                json.loads(line.removeprefix("data: "))
                for line in response.text.splitlines()
                if line.startswith("data: ")
            )
            if method == "initialize":
                headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            return message["result"]

        initialized = await rpc("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "upload-test", "version": "1"},
        })
        headers["MCP-Protocol-Version"] = initialized["protocolVersion"]
        response = await client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })
        response.raise_for_status()

        tools = {tool["name"]: tool for tool in (await rpc("tools/list"))["tools"]}
        for name, destination in (("send_message", "channel_id"), ("send_thread_message", "thread_id")):
            properties = tools[name]["inputSchema"]["properties"]
            assert "file_paths" not in properties
            assert {"content", destination} <= properties.keys()
            result = await rpc("tools/call", {
                "name": name,
                "arguments": {destination: "1", "content": "", "file_paths": [str(report)]},
            })
            assert result["isError"]
            assert "Local file uploads require stdio" in result["content"][0]["text"]

    for tool in main.registry.get_tool_definitions():
        if tool.name in {"send_message", "send_thread_message"}:
            assert "file_paths" in tool.inputSchema["properties"]
