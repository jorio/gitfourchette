#!/usr/bin/env python3

import json
import re
from datetime import datetime, UTC
from pathlib import Path


def parseChangelog():
    lines = Path("CHANGELOG.md").read_text().splitlines()

    bound1 = next(i for i, v in enumerate(lines) if v.startswith("## "))
    bound2 = next(i for i, v in enumerate(lines) if v.startswith("## ") and i > bound1)

    versionLine = lines[bound1]
    notes = "\n".join(lines[bound1+1:bound2]).strip()

    versionMatch = re.match(r"^## (\d+(?:\.\d+)+) \((20\d\d-\d\d-\d\d)\)", versionLine)
    version, versionDate = versionMatch.groups()

    # Make sure changelog date is close enough to now
    d1 = datetime.now(UTC)
    d2 = datetime.strptime(versionDate, "%Y-%m-%d").replace(tzinfo=UTC)
    d2 = d2.replace(tzinfo=UTC, hour=12)  # assume changelog time is UTC noon
    hourDiff = abs(d1 - d2).total_seconds() / 3600
    if hourDiff >= 24+12:
        notes = f"# !!!!WARNING!!!! {round(hourDiff)}-hour diff to changelog date: {versionDate}\n\n" + notes

    return version, int(d2.timestamp()), notes


def main():
    version, timestamp, notes = parseChangelog()

    updatePayload = {
        "version": version,
        "date": timestamp,
        "link": "https://github.com/jorio/gitfourchette/releases/latest",
    }

    print(f"update_payload={json.dumps(updatePayload)}")
    print(f"release_tag=v{version}")
    print(f"release_notes<<RELEASE_NOTES_EOF\n{notes}\nRELEASE_NOTES_EOF")


if __name__ == '__main__':
    main()
