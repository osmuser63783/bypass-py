# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""Bringing a library up to date, the same from the CLI, the Python API and the page: an area from the planet
bundle is loaded again after a new release (checked once a day), anything else gets its diffs (regions)."""

from __future__ import annotations

import os

from osm_bypass.data import bundle_areas
from osm_bypass.data.library import gol_info, read_meta
from osm_bypass.data.regions import update_library


def updatable(path: str, gol_tool: str | None) -> bool:
    """Loaded from the bundle, or a GOL that `gol update` can bring up to date."""
    return read_meta(path).get("source") == bundle_areas.SOURCE or bool(gol_info(gol_tool, path).get("updatable"))


def update_one(path: str, gol_tool: str, client: str, force: bool = False, hourly: bool = False,
               minutely: bool = False, in_place: bool | None = None, show_progress: bool = False, ui=None,
               load_ui=None) -> str:
    """One library up to date; returns the result (regions.update_library's, or the reload's line). `client` names the
    caller in bundle requests (cli, python, server). `force`: check again even if checked within the last day (a
    bundle area) or hour (diffs). `in_place`: True, False (on a copy) or None (regions.update_mode chooses). `ui`:
    the server's hooks for diffs (regions.UpdateUI), `load_ui` for a reload (bundle_areas.LoadUI)."""
    if read_meta(path).get("source") == bundle_areas.SOURCE:
        if not (force or bundle_areas.refresh_due(path)):
            return f"{os.path.basename(path)[:-4]}: checked within the last day (Open Planet Data releases daily)."
        return bundle_areas.refresh(path, gol_tool, client, ui=load_ui)
    return update_library(path, gol_tool, force, hourly=hourly, minutely=minutely, show_progress=show_progress,
                          in_place=in_place, ui=ui)
