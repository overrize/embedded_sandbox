cmake_minimum_required(VERSION 3.16)
# Minimal ESP32-S31 MDL Microkernel Host (K0+)
# Intentionally excludes managed_components (zero LVGL / LCD / SpringBoard / device drivers).
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(esp32s31_kernel)
