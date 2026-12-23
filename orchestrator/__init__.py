"""Orchestrator layer for Hippo: background jobs, tool registry and tool calls.

The modules here are transport free. The voice server calls them in process,
and the checks in ``scripts/`` can call them without audio devices.
"""
