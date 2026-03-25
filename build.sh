#!/bin/bash
# Clean and rebuild WorkPulse Agent
set -e
cd "$(dirname "$0")"

echo "Cleaning previous build..."
rm -rf build dist
rm -f WorkPulse.log

echo "Building agent..."
pyinstaller WorkPulseAgent.spec

echo "Done! Executable: dist/WorkPulseAgent"
