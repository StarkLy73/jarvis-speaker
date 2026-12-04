#!/bin/bash
set -e
cd /home/jarvis/mic-stage1
g++ -std=c++17 -O2 -Wall -Wextra -Wpedantic -Wconversion -Wshadow \
    -Iinclude src/steer_pipeline.cpp -o build/steer_pipeline -lasound -pthread -latomic
python3 -c 'import spidev'
echo BUILD_OK
