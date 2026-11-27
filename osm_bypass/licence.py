# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 the Bypass authors
"""The data's licence: OpenStreetMap data is © OpenStreetMap contributors, under the ODbL.

Bypass puts the notice wherever people meet the data: in every answer (Overpass's `osm3s` note), before every
download, and in a DATA-LICENCE.txt
next to the libraries, since GOL files have no field for it and may be passed on (ODbL 4.2: notices go
"where users would likely look", such as a readme).
"""

from __future__ import annotations

import os

COPYRIGHT_URL = "https://www.openstreetmap.org/copyright"
SOURCE_URL = "https://github.com/osmuser63783/bypass-py"   # Bypass's source (AGPL-3.0 section 13: change it in a changed copy)
ISSUES_URL = SOURCE_URL + "/issues"
ODBL_URL = "https://opendatacommons.org/licenses/odbl/1-0/"
# One sentence for the places a person reads before or while using the data (download prompts).
NOTICE = ("The data is © OpenStreetMap contributors, under the ODbL: credit OpenStreetMap wherever you use or "
          f"share it ({COPYRIGHT_URL}).")

DATA_LICENCE_FILE = "DATA-LICENCE.txt"
DATA_LICENCE_TEXT = f"""\
OpenStreetMap data, © OpenStreetMap contributors
Licence: Open Database License (ODbL) 1.0, {ODBL_URL}
Credits and details: {COPYRIGHT_URL}

The .gol files in this folder are OpenStreetMap data, loaded by Bypass from
- Geofabrik's extracts (https://download.geofabrik.de), for regions, and
- Open Planet Data's planet files (https://openplanetdata.com), for areas and the planet.
Each library's <name>.gol.json names its source and the date of its data.

Credit OpenStreetMap wherever you use or share the data:
- Passing on a library, an export or any other copy of the data: keep this notice with it.
  The copy is under the ODbL too.
- Maps, images, reports or text made from it: "© OpenStreetMap contributors", with a link to
  {COPYRIGHT_URL}, where people see the work, without a click.
- A dataset made from it (for example every shop in a town, or 100 or more features of a kind)
  stays under the ODbL, and whoever uses it must be offered the dataset, or how it was made.
Details: https://osmfoundation.org/wiki/Licence/Attribution_Guidelines

This is a summary, not legal advice: the licence text is what counts.
"""


def write_data_licence(folder: str) -> None:
    """Put DATA-LICENCE.txt into a data folder, or bring it up to date; leave it alone if it's current."""
    path = os.path.join(folder, DATA_LICENCE_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == DATA_LICENCE_TEXT:
                return
    except OSError:
        pass
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(DATA_LICENCE_TEXT)
    os.replace(tmp, path)
