#!/bin/sh
# Builds the native ScribeIQ recorder helper using the Xcode command line tools.
# Arguments: none. Run from any directory.
# Creates recorder/bin if needed and writes or replaces its scribe-recorder executable.
# The link step embeds Info.plist so macOS has the helper identity and permission text.
set -e
cd "$(dirname "$0")"
mkdir -p bin
swiftc -O ScribeRecorder.swift -o bin/scribe-recorder \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker Info.plist
echo "Built $(pwd)/bin/scribe-recorder"
