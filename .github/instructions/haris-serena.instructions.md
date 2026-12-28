---
description: "Use when tracing code impact or symbol flow in Haris AI. Configures Serena MCP usage expectations and fallback behavior. Triggers: trace, dependency map, symbol usage, impact analysis, pre-edit scan."
applyTo: "frontend/**"
---

# Haris AI Serena instructions

## Server contract

This repo expects Serena MCP server id `haris-serena` configured in `.vscode/mcp.json`.

## Trace policy

1. Use Serena MCP tools first for symbol references and call graph tracing.
2. If Serena tools are unavailable, use built-in `usages`, semantic search, and text search.
3. Report fallback usage explicitly in trace output.

## Minimum trace report content

- entrypoint(s)
- target symbols
- direct edit set
- indirect risk set
- out-of-scope files
- verification matrix
