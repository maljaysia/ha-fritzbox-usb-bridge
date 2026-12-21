#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Keeps the Extra Thread Border Routers app on the newest release of the official OpenThread Border
Router app, whose image it is built on. Used by .github/workflows/follow-otbr.yaml.

  follow_otbr.py check          newest release: prints new=VERSION if it is newer than the app's base,
                                and unreleased=true if the app's changelog has unreleased changes
                                (key=value lines, for $GITHUB_OUTPUT)
  follow_otbr.py bump VERSION   moves the app to that release: OTBR_VERSION in the Dockerfile, the
                                app's version (next patch) and its changelog; prints version=...

A release counts once its image is published: the image's version tags (x.y.z) are read from ghcr.io.
"""
import json
import os
import re
import sys
import urllib.request

IMAGE = "home-assistant/app-openthread-border-router"
APP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "extra_otbr")
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
BASE = re.compile(r"^ARG OTBR_VERSION=(\S+)$", re.M)
VERSION = re.compile(r'^version: "(\d+)\.(\d+)\.(\d+)"$', re.M)


def as_tuple(version):
    return tuple(int(x) for x in SEMVER.match(version).groups())


def newest(tags):
    """The highest x.y.z among the tags (the image also has tags for commits), or None."""
    versions = [t for t in tags if SEMVER.match(t)]
    return max(versions, key=as_tuple) if versions else None


def published_tags():
    with urllib.request.urlopen(f"https://ghcr.io/token?scope=repository:{IMAGE}:pull", timeout=30) as r:
        token = json.load(r)["token"]
    tags, url = [], f"https://ghcr.io/v2/{IMAGE}/tags/list?n=1000"
    while url:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            tags += json.load(r).get("tags") or []
            link = re.search(r'<([^>]+)>;\s*rel="next"', r.headers.get("Link") or "")
        url = None if not link else link.group(1) if "://" in link.group(1) else "https://ghcr.io" + link.group(1)
    return tags


def bump_dockerfile(text, base):
    return BASE.sub(f"ARG OTBR_VERSION={base}", text, count=1)


def bump_config(text):
    """(config.yaml with the next patch version, that version)."""
    m = VERSION.search(text)
    version = f"{m.group(1)}.{m.group(2)}.{int(m.group(3)) + 1}"
    return f'{text[:m.start()]}version: "{version}"{text[m.end():]}', version


def bump_changelog(text, version, base):
    """A section for version that names the new base. Unreleased changes, if any, go in it too."""
    line = f"- Built on the official OpenThread Border Router app {base}."
    head, _, rest = text.partition("\n## ")
    if rest.startswith("Unreleased\n"):
        section, more, older = rest[len("Unreleased\n"):].partition("\n## ")
        return f"{head}\n## {version}\n{section.rstrip()}\n{line}\n" + (f"\n## {older}" if more else "")
    return f"{head}\n## {version}\n\n{line}\n\n## {rest}"


def has_unreleased(changelog):
    return "\n## Unreleased\n" in changelog


def path(name):
    return os.path.join(APP, name)


def read(name):
    with open(path(name), encoding="utf-8") as f:
        return f.read()


def write(name, text):
    with open(path(name), "w", encoding="utf-8") as f:
        f.write(text)


def main(argv):
    if argv == ["check"]:
        current, new = BASE.search(read("Dockerfile")).group(1), newest(published_tags())
        print(f"base {current}, newest release {new}", file=sys.stderr)
        if new and as_tuple(new) > as_tuple(current):
            print(f"new={new}")
        if has_unreleased(read("CHANGELOG.md")):
            print("unreleased=true")
        return 0
    if len(argv) == 2 and argv[0] == "bump" and SEMVER.match(argv[1]):
        base = argv[1]
        config, version = bump_config(read("config.yaml"))
        write("Dockerfile", bump_dockerfile(read("Dockerfile"), base))
        write("config.yaml", config)
        write("CHANGELOG.md", bump_changelog(read("CHANGELOG.md"), version, base))
        print(f"version={version}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
