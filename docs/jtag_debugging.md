# JTAG Debugging & GDB/MI v3 Internals

This document explains the specific subset of the **GDB/MI v3** protocol, **OpenOCD RSP** transport, concurrency rules, and **Ibex RV32** quirks implemented in `fpga_mcp/adapters/debug_adapter.py`.

> **Official Protocol Reference:** For the complete grammar and full command catalog, see the [GNU GDB/MI Interface documentation](https://sourceware.org/gdb/current/onlinedocs/gdb.html/GDB_002fMI.html). This document focuses strictly on how `LocalOpenOCDGdbAdapter` uses GDB/MI.

---

## 1. Protocol Stack & Process Lifecycle

Unlike Vivado (stateless on disk) and Flash (one-shot), `LocalOpenOCDGdbAdapter` maintains **two live OS subprocesses in memory** for the duration of a session (`debug_start_session` → ... → `debug_stop_session`):

```text
  LocalOpenOCDGdbAdapter (Python asyncio)
        │  stdin / stdout pipes (GDB/MI v3 text records)
        ▼
  riscv64-elf-gdb --interpreter=mi3 -nx -q
        │  TCP 127.0.0.1:3333 (GDB Remote Serial Protocol - RSP)
        ▼
  openocd -c "gdb_port 3333" -c "tcl_port disabled" -c "telnet_port disabled" -f <cfg>
        │  FTDI USB / Artix-7 BSCANE2 JTAG
        ▼
  Ibex RISC-V Debug Module (on FPGA)
```

### Session Bootstrap (`start_session`)

1. **Fail-fast validation:** Resolves `elf_rel_path` and `openocd_cfg_rel_path` under `HOST_WORKSPACE_ROOT` and checks both files exist before touching USB.
2. **Clean replacement:** If an old session is still active, `_cleanup_locked()` tears it down first so the FTDI USB interface is free.
3. **OpenOCD startup & readiness probe:** Spawns `openocd` (disabling unused Tcl/Telnet ports; port directives are passed **before** `-f` because some `.cfg` scripts invoke `init` immediately) and starts `_openocd_reader_loop` to drain its stdout/stderr continuously into `deque(maxlen=80)`.
   * `_wait_for_openocd_port(timeout=6.0)` polls TCP `127.0.0.1:<gdb_port>` every 100 ms (and fails fast if `openocd` exits early), eliminating the startup race where GDB would otherwise fail with `Connection refused`.
4. **GDB attach & load:** Spawns `riscv64-elf-gdb --interpreter=mi3 -nx -q` (`-nx` ignores `~/.gdbinit`, `-q` suppresses banner noise), loads DWARF symbols (`-file-exec-and-symbols`), attaches (`-target-select extended-remote 127.0.0.1:<port>`), and optionally runs `monitor reset halt` and `-target-download`.
5. **Rollback on failure:** Any exception during startup triggers `_cleanup_locked()` so OpenOCD is never left orphaned holding the USB probe.

### Graceful Teardown (`stop_session` & `_cleanup_locked`)

1. Sends `-gdb-exit\n` to GDB and waits up to 2 s so OpenOCD observes a clean TCP disconnect.
2. Falls back to `SIGTERM` → `SIGKILL` (3 s timeout) for GDB, then OpenOCD (always stopping OpenOCD **after** GDB so FTDI USB releases cleanly).
3. Cancels and awaits `_openocd_reader_loop` and resets all in-memory references to `"disconnected"`.

---

## 2. GDB/MI v3 Wire Framing & Token Correlation

GDB/MI multiplexes several newline-delimited record types on `gdb.stdout`:

| Prefix / Example | `pygdbmi` `type` | Meaning in `LocalOpenOCDGdbAdapter` |
| :--- | :--- | :--- |
| `4^done,bkpt={...}` / `4^running` / `4^error,msg="..."` | `"result"` | Synchronous reply to command with token `4`. |
| `*stopped,reason="breakpoint-hit",frame={...}` / `*running` | `"notify"` | Asynchronous target state transition (updates `self._state`). |
| `~"..."`, `=...`, `&"..."` | console / notify / log | Informational chatter; skipped while waiting for matching result/stop. |
| `(gdb)` | *(prompt)* | Terminator line; skipped in `_read_mi_record()`. |

* **Token correlation (`_send_mi`):** Every outbound command is prefixed with a monotonic integer (`self._token += 1`, e.g., `4-break-insert main\n`). `_send_mi` loops on `_read_mi_record()` until it receives `type == "result"` with `token == tok`. If `message == "error"`, it raises `RuntimeError` with GDB's error message.
* **Parsing:** Raw lines are parsed into structured Python dicts via `pygdbmi.gdbmiparser.parse_response`.

---

## 3. Two-Phase Execution & `SIGINT` Timeout Recovery

Execution commands (`-exec-continue`, `-exec-step-instruction`, `-exec-step`, `-exec-next`) occur in **two distinct wire phases** handled by `_exec_and_wait_stop`:

1. **Phase 1 (`_send_mi`):** GDB immediately replies `<tok>^running` confirming it resumed Ibex via OpenOCD.
2. **Phase 2 (`_wait_for_stop`):** When Ibex hits a breakpoint, completes a step, or traps, GDB emits `*stopped,...` asynchronously.

### Timeout Recovery (Infinite Loop / RTL Bus Lockup)

If `*stopped` does not arrive within `timeout` seconds:
1. The adapter sends **`signal.SIGINT`** to the GDB subprocess.
2. GDB translates `SIGINT` into an OpenOCD JTAG halt request (`haltreq`) and emits a `*stopped` record containing the exact `$pc` where the core was stuck. The adapter returns `StopResult(reason="timeout", timed_out=True, pc=...)`.
3. If the target ignores even the JTAG halt (e.g., clock/reset/RTL lockup) for 3 more seconds, the adapter sets `self._state = "error"` and returns `StopResult(state="error", reason="timeout_unresponsive_target", timed_out=True)`.

---

## 4. Concurrency & Locking (`self._op_lock`)

* Every public method on `LocalOpenOCDGdbAdapter` acquires `async with self._op_lock:` (`asyncio.Lock`) at entry.
* This guarantees that **parallel LLM tool calls** never interleave commands or trigger concurrent `readline()` waiters on the shared `gdb.stdout` `StreamReader`.
* Because `asyncio.Lock` is **non-reentrant**, internal helpers that assume the caller already holds the lock follow the `_locked` naming convention (`_cleanup_locked`, `_read_pc_locked`).

---

## 5. Ibex / RV32 Target-Specific Handling

### Register Reads (`read_registers`) — 4-Step Round-Trip

GDB/MI `-data-list-register-values` only accepts **numeric register indices**, not names (and CSR indices vary with OpenOCD's XML target description). `read_registers` therefore performs:

1. `-data-list-register-names` (served from GDB's local RAM, zero JTAG traffic) → builds `index ↔ name` lookup tables.
2. Translates requested names (default: RV32I `_GPR_NAMES` + Ibex diagnostic `_IBEX_CSR_NAMES`: `mstatus`, `mie`, `mtvec`, `mscratch`, `mepc`, `mcause`, `mtval`, `mip`, `mcycle`, `minstret`, `dcsr`, `dpc`) into deduplicated indices.
   * **Critical guard:** If no requested names match, returns early instead of sending `-data-list-register-values x` with empty indices (which would tell GDB to dump every CSR in the XML over JTAG).
3. `-data-list-register-values x <indices...>` → reads only the selected registers in hex in one JTAG transaction.
4. Maps indices back to names and splits them into `RegisterDump(pc, gpr, csr, missing_names)`.

### Memory Reads (`read_memory`) — RV32 Little-Endian Words

* Sends `-data-read-memory-bytes 0x<addr:08x> <length_bytes>` and concatenates returned memory blocks into `raw_hex`.
* Groups aligned bytes into little-endian integer words (`int.from_bytes(chunk, byteorder="little")`) of width `word_size` (`1`, `2`, or `4` bytes) so the LLM can read 32-bit pointers, stack frames, and MMIO registers directly without manual byte swapping.

### Disassembly (`disassemble`) — RV32I & Compressed RV32C

* Resolves start address from explicit `address` or `$pc` (`-data-evaluate-expression "$pc"`, which works even in symbol-less Boot ROM).
* Requests `-data-disassemble -s <start> -e <start + instruction_count * 4> -- 2` (mode `2` returns both decoded mnemonics and raw hex `opcodes`).
* Slices the result to `[:instruction_count]` in case 2-byte compressed **RV32C** instructions caused more than `instruction_count` instructions to fit inside the byte range.

### Breakpoints (`set_breakpoint`)

* **Software (`hardware=False`):** Patches RAM with `ebreak`/`c.ebreak`. Unlimited in writable RAM, unusable in ROM.
* **Hardware (`hardware=True`, `-h`):** Uses Ibex Debug Trigger Module comparators. Works in ROM/Flash without modifying memory, but hardware trigger slots are scarce—always remove unused breakpoints via `debug_remove_breakpoint`.