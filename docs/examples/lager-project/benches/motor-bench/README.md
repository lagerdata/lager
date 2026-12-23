# Motor bench

Drives one board-x through a full motor run. The DP832 powers the motor rail
(channel 1) and the logic rail (channel 2). A J-Link flashes the STM32F407 over
SWD. A LabJack T7 holds reset and reads the board's sensor bus.

Safety rules:

- Never exceed 26 V on the motor rail. `motor-supply` carries that limit.
- Turn the motor rail off before you touch the motor leads.

The bench schematic is in `schematic/`.
