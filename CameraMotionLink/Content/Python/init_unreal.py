# Copyright (c) 2026 TechStory Ltd
# MIT License, see the LICENSE file in the repository root

"""Runs when the editor starts: Unreal runs the init_unreal.py of every enabled plugin's Content/Python folder.

Registers the Camera Motion Link panel and starts the configured command and marker services.
Settings live in <Project>/Saved/LiveTracker/settings.json.
"""
import unreal

unreal.log("[LiveTracker] plugin initialised")
try:
    import livetracker_setup
    livetracker_setup.autostart()
except Exception as exc:  # whatever happens here must never get in the way of the editor starting
    unreal.log_error("[LiveTracker] could not start: %s" % exc)
