#!/bin/bash
# build.sh in a Debian container, for a computer without the ARM toolchain (macOS, Windows/WSL):
#   uboot/docker-build.sh               -> uboot/out/u-boot-x6100-menu.bin
#   MODEL=x6200 uboot/docker-build.sh   -> uboot/out/u-boot-x6200-menu.bin
# Copy the result to x6100mb/data/ for the app to use it.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
MODEL=${MODEL:-x6100}
docker run --rm -e MODEL="$MODEL" -v "$HERE":/uboot -w /uboot debian:trixie bash -c '
    set -e
    apt-get update -qq
    apt-get install -y -qq gcc-arm-linux-gnueabihf bison flex swig python3-dev python3-setuptools \
        python3-pyelftools libssl-dev libgnutls28-dev device-tree-compiler bc git make binutils >/dev/null
    git config --global --add safe.directory "*"
    ./build.sh
    chown -R '"$(id -u):$(id -g)"' out work-*'
