#!/bin/bash
# macOS: double-click to connect to Paper Translator on the server and open the reader.
# (Linux: run it from a terminal, or point a desktop launcher at it.)
# First time: copy config.example.json to config.json next to this file and fill it in (see DEPLOY.md).
cd "$(dirname "$0")" || exit 1
exec python3 connect.py "$@"
