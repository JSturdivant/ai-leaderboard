"""Model Context Protocol server: lets an agent (or the model behind it) fetch the latest alias config as tools/resources.

Transport-agnostic JSON-RPC 2.0. The web server mounts it at POST /mcp (Streamable HTTP, JSON responses, stateless,
authenticated with a workspace API key); web/downloads/modelfit_mcp.py bridges stdio clients to that endpoint.

The data comes from a backend object with two methods, so this module never touches the database itself:
  backend.config(only=None)        -> alias config dict (see aliasconfig.build); KeyError for unknown aliases
  backend.resolve(alias, needs)    -> one alias's live route (see router.resolve)
Any exception a backend raises becomes a tool error the model can read, not a protocol error.
"""

import json

from . import aliasconfig

VERSION = "1.0.0"

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "modelfit", "title": "League of Models aliases", "version": VERSION}
INSTRUCTIONS = (
    "League of Models keeps each model alias (a named slot such as 'Coding' or 'Cheap') pointed at the best model for it as "
    "prices and benchmarks change. Before choosing a model id for a task, call list_aliases or get_alias_model and use "
    "the returned `model` (an OpenRouter-style vendor/model id); on errors fall back down `fallbacks` in order. Use "
    "get_alias_config to download the whole config (JSON or dotenv) and refresh it after ttl_seconds.")

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR = -32700, -32600, -32601, -32602, -32603

_ALIASES = {"type": "array", "items": {"type": "string"}, "description": "Only these aliases (any case). Omit for all."}
TOOLS = [
    {
        "name": "list_aliases",
        "title": "List model aliases",
        "description": "Every alias in the workspace and the model id it routes to right now, with fallbacks. "
                       "Cheapest way to answer 'which model should I use for X?'.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "get_alias_model",
        "title": "Resolve one alias",
        "description": "The model an alias routes to now, narrowed to what your request needs: set tools=true if you "
                       "will send tool calls and context to the prompt size in tokens. Returns the model, why it was "
                       "chosen, its price and capabilities, and ordered fallbacks.",
        "inputSchema": {"type": "object", "required": ["alias"], "additionalProperties": False, "properties": {
            "alias": {"type": "string", "description": "Alias name, e.g. 'Coding' (any case)."},
            "tools": {"type": "boolean", "description": "The request uses tool/function calling."},
            "context": {"type": "integer", "minimum": 0, "description": "Approximate prompt + output size in tokens."},
        }},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "get_alias_config",
        "title": "Download the alias config",
        "description": "The latest alias config: for every alias its model, fallbacks, fit, cost per million tokens, "
                       "context window, tool support and requirements, plus version/etag and the gateway base URL. "
                       "format='env' returns a dotenv file (MODELFIT_ALIAS_<NAME>=vendor/model) ready to save.",
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
            "format": {"type": "string", "enum": list(aliasconfig.FORMATS), "default": "json"},
            "aliases": _ALIASES,
        }},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]
RESOURCES = [
    {"uri": "modelfit://aliases/config.json", "name": "alias-config.json", "title": "Alias config (JSON)",
     "mimeType": "application/json", "description": "Every alias with its current model, fallbacks, cost and capabilities."},
    {"uri": "modelfit://aliases/config.env", "name": "alias-config.env", "title": "Alias config (dotenv)",
     "mimeType": "text/plain", "description": "MODELFIT_ALIAS_<NAME>=vendor/model lines, one alias per pair."},
]


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def _text(obj):
    return obj if isinstance(obj, str) else json.dumps(obj, indent=2)


def _ok(result, structured=None):
    out = {"content": [{"type": "text", "text": _text(result)}], "isError": False}
    if structured is not None:
        out["structuredContent"] = structured
    return out


def _tool_error(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _check_args(tool, args):
    if not isinstance(args, dict):
        raise RpcError(INVALID_PARAMS, "arguments must be an object")
    schema = tool["inputSchema"]
    props = schema["properties"]
    for k in schema.get("required", []):
        if k not in args:
            raise RpcError(INVALID_PARAMS, f"missing required argument {k!r}")
    for k, v in args.items():
        if k not in props:
            raise RpcError(INVALID_PARAMS, f"unknown argument {k!r}")
        t = props[k].get("type")
        ok = {"string": isinstance(v, str), "boolean": isinstance(v, bool),
              "integer": isinstance(v, int) and not isinstance(v, bool) and v >= 0,
              "array": isinstance(v, list) and all(isinstance(x, str) for x in v)}.get(t, True)
        if not ok or ("enum" in props[k] and v not in props[k]["enum"]):
            raise RpcError(INVALID_PARAMS, f"bad value for {k!r}")


def call_tool(name, args, backend):
    tool = next((t for t in TOOLS if t["name"] == name), None)
    if tool is None:
        raise RpcError(INVALID_PARAMS, f"unknown tool {name!r}")
    _check_args(tool, args or {})
    args = args or {}
    try:
        if name == "list_aliases":
            cfg = backend.config()
            rows = {a: {"model": e["model"], "fallbacks": e["fallbacks"], "fit": e["fit"], "mode": e["mode"]}
                    for a, e in cfg["aliases"].items()}
            out = {"aliases": rows, "version": cfg["version"], "generated_at": cfg["generated_at"], "ttl_seconds": cfg["ttl_seconds"]}
            return _ok(out, out)
        if name == "get_alias_model":
            needs = {k: args[k] for k in ("tools", "context") if args.get(k)}
            r = backend.resolve(args["alias"], needs)
            out = {"alias": r["alias"], "model": r["model"], "reason": r["reason"], "mode": r["mode"], "fit": r["fit"],
                   "details": r["details"], "fallbacks": [f["model"] for f in r["fallbacks"]],
                   "version": r["version"], "ttl_seconds": r["ttl_seconds"]}
            return _ok(out, out)
        cfg = backend.config(args.get("aliases") or None)
        fmt = args.get("format") or "json"
        if fmt == "env":
            return _ok(aliasconfig.to_env(cfg))
        return _ok(cfg, cfg)
    except RpcError:
        raise
    except Exception as e:  # noqa: BLE001 - surfaced to the model as a tool error it can act on
        return _tool_error(str(e).strip("'\"") or e.__class__.__name__)


def read_resource(uri, backend):
    res = next((r for r in RESOURCES if r["uri"] == uri), None)
    if res is None:
        raise RpcError(INVALID_PARAMS, f"unknown resource {uri!r}")
    cfg = backend.config()
    text = aliasconfig.to_env(cfg) if uri.endswith(".env") else json.dumps(cfg, indent=2)
    return {"contents": [{"uri": uri, "mimeType": res["mimeType"], "text": text}]}


def _dispatch(method, params, backend):
    if method == "initialize":
        asked = (params or {}).get("protocolVersion")
        return {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False, "subscribe": False}},
                "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return call_tool((params or {}).get("name"), (params or {}).get("arguments"), backend)
    if method == "resources/list":
        return {"resources": RESOURCES}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        return read_resource((params or {}).get("uri"), backend)
    if method == "prompts/list":
        return {"prompts": []}
    raise RpcError(METHOD_NOT_FOUND, f"method not found: {method}")


def handle_one(msg, backend):
    """One JSON-RPC message -> response dict, or None for notifications and responses."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": INVALID_REQUEST, "message": "invalid JSON-RPC 2.0 message"}}
    if "method" not in msg:  # a response to something we never sent
        return None
    mid, is_note = msg.get("id"), "id" not in msg
    params = msg.get("params")
    try:
        if params is not None and not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "params must be an object")
        if is_note:
            return None  # notifications/initialized, notifications/cancelled, ...: nothing to do, nothing to say
        return {"jsonrpc": "2.0", "id": mid, "result": _dispatch(msg["method"], params, backend)}
    except RpcError as e:
        return None if is_note else {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": str(e)}}
    except Exception:  # noqa: BLE001
        return None if is_note else {"jsonrpc": "2.0", "id": mid, "error": {"code": INTERNAL_ERROR, "message": "internal error"}}


def handle(raw, backend):
    """Raw request body (bytes/str) -> response object (dict or list), or None when nothing needs answering."""
    try:
        msg = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": PARSE_ERROR, "message": "parse error"}}
    if isinstance(msg, list):  # batches (protocol 2025-03-26)
        if not msg:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": INVALID_REQUEST, "message": "empty batch"}}
        out = [r for r in (handle_one(m, backend) for m in msg) if r is not None]
        return out or None
    return handle_one(msg, backend)
