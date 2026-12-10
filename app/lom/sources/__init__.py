"""Data collectors. Each module exposes NAME, LABEL, URL and fetch(cfg, prev) -> JSON-able payload."""

from . import arena, artificialanalysis, benchlm, epoch, helm, hf_openllm, litellm, livebench, nous, openrouter, vellum

SOURCES = {m.NAME: m for m in (openrouter, nous, litellm, arena, epoch, artificialanalysis, livebench, hf_openllm,
                               benchlm, vellum, helm)}

# Name-matched benchmark sources: their raw payloads carry `records` joined to models in build.py
BENCHMARK_SOURCES = ("arena", "epoch", "aa", "livebench", "hf_openllm", "benchlm", "vellum", "helm")
