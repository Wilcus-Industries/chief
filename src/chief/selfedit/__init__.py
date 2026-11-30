"""Self-edit: the agent changes its own config, prompts, and source.

Only through the guarded pipeline (branch → done-check → restart →
healthcheck → rollback).
"""
