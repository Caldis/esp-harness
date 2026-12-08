# esp-harness-nvs — versioned CAS NVS blob storage helper.

idf_component_register(
    SRCS
        "src/nvs_store.c"
    INCLUDE_DIRS
        "include"
    REQUIRES
        nvs_flash
)
