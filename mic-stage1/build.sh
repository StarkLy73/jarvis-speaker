#!/bin/sh
# Сборка этапа 1 без CMake: на колонке есть g++ и libasound.
set -eu
cd "$(CDPATH= cd -- "$(dirname "$0")" && pwd)"
mkdir -p build
g++ -std=c++17 -O2 -Wall -Wextra -Wpedantic -Wconversion -Wshadow \
    -Iinclude src/main.cpp -o build/stage1_capture -lasound -pthread -latomic
g++ -std=c++17 -O2 -Wall -Wextra -Wpedantic -Wconversion -Wshadow \
    -Iinclude src/aec_pipeline.cpp -o build/aec_pipeline -lasound -pthread -latomic
g++ -std=c++17 -O2 -Wall -Wextra -Wpedantic -Wconversion -Wshadow \
    -Iinclude src/spatial_beam.cpp -o build/spatial_beam -lasound -pthread -latomic
g++ -std=c++17 -O2 -Wall -Wextra -Wpedantic -Wconversion -Wshadow \
    -Iinclude src/steer_pipeline.cpp -o build/steer_pipeline -lasound -pthread -latomic
echo "built $(pwd)/build/stage1_capture $(pwd)/build/aec_pipeline $(pwd)/build/spatial_beam"
