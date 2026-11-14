"""OpenTelemetry W3C TraceContext emitter & Slainte-Scan-MCP (:8081) bridge.

Connects flagship agents to the live FastMCP server over SSE JSON-RPC when
reachable (discovering exposed tools via `tools/list`), and falls back cleanly
to the exact registered callables in `slainte-scan-mcp/src/mcp_server.py`
(`MCP_TOOL_REGISTRY`) for newly added tools or offline/high-speed eval runs.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urljoin, urlparse

import requests

DEFAULT_MCP_SSE_URL = os.environ.get("MCP_SSE_URL") or os.environ.get("MCP_SERVER_URL") or "http://127.0.0.1:8081/sse"

_CACHED_REGISTRY: Optional[Dict[str, Callable[..., Any]]] = None


def load_local_mcp_registry() -> Dict[str, Callable[..., Any]]:
    """Load the in-process FastMCP tool registry from slainte-scan-mcp/src."""
    global _CACHED_REGISTRY
    if _CACHED_REGISTRY is not None:
        return _CACHED_REGISTRY

    repo_root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
    mcp_src = os.path.join(repo_root, "slainte-scan-mcp", "src")
    mcp_server_path = os.path.join(mcp_src, "mcp_server.py")
    if os.path.isdir(mcp_src) and mcp_src not in sys.path:
        sys.path.insert(0, mcp_src)

    if os.path.isfile(mcp_server_path):
        try:
            import types
            pkg_name = "slainte_mcp_src"
            if pkg_name not in sys.modules:
                pkg = types.ModuleType(pkg_name)
                pkg.__path__ = [mcp_src]
                sys.modules[pkg_name] = pkg
            mod_name = f"{pkg_name}.mcp_server"
            mod = sys.modules.get(mod_name)
            if mod is None:
                spec = importlib.util.spec_from_file_location(mod_name, mcp_server_path)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[mod_name] = mod
                    spec.loader.exec_module(mod)
            registry = getattr(mod, "MCP_TOOL_REGISTRY", {}) if mod else {}
            if isinstance(registry, dict) and registry:
                _CACHED_REGISTRY = registry
                return _CACHED_REGISTRY
        except Exception:
            pass

    try:
        coding_mod = importlib.import_module("coding_and_security")
        _CACHED_REGISTRY = {
            "verify_rfc1918_sandbox_target": coding_mod.verify_rfc1918_sandbox_target,
            "prune_fhir_capability_compartments": coding_mod.prune_fhir_capability_compartments,
            "audit_patient_coding_comorbidities": coding_mod.audit_patient_coding_comorbidities,
            "verify_coding_evidence_citation": coding_mod.verify_coding_evidence_citation,
        }
        return _CACHED_REGISTRY
    except Exception:
        return {}


def _summarize_payload(obj: Any, max_len: int = 160) -> str:
    try:
        raw = json.dumps(obj, default=str) if not isinstance(obj, str) else obj
    except Exception:
        raw = str(obj)
    return raw if len(raw) <= max_len else raw[: max_len - 3] + "..."


def _derive_verdict(result: Any) -> str:
    if not isinstance(result, dict):
        return "PASS"
    if isinstance(result.get("verdict"), str):
        return str(result["verdict"])
    if (
        result.get("allowed") is False
        or result.get("approved") is False
        or result.get("valid") is False
        or result.get("is_valid") is False
    ):
        return "GUARDRAIL_BLOCKED"
    if result.get("status") in {"BLOCKED", "CONTRAINDICATION", "CRITICAL"}:
        return "WARN"
    return "PASS"


class _SseJsonRpcClient:
    """Minimal FastMCP SSE + JSON-RPC 2.0 session client for one trace lifecycle."""

    def __init__(self, sse_url: str, connect_timeout: float = 0.45, read_timeout: float = 2.0) -> None:
        self.sse_url = sse_url
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self._session: Optional[requests.Session] = None
        self._stream_resp: Optional[requests.Response] = None
        self._line_iter = None
        self._post_url: Optional[str] = None
        self._next_id = 1
        self.remote_tools: set[str] = set()
        self.connected = False

    def connect(self) -> bool:
        try:
            sess = requests.Session()
            resp = sess.get(
                self.sse_url,
                stream=True,
                headers={"Accept": "text/event-stream"},
                timeout=(self.connect_timeout, self.read_timeout),
            )
            if resp.status_code != 200:
                resp.close()
                sess.close()
                return False
            self._session = sess
            self._stream_resp = resp
            self._line_iter = resp.iter_lines(decode_unicode=True)

            endpoint_path = self._read_endpoint_event()
            if not endpoint_path:
                self.close()
                return False

            self._post_url = urljoin(self.sse_url, endpoint_path)
            init_res = self._rpc(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "slainte-agent-otel-bridge", "version": "1.0.0"},
                },
            )
            if init_res is None:
                self.close()
                return False

            self._notify("notifications/initialized")
            list_res = self._rpc("tools/list", {})
            tools_list = (list_res or {}).get("tools") or []
            self.remote_tools = {str(t.get("name")) for t in tools_list if isinstance(t, dict) and t.get("name")}
            self.connected = True
            return True
        except Exception:
            self.close()
            return False

    def _read_sse_event(self) -> Optional[tuple[str, str]]:
        if self._line_iter is None:
            return None
        event_name = "message"
        data_lines: List[str] = []
        for raw_line in self._line_iter:
            line = raw_line if isinstance(raw_line, str) else raw_line.decode("utf-8", errors="ignore")
            if line == "":
                if data_lines:
                    return event_name, "\n".join(data_lines)
                event_name = "message"
                continue
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        return None

    def _read_endpoint_event(self) -> Optional[str]:
        for _ in range(12):
            ev = self._read_sse_event()
            if ev is None:
                return None
            ev_name, data = ev
            if ev_name == "endpoint" and data:
                return data
        return None

    def _notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        if not self._session or not self._post_url:
            return
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self._session.post(self._post_url, json=payload, timeout=(self.connect_timeout, self.read_timeout))
        except Exception:
            pass

    def _rpc(self, method: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self._session or not self._post_url:
            return None
        req_id = self._next_id
        self._next_id += 1
        resp = self._session.post(
            self._post_url,
            json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params},
            timeout=(self.connect_timeout, self.read_timeout),
        )
        if resp.status_code not in (200, 202):
            return None
        for _ in range(20):
            ev = self._read_sse_event()
            if ev is None:
                return None
            ev_name, data = ev
            if ev_name != "message":
                continue
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == req_id:
                if "error" in msg:
                    return None
                return msg.get("result")
        return None

    def call_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Optional[Any]:
        if not self.connected or tool_name not in self.remote_tools:
            return None
        res = self._rpc("tools/call", {"name": tool_name, "arguments": arguments})
        if not isinstance(res, dict) or res.get("isError"):
            return None
        if "structuredContent" in res and isinstance(res["structuredContent"], dict):
            return res["structuredContent"]
        for item in res.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                text = str(item.get("text") or "").strip()
                if text:
                    try:
                        return json.loads(text)
                    except ValueError:
                        return {"raw_text": text}
        return res

    def close(self) -> None:
        self.connected = False
        if self._stream_resp is not None:
            try:
                self._stream_resp.close()
            except Exception:
                pass
            self._stream_resp = None
        if self._session is not None:
            try:
                self._session.close()
            except Exception:
                pass
            self._session = None


class SlainteMcpBridge:
    """Collects W3C TraceContext spans across live MCP SSE calls and agent guardrails."""

    def __init__(
        self,
        agent_id: str,
        agent_name: Optional[str] = None,
        sse_url: str = DEFAULT_MCP_SSE_URL,
        use_live_sse: bool = True,
        operation_name: Optional[str] = None,
    ) -> None:
        self.agent_id = agent_id
        self.agent_name = agent_name or agent_id
        self.sse_url = sse_url
        self.use_live_sse = use_live_sse
        self.operation_name = operation_name or f"agent.{agent_id}.execute"

        self.trace_id = uuid.uuid4().hex
        self.root_span_id = uuid.uuid4().hex[:16]
        self.traceparent = f"00-{self.trace_id}-{self.root_span_id}-01"
        self.started_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        self._trace_t0_ns = time.time_ns()
        self._trace_perf_t0 = time.perf_counter()

        self.spans: List[Dict[str, Any]] = []
        self._sse_client: Optional[_SseJsonRpcClient] = None
        self._sse_attempted = False
        self._transport_label = "fastmcp-inproc (slainte-scan-mcp)"
        self._remote_tools: set[str] = set()

    def __enter__(self) -> "SlainteMcpBridge":
        if self.use_live_sse:
            self._ensure_sse_session()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        if self._sse_client is not None:
            self._sse_client.close()
            self._sse_client = None

    def _ensure_sse_session(self) -> None:
        if self._sse_attempted:
            return
        self._sse_attempted = True
        client = _SseJsonRpcClient(self.sse_url)
        if client.connect():
            self._sse_client = client
            self._remote_tools = set(client.remote_tools)
            parsed = urlparse(self.sse_url)
            self._transport_label = f"sse://{parsed.netloc}{parsed.path}"

    def call_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        span_name: Optional[str] = None,
        guardrail_policy: Optional[str] = None,
        extra_attributes: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute an MCP tool over live SSE or FastMCP in-process registry, wrapped in an OTel span."""
        if self.use_live_sse and not self._sse_attempted:
            self._ensure_sse_session()

        span_id = uuid.uuid4().hex[:16]
        start_ns = time.time_ns()
        t0 = time.perf_counter()

        transport_used = "fastmcp-inproc (slainte-scan-mcp)"
        result: Any = None
        error_msg: Optional[str] = None

        if self.use_live_sse and self._sse_client and tool_name in self._remote_tools:
            parsed = urlparse(self.sse_url)
            remote_res = self._sse_client.call_tool(tool_name, arguments)
            if remote_res is not None:
                result = remote_res
                transport_used = f"sse://{parsed.netloc}{parsed.path}"

        if result is None:
            registry = load_local_mcp_registry()
            fn = registry.get(tool_name)
            if fn is None:
                error_msg = f"Unknown MCP tool '{tool_name}'"
                result = {"error": error_msg, "verdict": "GUARDRAIL_BLOCKED"}
            else:
                try:
                    result = fn(**arguments)
                except Exception as exc:
                    error_msg = str(exc)
                    result = {"error": error_msg, "verdict": "GUARDRAIL_BLOCKED"}

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        end_ns = time.time_ns()
        verdict = _derive_verdict(result)

        attrs: Dict[str, Any] = {
            "mcp.tool.name": tool_name,
            "mcp.transport": transport_used,
            "mcp.args.preview": _summarize_payload(arguments, 140),
            "mcp.result.preview": _summarize_payload(result, 160),
            "slainte.verdict": verdict,
        }
        if guardrail_policy:
            attrs["guardrail.policy"] = guardrail_policy
        if error_msg:
            attrs["error.message"] = error_msg
        if extra_attributes:
            attrs.update(extra_attributes)

        span = {
            "span_id": span_id,
            "parent_span_id": self.root_span_id,
            "name": span_name or f"mcp.tool/{tool_name}",
            "kind": "MCP_TOOL_CALL",
            "tool_name": tool_name,
            "transport": transport_used,
            "verdict": verdict,
            "guardrail_intercepted": verdict == "GUARDRAIL_BLOCKED",
            "guardrail_policy": guardrail_policy or "",
            "start_offset_ms": round((start_ns - self._trace_t0_ns) / 1_000_000.0, 2),
            "duration_ms": elapsed_ms,
            "start_time_ns": start_ns,
            "end_time_ns": end_ns,
            "attributes": attrs,
        }
        self.spans.append(span)
        return {"result": result, "span": span, "verdict": verdict, "transport": transport_used}

    def record_span(
        self,
        name: str,
        kind: str = "AGENT_STEP",
        duration_ms: Optional[float] = None,
        verdict: str = "PASS",
        guardrail_policy: str = "",
        attributes: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Record an internal agent or HTTP guardrail execution span under the same W3C trace."""
        now_ns = time.time_ns()
        span = {
            "span_id": uuid.uuid4().hex[:16],
            "parent_span_id": self.root_span_id,
            "name": name,
            "kind": kind,
            "tool_name": name,
            "transport": "in-agent-runtime",
            "verdict": verdict,
            "guardrail_intercepted": verdict == "GUARDRAIL_BLOCKED",
            "guardrail_policy": guardrail_policy,
            "start_offset_ms": round((now_ns - self._trace_t0_ns) / 1_000_000.0, 2),
            "duration_ms": round(float(duration_ms or 0.0), 2),
            "start_time_ns": now_ns,
            "end_time_ns": now_ns + int(float(duration_ms or 0.0) * 1_000_000),
            "attributes": dict(attributes or {}),
        }
        self.spans.append(span)
        return span

    def finalize(self, persist: bool = True) -> Dict[str, Any]:
        """Build final OpenTelemetry W3C TraceContext payload and optionally persist it."""
        self.close()
        total_ms = round((time.perf_counter() - self._trace_perf_t0) * 1000.0, 2)
        sse_count = sum(1 for s in self.spans if str(s.get("transport", "")).startswith("sse://"))
        inproc_count = sum(1 for s in self.spans if "fastmcp-inproc" in str(s.get("transport", "")))
        guardrail_blocks = sum(1 for s in self.spans if s.get("guardrail_intercepted"))
        tool_calls = sum(1 for s in self.spans if s.get("kind") == "MCP_TOOL_CALL")

        payload = {
            "service_name": "slainte-agent-mesh",
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "operation_name": self.operation_name,
            "trace_id": self.trace_id,
            "root_span_id": self.root_span_id,
            "traceparent": self.traceparent,
            "recorded_at": self.started_utc,
            "total_duration_ms": total_ms,
            "mcp_server_url": self.sse_url,
            "mcp_sse_connected": bool(sse_count > 0 or self._remote_tools),
            "remote_tools_discovered": sorted(self._remote_tools),
            "summary_counts": {
                "total_spans": len(self.spans),
                "mcp_tool_calls": tool_calls,
                "sse_transport_calls": sse_count,
                "inproc_fallback_calls": inproc_count,
                "guardrail_interceptions": guardrail_blocks,
            },
            "spans": self.spans,
        }
        if persist:
            persist_otel_trace(payload)
        return payload


def _otel_store_path() -> str:
    report_dir = os.environ.get("REPORT_OUTPUT_DIR")
    if not report_dir:
        repo_root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
        report_dir = os.path.join(repo_root, "data", "audit_reports")
    os.makedirs(report_dir, exist_ok=True)
    return os.path.join(report_dir, "otel_mcp_traces.json")


def persist_otel_trace(trace_payload: Dict[str, Any]) -> None:
    """Persist latest OpenTelemetry MCP traces separately from auditor telemetry."""
    try:
        path = _otel_store_path()
        data: Dict[str, Any] = {"latest_by_agent": {}, "recent_traces": []}
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data = loaded

        latest = data.setdefault("latest_by_agent", {})
        latest[trace_payload["agent_id"]] = trace_payload

        recent = [trace_payload] + [
            t for t in (data.get("recent_traces") or [])
            if isinstance(t, dict) and t.get("trace_id") != trace_payload.get("trace_id")
        ]
        data["recent_traces"] = recent[:25]
        data["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        tmp_path = f"{path}.{os.getpid()}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        pass


def load_latest_otel_traces() -> Dict[str, Any]:
    """Read the persisted OpenTelemetry MCP trace store for dashboard and eval views."""
    try:
        path = _otel_store_path()
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"latest_by_agent": {}, "recent_traces": []}
