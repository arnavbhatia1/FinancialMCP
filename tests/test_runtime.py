"""Offline tests for how the server runs: concurrency, output, config, network."""

import asyncio
import json
import threading
import time

from financial_mcp import market_data, server


def test_a_slow_tool_does_not_stall_the_others(monkeypatch):
    def price(symbol, fresh=False):
        time.sleep(0.5 if symbol == "SLOW" else 0)
        return 1.0

    monkeypatch.setattr(market_data, "get_current_price", price)
    finished = []

    async def call(symbol):
        await server.mcp.call_tool("get_price", {"symbol": symbol})
        finished.append(symbol)

    async def main():
        await asyncio.gather(call("SLOW"), call("FAST"))

    asyncio.run(main())
    assert finished == ["FAST", "SLOW"]


def test_batch_downloads_do_not_overlap(monkeypatch):
    """yf.download keeps results in module globals, so calls must not overlap."""
    active, peak = [], []

    def download(*args, **kwargs):
        active.append(1)
        peak.append(len(active))
        time.sleep(0.05)
        active.pop()

    monkeypatch.setattr(market_data.yf, "download", download)
    threads = [threading.Thread(target=market_data.yf_download, args=("X",)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(peak) == 1


def test_output_is_always_strict_json():
    np = __import__("numpy")
    out = server._json({
        "a": float("nan"), "b": [float("inf")], "c": np.int64(3), "d": np.bool_(True),
        "e": np.float64("nan"),
    })

    def reject(token):
        raise AssertionError(token)

    assert json.loads(out, parse_constant=reject) == {
        "a": None, "b": [None], "c": 3, "d": True, "e": None,
    }


def test_network_transports_listen_locally_unless_told_otherwise():
    assert server.DEFAULT_CONFIG["server"]["host"] == "127.0.0.1"
    assert server.mcp.settings.host == "127.0.0.1"


def test_config_in_the_working_directory_is_ignored(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("server:\n  port: 1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(server, "_root", str(tmp_path / "installed"))
    monkeypatch.delenv("FINANCIAL_MCP_CONFIG", raising=False)
    assert server._load_config()["server"]["port"] != 1


def test_malformed_config_falls_back_to_defaults(monkeypatch, tmp_path):
    bad = tmp_path / "c.yaml"
    bad.write_text("- just\n- a list\n")
    monkeypatch.setenv("FINANCIAL_MCP_CONFIG", str(bad))
    assert server._load_config()["server"]["port"] == 8520


def test_bad_log_level_does_not_stop_startup():
    assert server._log_level_name("verbose", "WARNING") == "WARNING"
    assert server._log_level_name("debug", "WARNING") == "DEBUG"
