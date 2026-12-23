#! /usr/bin/env bash
# SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC
# SPDX-License-Identifier: Apache-2.0

# Builds whisper for both development and public environments
# Internal dev environment uses internal submodule, public repo uses clone.

script_dir=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )
container_run=$script_dir/container-run
make_cmd="make -j 20 BOOST_LIB_DIR=/usr/lib64/ BOOST_INC=/usr/include/boost/ STATIC_LINK=0 SOFT_FLOAT=1"
# whisper needs C++20 library support (e.g. std::views::split) not in the default GCC 11
gcc_enable=/opt/rh/gcc-toolset-12/enable
build_cmd=(bash -c "[ ! -f $gcc_enable ] || source $gcc_enable; $make_cmd")

whisper_remote="https://github.com/tenstorrent/whisper.git"
whisper_sha="1aedcca9f6b8e89a5a4ba71fb2059592d2b28747"

set -e
set -o pipefail

# Check if whisper submodule exists (development environment)
if [ -d "whisper" ]; then
    echo "Found whisper submodule, building in development mode"
    cd whisper
    rm -rf build-Linux || echo "build-Linux not found"
    rm -f whisper || echo "whisper not found"
    make clean

    if ! [ -x "$(command -v singularity)" ] || [ "$NO_SINGULARITY" ]; then
        echo "Building whisper directly"
        "${build_cmd[@]}"
    else
        echo "Building whisper in container"
        $container_run "${build_cmd[@]}"
    fi

    mv build-Linux/whisper whisper || echo "whisper not found in build-Linux"

else
    echo "No whisper submodule found, cloning from remote"

    # Determine target directory based on environment
    if [ "$NO_SINGULARITY" ]; then
        # Public/CI environment - use $HOME/whisper or current directory
        whisper_dir="${HOME}/whisper"
        mkdir -p "$whisper_dir"
    else
        # Container environment - use /usr/local/whisper
        whisper_dir="/usr/local/whisper"
        mkdir -p "$whisper_dir"
    fi

    echo "Building Whisper in $whisper_dir"
    pushd "$whisper_dir"

    # Clean any existing state
    rm -rf .git build-Linux whisper || true

    # Clone and build
    git init &&
    git remote add origin "$whisper_remote" &&
    git fetch --depth 1 origin "$whisper_sha" &&
    git checkout FETCH_HEAD

    "${build_cmd[@]}"
    mv build-Linux/whisper whisper

    cp whisper /usr/bin/whisper
    echo "Installing whisper in /usr/bin/whisper"

    # remove repository after installing
    rm -rf "$whisper_dir"
    popd
fi

echo "Whisper build completed"