# Rebuilds tests/fixtures with real mkfs tools inside a throwaway Linux container.
# Needs Docker Desktop running. The container is privileged only so it can loop-mount the images.
$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$out = Join-Path (Split-Path -Parent (Split-Path -Parent $here)) "tests\fixtures"
New-Item -ItemType Directory -Force $out | Out-Null
docker run --rm --privileged `
    -v "${here}:/work:ro" -v "${out}:/out" `
    python:3.12-slim sh /work/make_fixtures.sh
