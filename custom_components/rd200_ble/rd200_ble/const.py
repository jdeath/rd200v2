"""Constants for RD200 BLE parser"""

BQ_TO_PCI_MULTIPLIER = 0.027
# The commands are sequential and their individual waits can total 25 seconds
# (15 + 5 + 5). Do not cancel the whole read at the first command's timeout.
UPDATE_TIMEOUT = 30
