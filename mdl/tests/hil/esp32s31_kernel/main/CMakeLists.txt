get_filename_component(MDL_ROOT "${CMAKE_CURRENT_LIST_DIR}/../../../.." ABSOLUTE)

idf_component_register(
    SRCS
        "app_main.c"
        "mdl_app_id.c"
        "mdl_kernel_rt.c"
        "mdl_k1_lifecycle.c"
        "mdl_k1_trap.c"
        "mdl_service.c"
        "mdl_rpc_pool.c"
        "mdl_wq_lifecycle.c"
        "mdl_reclaim_mgr.c"
        "mdl_irq_router.c"
        "mdl_irq_timer.c"
        "mdl_irq_esp.c"
        "mdl_bus_tx.c"
        "mdl_bus_esp.c"
        "mdl_persist_esp.c"
        "${MDL_ROOT}/core/crc32.c"
        "${MDL_ROOT}/arch/rv32/reloc_rv32.c"
        "${MDL_ROOT}/arch/rv32/arch_rv32.c"
    INCLUDE_DIRS
        "."
        "${MDL_ROOT}/core"
        "${MDL_ROOT}/host"
        "${MDL_ROOT}/spec"
        "${MDL_ROOT}/transport"
    PRIV_REQUIRES
        esp_timer
        esp_psram
        esp_partition
        esp_app_format
        esp_driver_uart
        esp_driver_gptimer
        esp_driver_gpio
        esp_driver_i2c
        esp_driver_rmt
        spi_flash
        esp_mm
)

# K1: intercept synchronous CPU exceptions from module worker tasks without resetting host
target_link_libraries(${COMPONENT_LIB} INTERFACE "-Wl,--wrap=xt_unhandled_exception")
