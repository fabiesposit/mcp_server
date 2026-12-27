# FPGA Flashing & USB Contention Guide

This document explains how `FlashService` and the `openFPGALoader` adapters work, how to choose between `FLASH_BACKEND=local` and `FLASH_BACKEND=docker`, and how to avoid USB/FTDI JTAG contention with OpenOCD.

---

## 1. Execution Model & Backends

Unlike Vivado builds, programming an FPGA bitstream takes only a few seconds. Both `detect_fpga_board` and `flash_bitstream` therefore run as **one-shot `async` calls** that await completion and return a final `BoardProbeResult` or `FlashResult` DTO directly (no polling).

`fpga_mcp/adapters/flash_adapter.py` provides two concrete implementations sharing `_BaseOpenFPGALoaderAdapter`:

| Backend (`FLASH_BACKEND`) | Adapter Class | How It Runs | Path Resolution |
| :--- | :--- | :--- | :--- |
| **`local`** *(default, recommended)* | `LocalOpenFPGALoaderAdapter` | Runs `openFPGALoader` natively on the host OS (macOS/Linux). | `HOST_WORKSPACE_ROOT / bitstream_rel_path` (verifies `.is_file()` before touching USB). |
| **`docker`** | `DockerOpenFPGALoaderAdapter` | Wraps the command with `docker exec [-u <user>] <container>`. | `VIVADO_CONTAINER_HOME / bitstream_rel_path`. |

### Why `local` Is Recommended on macOS + OrbStack

When `DEBUG_BACKEND=local` is used (OpenOCD running natively on macOS), keeping `FLASH_BACKEND=local` as well means the FPGA board's USB device stays permanently attached to the host OS. You never need to shuttle USB ownership back and forth between macOS and OrbStack.

If you do use `FLASH_BACKEND=docker` on OrbStack:
1. Attach the FPGA USB device to the Linux VM first: `orb usb attach <device_id>`.
2. Remember that USB passthrough detaches the device from macOS, so local `openocd` will not see the board until you detach it from OrbStack.

---

## 2. Volatile SRAM vs. Non-Volatile SPI Flash

`flash_bitstream` maps directly to `openFPGALoader` CLI flags:

* **SRAM (`write_flash=False`, default):**
  * Command: `openFPGALoader -b <board> <bitstream_path>`
  * Fast (~1–3 seconds), ideal for iterative RTL/fault-injection testing. Configuration is lost on board power cycle.
* **SPI Flash (`write_flash=True`):**
  * Command: `openFPGALoader -b <board> -f [--verify] <bitstream_path>`
  * Writes to non-volatile SPI Flash so the bitstream persists across power cycles.
  * `verify=True` adds `--verify` for read-back verification. `FlashService` rejects `verify=True` when `write_flash=False`.

---

## 3. Output Cleaning & Timeout Handling

* **Progress bar cleaning:** `openFPGALoader` redraws progress bars using carriage returns (`\r`). `_BaseOpenFPGALoaderAdapter._run` splits each line on `\r`, keeps only the final rendered state, and caps `output_tail` at the last **40 lines** to keep the LLM context clean.
* **Hard timeout (`FLASH_TIMEOUT_SECONDS`, default `60s`):** If the FTDI/USB interface wedges, `asyncio.wait_for` triggers `proc.kill()` + `await proc.wait()` so the OS process is reaped and the USB port is released immediately.

---

## 4. Exclusive FTDI JTAG Access (Flash vs. Debug Contention)

On boards like the Digilent **Nexys A7-100T**, both bitstream programming (`openFPGALoader`) and RISC-V debugging (`OpenOCD`) share the **same FTDI USB JTAG channel**. Only one process can claim it at a time.

* **Before flashing a new bitstream:** Always call `debug_stop_session` if a debug session is active. Otherwise `openFPGALoader` will fail to claim the USB interface.
* **Before starting a debug session:** Wait for `flash_bitstream` / `detect_fpga_board` to return before calling `debug_start_session`.