#!/bin/sh
# Stream the committed inputs needed to build Clea. Workspace rules and state live outside these paths.
set -eu
exec git -C "$1" archive --format=tar "$2" -- ap bin/ap-dtest desktop guard/ap_guard.py guard/ap_confirm.swift guard/build.sh \
    prompts/engine prompts/style.default ui pyproject.toml LICENSE NOTICE
