"""Semantic exit codes for esp-harness commands.

Agents rely on exit codes to branch logic. Stdout is for humans/JSON payload;
exit code is the authoritative success/failure signal.

Ranges:
    0       success
    1-4     generic / CLI misuse / mechanical gate block
    10-19   device / port / claim / plugin problems
    20-29   build / configuration problems
    30-39   flash problems
    40-49   monitor / serial-capture problems
    50-59   verify / cycle / regression problems
    60-69   upgrade / version compatibility problems
    100+    environment / installation problems
"""

# generic
OK = 0
GENERIC_ERROR = 1
CLI_MISUSE = 2
GIT_HYGIENE_BLOCKED = 3
REGRESSION_FAILED = 4

# device / port / claim / plugin
NO_DEVICE = 10
DEVICE_BUSY = 11
AMBIGUOUS_DEVICE = 12
PLUGIN_DISABLED = 13
CLAIM_BLOCKED = 14

# build
BUILD_FAILED = 20
PROJECT_NOT_FOUND = 21
SDKCONFIG_ERROR = 22

# flash
FLASH_FAILED = 30
FLASH_VERIFY_FAILED = 31

# monitor
MONITOR_TIMEOUT = 40
MONITOR_DISCONNECTED = 41

# verify / cycle
VERIFY_FAILED = 50
CYCLE_FAILED = 51

# version / upgrade
UPGRADE_REQUIRED = 60

# environment
ENV_NOT_CONFIGURED = 100
EIM_NOT_FOUND = 101
