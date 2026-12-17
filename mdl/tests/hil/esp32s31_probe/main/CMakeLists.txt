idf_component_register(
    SRCS "app_main.c" "workload.c"
    INCLUDE_DIRS "."
    PRIV_REQUIRES esp_timer esp_psram esp_driver_i2c esp_driver_gptimer esp_driver_gpio spi_flash
)
