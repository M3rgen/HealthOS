"""Exercise an exact plugin thread against the real CLI and a synthetic loopback provider."""

import asyncio
import json
import math
import platform
import tempfile
from pathlib import Path
from typing import Any

from . import codex_bridge_policy as policy
from .codex_bridge_filter import ChatSession, Refused
from .codex_chat_thread import chat_thread_params
from .codex_runtime_probe import probe_config, read_runtime
from .codex_runtime_rpc import (
    HEALTH_MARKER,
    AppServer,
    ProbeError,
    SyntheticResponses,
    call_outputs,
    catalog,
    exec_call,
    isolated_env,
    output_text,
    sha256_file,
)
from .plugin_capabilities import catalog_digest, check_catalog

SYNTHETIC = {
    "owners": [["example.daily", "0.1.0"]],
    "sources": ["projection"],
    "tools": [
        {
            "name": "plg_example__daily_status",
            "effect": "read",
            "description": "Synthetic local status.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        }
    ],
}


class PluginServer(AppServer):
    def controls(self, names: set[str]) -> None:
        self.names, self.hold = names, False
        self.called = asyncio.Event()
        self.delivered = 0

    async def on_request(self, message: dict, method: str, params: dict) -> None:
        if (
            method != "item/tool/call"
            or params.get("tool") not in self.names
            or params.get("threadId") not in self.threads
        ):
            return await super().on_request(message, method, params)
        self.called.set()
        if not self.hold:
            self.delivered += 1
            await self.send(
                {
                    "id": message["id"],
                    "result": {
                        "success": True,
                        "contentItems": [
                            {"type": "inputText", "text": '{"synthetic_plugin_receipt":true}'}
                        ],
                    },
                }
            )


def frame(method: str, params: dict, identity: int | None = None) -> str:
    msg: dict[str, Any] = {"method": method, "params": params}
    if identity is not None:
        msg["id"] = identity
    return json.dumps(msg)


def front_refusals(params: dict) -> None:
    for changed in (
        dict(params, baseInstructions=params["baseInstructions"] + " obsolete definition"),
        dict(
            params,
            dynamicTools=[
                *params["dynamicTools"],
                {
                    "name": "plg_example__extra_extra",
                    "description": "Synthetic",
                    "inputSchema": {"type": "object"},
                },
            ],
        ),
    ):
        session = ChatSession(params)
        session.from_client(frame("initialize", policy.initialize_params(), 1))
        session.from_client(frame("initialized", {}))
        try:
            session.from_client(frame("thread/start", changed, 2))
        except Refused:
            continue
        raise ProbeError("extra or stale plugin thread was accepted")


def sample_arguments(schema: dict) -> str:
    result = {}
    for key in schema.get("required", []):
        field = schema["properties"][key]
        if "default" in field:
            value = field["default"]
        elif field.get("enum"):
            value = field["enum"][0]
        elif field["type"] in ("integer", "number"):
            low, high = field.get("minimum", -math.inf), field.get("maximum", math.inf)
            if field["type"] == "integer":
                low = math.ceil(low) if math.isfinite(low) else low
                high = math.floor(high) if math.isfinite(high) else high
            if low > high:
                raise ProbeError("plugin tool schema has no synthetic sample")
            value = min(max(0, low), high)
        elif field["type"] == "string":
            length = field.get("minLength", 0)
            if length > 1024 * 1024:
                raise ProbeError("plugin synthetic argument exceeds tool budget")
            value = "x" * length
        elif field["type"] == "boolean":
            value = False
        else:
            raise ProbeError("unsupported plugin synthetic argument")
        result[key] = value
    return json.dumps(result, ensure_ascii=True, allow_nan=False)


async def cancel_pending(
    server: PluginServer, provider: SyntheticResponses, workspace: Path, tool: str, args: str
) -> None:
    server.hold = True
    server.called.clear()
    thread = (await server.thread(workspace))["thread"]["id"]
    server.completed[thread] = asyncio.Event()
    with provider.lock:
        provider.queue[:] = [[exec_call("plugin_cancel", f"text(await tools.{tool}({args}));")]]
    turn = await server.call(
        "turn/start", {"threadId": thread, "input": [{"type": "text", "text": "Synthetic cancel."}]}
    )
    await asyncio.wait_for(server.called.wait(), 15)
    await server.call("turn/interrupt", {"threadId": thread, "turnId": turn["turn"]["id"]})
    await asyncio.wait_for(server.completed[thread].wait(), 15)
    if not any(
        m.get("method") == "turn/completed"
        and m.get("params", {}).get("turn", {}).get("status") == "interrupted"
        for m in server.events
    ):
        raise ProbeError("plugin cancellation was not observed")


async def measure(command: list[str], document: dict, base: Path) -> dict:
    check_catalog(document)
    for name in ("home", "codex", "workspace", "tmp"):
        (base / name).mkdir()
    home, workspace = base / "codex", base / "workspace"
    env = isolated_env(base / "home", home, base / "tmp")
    version, models = await read_runtime(command, env, workspace)
    if version not in policy.SUPPORTED_CLI_VERSIONS:
        raise ProbeError("unsupported plugin probe runtime")
    filename = policy.catalog_file_name(policy.policy_fingerprint(document))
    model_path = base / filename
    model_path.write_text(json.dumps(policy.bridge_catalog(models)))
    params = chat_thread_params(document)
    front_refusals(params)
    names = {t["name"] for t in document["tools"]}
    provider = SyntheticResponses()
    try:
        (home / "config.toml").write_text(
            probe_config(policy.bridge_config(str(model_path)), provider.port, True)
        )
        async with PluginServer(command, workspace, env, base / "app.log", params) as server:
            server.controls(names)
            if policy.bridge_problem(await server.call("config/read", {}), document):
                raise ProbeError("plugin capability fingerprint mismatch")
            name = sorted(names)[0] if names else "health_archive"
            args = (
                sample_arguments(
                    next(t["inputSchema"] for t in document["tools"] if t["name"] == name)
                )
                if names
                else '{"action":"inventory"}'
            )
            _, requests = await server.turn(
                provider,
                workspace,
                [exec_call("plugin_positive", f"text(await tools.{name}({args}));")],
                0,
            )
            if not requests:
                raise ProbeError("plugin tool surface not observed")
            top, nested = catalog(requests[0])
            if (
                top - policy.ALLOWED_TOOLS
                or nested - (policy.ALLOWED_NESTED_TOOLS | names)
                or not (policy.REQUIRED_NESTED_TOOLS | names) <= nested
            ):
                raise ProbeError("unexpected plugin capability surface")
            outputs = call_outputs(requests, "plugin_positive")
            marker = "synthetic_plugin_receipt" if names else HEALTH_MARKER
            if (names and server.delivered != 1) or not any(
                marker in output_text(v) for v in outputs
            ):
                raise ProbeError("plugin receipt not delivered")
            if names:
                await cancel_pending(server, provider, workspace, name, args)
                if server.delivered != 1:
                    raise ProbeError("cancelled plugin result delivered")
        return {
            "passed": True,
            "catalog_sha256": catalog_digest(document),
            "cli_version": version,
            "cli_sha256": sha256_file(Path(command[0])),
            "platform": platform.system(),
            "machine": platform.machine(),
            "positive": bool(outputs),
            "cancelled": bool(names),
            "stale_refused": True,
            "extra_refused": True,
        }
    finally:
        provider.close()


def attest_plugins(command: list[str], document: dict) -> dict:
    try:
        with tempfile.TemporaryDirectory(prefix="healthos-plugin-bridge-") as tmp:
            return asyncio.run(asyncio.wait_for(measure(command, document, Path(tmp)), 90))
    except ProbeError:
        raise
    except Exception:
        raise ProbeError("plugin runtime measurement failed") from None
