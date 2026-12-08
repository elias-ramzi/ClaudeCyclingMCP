"""Cuisine: a browser UI over the nutrition layer.

A second consumer of `nutrition.py` and `coach.py`, next to the MCP server. It is a
separate process with its own entry point (`claude-cycling-web`) and its own extra
(`pip install "claude-cycling-mcp[web]"`), so the MCP server itself keeps its rule
of no network and no credentials.
"""
