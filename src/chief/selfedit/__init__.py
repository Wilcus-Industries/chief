"""Self-edit: the agent changes its own config, prompts, and source.

Only through the guarded pipeline (done-check → commit → restart →
healthcheck → rollback on a failed boot).
"""
