#!/usr/bin/env python3
"""Modelfit MCP server for stdio clients (Claude Desktop, Claude Code, Cursor, any MCP host).

Gives the model three read-only tools (list_aliases, get_alias_model, get_alias_config) and two resources with
your workspace's latest model-alias config. It is a thin bridge: every JSON-RPC message from the client is
forwarded to the hosted MCP endpoint (POST {MODELFIT_URL}/mcp) with your API key, and the answer written back.

Python 3.9+, standard library only. Configure with environment variables:

  MODELFIT_API_KEY   your workspace key (mf_live_...), from Settings -> API keys   (not needed self-hosted)
  MODELFIT_URL       https://modelfit.ai by default; e.g. http://localhost:8787 for a self-hosted instance

Example (Claude Code):
  claude mcp add modelfit -e MODELFIT_API_KEY=mf_live_... -- python3 /path/to/modelfit_mcp.py

Clients that speak Streamable HTTP can skip this file and connect to {MODELFIT_URL}/mcp directly with the header
'Authorization: Bearer mf_live_...'.
"""

import json
import os
import sys
import urllib.error
import urllib.request

TIMEOUT = 30


def endpoint():
    base = (os.environ.get("MODELFIT_URL") or "https://modelfit.ai").rstrip("/")
    return base if base.endswith("/mcp") else base + "/mcp"


def rpc_error(mid, message, code=-32603):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def forward(line, url, key):
    """One raw JSON-RPC line -> a response object, or None when the server has nothing to say."""
    try:
        msg = json.loads(line)
    except ValueError:
        return rpc_error(None, "parse error", -32700)
    ids = [m.get("id") for m in (msg if isinstance(msg, list) else [msg]) if isinstance(m, dict) and "method" in m and "id" in m]
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "User-Agent": "modelfit-mcp-bridge/1.0"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=line.encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            body = resp.read()
            if resp.status == 202 or not body.strip():
                return None
            return json.loads(body)
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read()).get("error") or e.reason
        except ValueError:
            detail = e.reason
        hint = " (set MODELFIT_API_KEY to a key from Settings -> API keys)" if e.code == 401 else ""
        why = f"League of Models returned {e.code}: {detail}{hint}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        why = f"could not reach {url}: {getattr(e, 'reason', e)}"
    if not ids:
        print(f"modelfit-mcp: {why}", file=sys.stderr)
        return None
    errs = [rpc_error(i, why) for i in ids]
    return errs if isinstance(msg, list) else errs[0]


def main():
    url, key = endpoint(), (os.environ.get("MODELFIT_API_KEY") or "").strip()
    if not key:
        print("modelfit-mcp: MODELFIT_API_KEY is not set; only a self-hosted instance will answer", file=sys.stderr)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        out = forward(line, url, key)
        if out is not None:
            sys.stdout.write(json.dumps(out, separators=(",", ":")) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
