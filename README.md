# FPGA MCP Server (`fpga-mcp-server`)

A modular **Model Context Protocol (MCP)** server in Python (`>= 3.13`) that enables an LLM agent to drive an end-to-end FPGA hardware engineering toolchain: **Vivado RTL-to-bitstream builds**, **FPGA board programming via `openFPGALoader`**, and **live RISC-V JTAG hardware debugging via OpenOCD + GDB/MI**.

---

## Table of Contents

1. [Project Scope & Roadmap](#1-project-scope--roadmap)
2. [Architecture & Module Responsibilities](#2-architecture--module-responsibilities)
3. [End-to-End Data Flows, Protocols & DTOs](#3-end-to-end-data-flows-protocols--dtos)
4. [Prerequisites, Installation & Configuration](#4-prerequisites-installation--configuration)
5. [How to Use: Tool Reference & Prompting Guide](#5-how-to-use-tool-reference--prompting-guide)
6. [Extensibility](#6-extensibility)
7. [Extended Documentation](#7-extended-documentation)

---

## 1. Project Scope & Roadmap

`fpga-mcp-server` acts as a **typed, validated bridge** between a non-deterministic LLM client and deterministic hardware/EDA tools. It exposes **17 MCP tools** grouped into three independent domains—**Build (Vivado)**, **Flash (`openFPGALoader`)**, and **Debug (`OpenOCD` + `riscv64-elf-gdb`)**—while enforcing strict input sanitization and structured JSON outputs.

This server is the core infrastructure for an **online runtime fault-detection system targeting RISC-V SoCs (Simply-V / Ibex)**:

1. **Modular MCP Architecture** *(Completed)* — Layered, non-monolithic Python (`>= 3.13`) server built with Ports & Adapters and Pydantic contracts.
2. **Synthesis, Bitstream, Flashing & JTAG Debugging** *(Completed)* — Modular 3-stage Vivado pipeline (`synth -> impl -> bitstream` + full wrapper), board detection/flashing via `openFPGALoader`, and full OpenOCD + RISC-V GDB/MI control (precise SW/HW breakpoints, stepping, GPR/CSR dumps, memory reads, disassembly).
3. **Simply-V SoC + Ibex Core Integration** *(Next)* — Configuring the Simply-V SoC (Ibex core CSV config) and running instrumented firmware with UART telemetry.
4. **RTL & Firmware Fault Injection** *(Planned)* — Injecting faults both in firmware (software faults) and in the SoC RTL (hardware faults).
5. **Online HW vs. SW Fault Classification** *(Planned)* — Letting the LLM agent inspect live execution (registers, CSRs like `mcause`/`mepc`/`mtval`, disassembly, memory, UART) to distinguish hardware faults from software bugs at runtime.
6. **Formal / Simulation Ground-Truth Verification** *(Planned)* — Cross-checking the agent's runtime diagnosis against offline formal/simulation tools (**UVM** and **SymbiYosys** on Yosys), bringing SymbiYosys-like root-cause reasoning to live hardware execution.

---

## 2. Architecture & Module Responsibilities

The codebase follows a **Layered / Ports & Adapters (Hexagonal)** architecture across three vertical domains that share a single composition root and schema contract layer.

```mermaid
flowchart TB
    LLM["LLM Client (MCP Host)"]
    LLM <-->|"JSON-RPC 2.0 over stdio<br/>(stdin / stdout)"| MAIN["main.py (Composition Root)<br/>+ config.py (ServerConfig)"]

    subgraph TOOLS["MCP Tool Layer (fpga_mcp/tools/)"]
        VT["vivado_tools.py (5 tools)"]
        FT["flash_tools.py (2 tools)"]
        DT["debug_tools.py (10 tools)"]
    end

    subgraph SERVICES["Application Service Layer (fpga_mcp/services/)"]
        VS["VivadoService"]
        FS["FlashService"]
        DS["DebugService"]
    end

    subgraph PROTOCOLS["Ports (fpga_mcp/adapters/base.py)"]
        VP["VivadoAdapter (Protocol)"]
        FP["FlashAdapter (Protocol)"]
        DP["DebugAdapter (Protocol)"]
    end

    subgraph ADAPTERS["Infrastructure Adapters (fpga_mcp/adapters/)"]
        VA["DockerVivadoAdapter"]
        FA["Local / Docker<br/>OpenFPGALoaderAdapter"]
        DA["LocalOpenOCDGdbAdapter"]
    end

    subgraph BACKENDS["External Toolchains & Hardware"]
        VIV["OrbStack / Docker Container<br/>Vivado Batch + Tcl Scripts"]
        OFL["openFPGALoader CLI<br/>(Host or Container USB)"]
        OCD["riscv64-elf-gdb (MI v3)<br/>↕ TCP :3333 (RSP)<br/>OpenOCD (BSCANE2 JTAG)"]
        FPGA["FPGA Board (Nexys A7-100T / Ibex SoC)"]
    end

    MAIN --> VT
    MAIN --> FT
    MAIN --> DT

    VT --> VS
    VS --> VP
    VP -.-> VA
    VA -->|"docker exec (-d)"| VIV

    FT --> FS
    FS --> FP
    FP -.-> FA
    FA -->|"subprocess CLI"| OFL
    OFL -->|"FTDI USB / JTAG"| FPGA

    DT --> DS
    DS --> DP
    DP -.-> DA
    DA -->|"stdio pipe (GDB/MI)"| OCD
    OCD -->|"FTDI USB / JTAG"| FPGA
```

### Repository Structure

```text
fpga_mcp/
├── main.py                    # Entry point, stdio wiring, DI composition root
├── config.py                  # Frozen ServerConfig dataclass (env overrides)
├── schemas/
│   └── models.py              # Pydantic DTOs & Literal types shared by all layers
├── tools/
│   ├── vivado_tools.py        # 5 @mcp.tool wrappers for Vivado build & polling
│   ├── flash_tools.py         # 2 @mcp.tool wrappers for JTAG probe & flashing
│   └── debug_tools.py         # 10 @mcp.tool wrappers for OpenOCD + GDB debugging
├── services/
│   ├── vivado_service.py      # Path/HDL/part/XDC validation, log-tail clamping
│   ├── flash_service.py       # .bit path, board allowlist, flash/verify checks
│   └── debug_service.py       # ELF/CFG paths, breakpoint/register/address firewall
└── adapters/
    ├── base.py                # typing.Protocol contracts (Vivado/Flash/Debug)
    ├── vivado_adapter.py      # DockerVivadoAdapter (detached jobs + .mcp_jobs/)
    ├── flash_adapter.py       # LocalOpenFPGALoaderAdapter & DockerOpenFPGALoaderAdapter
    └── debug_adapter.py       # LocalOpenOCDGdbAdapter (OpenOCD + GDB/MI v3 engine)
```

### Role of Each Layer

| Layer | Purpose | Key Design Invariant |
| :--- | :--- | :--- |
| **`main.py` & `config.py`** | Composition root and immutable configuration (`@dataclass(frozen=True)`). Wires concrete adapters into services and registers tools on `MCPServer`. | Logs go strictly to `sys.stderr`; `stdout` is reserved exclusively for JSON-RPC frames. |
| **`tools/`** | Thin MCP interface (`@mcp.tool()`). Docstrings act as the LLM's tool manual. | Zero business logic: delegates to `services/` and converts exceptions into MCP `ToolError`. |
| **`services/`** | **Validation firewall** against non-deterministic LLM inputs. Normalizes relative POSIX paths (`PurePosixPath`), enforces regex allowlists (HDL identifiers, FPGA parts, breakpoint targets, register names, 32-bit RV32 addresses), and clamps sizes (`tail_lines`, `count`, `length_bytes`, `timeout`). | Depends **only** on `typing.Protocol` interfaces in `adapters/base.py` (Dependency Inversion), never on Docker, CLI, or GDB directly. |
| **`adapters/base.py`** | Structural interfaces (`VivadoAdapter`, `FlashAdapter`, `DebugAdapter`) defined via `typing.Protocol`. | Enables swapping backends (e.g., local vs Docker vs SSH) or injecting test mocks without touching services or tools. |
| **`adapters/`** | Infrastructure boundary managing OS subprocesses (`asyncio.create_subprocess_exec`), protocol framing, timeouts, and parsing raw tool output into Pydantic DTOs. | Always passes `stdin=DEVNULL` to child processes (except GDB) so subprocesses never steal bytes from MCP `stdin`. |
| **`schemas/models.py`** | Single source of truth for all structured responses (`BaseModel` + `Literal`). | Shared across adapters, services, and tools for runtime validation and automatic JSON Schema generation. |

### Concurrency & Statefulness Model (`asyncio`)

The MCP Python SDK runs on a single **`asyncio` event loop**. Every tool, service, and adapter method is `async` and uses non-blocking subprocesses (`asyncio.create_subprocess_exec`) so slow external I/O never freezes JSON-RPC communication.

Importantly, the three domains have **different statefulness profiles**:

| Domain | Execution Pattern | State Location | Survives MCP Server Restart? |
| :--- | :--- | :--- | :--- |
| **Vivado** | Fire-and-poll (asynchronous background job) | On container disk (`<home>/.mcp_jobs/<job_id>/`) | **Yes** — jobs keep running inside the container; poll with the same `job_id`. |
| **Flash** | One-shot synchronous `await` (few seconds) | Stateless | **N/A** — completes within a single tool call. |
| **Debug** | Persistent interactive session (`start` → ... → `stop`) | **In-memory** inside `LocalOpenOCDGdbAdapter` (`_openocd_proc`, `_gdb_proc`, `_op_lock`) | **No** — restarting the MCP server terminates OpenOCD/GDB and closes the session. |

---

## 3. End-to-End Data Flows, Protocols & DTOs

### Why This Server Uses Typed DTOs

Hardware toolchains (Vivado, `openFPGALoader`, OpenOCD, and GDB) produce noisy, unstructured, and architecture-specific text—hundreds of lines of EDA logs, terminal progress bars, or cryptic debugger streams. Passing raw output straight to an LLM wastes context window and causes frequent reasoning errors (such as misreading paths, byte order, or exit status).

To solve this, every tool in `fpga-mcp-server` communicates through **Data Transfer Objects (DTOs)**—strictly typed Pydantic models defined in `fpga_mcp/schemas/models.py`. They serve a dual role:

* **For the Python backend:** DTOs act as an internal contract between layers (`adapters` → `services` → `tools`). Adapters are responsible for translating messy, backend-specific raw output into a clean, uniform Python object; if you later swap Docker for SSH or a different EDA backend, the rest of the server keeps working unchanged as long as the new adapter returns the same DTO.
* **For the LLM client:** At server startup, the MCP SDK inspects these Pydantic models and automatically generates a **JSON Schema** describing every field and allowed value. At runtime, the LLM receives compact, predictable JSON instead of raw console text—with pre-normalized relative paths, explicit booleans (`timing_met`, `detected`, `timed_out`), and pre-decoded numbers (such as little-endian 32-bit words) ready to feed into the next tool call.

### Lifecycle of a Tool Call

Every MCP request follows the same four-step pipeline, regardless of the domain:

1. **JSON-RPC Request (Client → Tool):** The LLM sends a tool name and JSON arguments over `stdin`.
2. **Validation Firewall (Tool → Service):** The service layer sanitizes and checks all inputs (blocking invalid paths, out-of-range addresses, shell injection, or oversized reads) before anything reaches the hardware toolchain.
3. **Protocol Execution & Parsing (Service → Adapter → Backend):** The adapter translates the validated request into the target tool's native protocol (`docker exec`/Tcl, CLI subprocess, or GDB/MI), executes it, and parses the raw response into a Pydantic DTO.
4. **JSON-RPC Response (DTO → Client):** Pydantic validates field types at runtime, and the MCP SDK serializes the DTO to JSON over `stdout` (or returns a structured `ToolError` if an error occurred).

---

### Catalog of Project DTOs (`fpga_mcp/schemas/models.py`)

All structured outputs returned by the 17 MCP tools map to the following DTOs:

| Domain | DTO | Returned When | What It Contains & Why It Matters |
| :--- | :--- | :--- | :--- |
| **Vivado** | `VivadoJob` | Starting or polling any build stage | Tracks an asynchronous build (`job_id`, `stage`, `status`, `elapsed_seconds`, `exit_code`, `log_tail`) and embeds `VivadoArtifacts` once outputs exist. |
| **Vivado** | `VivadoArtifacts` | Nested inside `VivadoJob` once a stage writes outputs | Summarizes build results: resolved top module, timing summary (`wns_ns`, `timing_met`), and workspace-relative paths to checkpoints (`.dcp`), reports, and the final `.bit` file so the LLM can chain stages seamlessly. |
| **Flash** | `BoardProbeResult` | Probing JTAG connectivity (`detect_fpga_board`) | Confirms whether the FPGA board is reachable (`detected`), along with exit status, elapsed time, and trimmed programmer output. |
| **Flash** | `FlashResult` | Programming a bitstream (`flash_bitstream`) | Reports programming outcome (`success`, `target_memory` as SRAM or SPI Flash, `verified` flag, `bitstream_path`, and trimmed output). |
| **Debug** | `DebugSessionInfo` | Starting or stopping a debug session | Reports session lifecycle (`active`, target `state`, loaded `.elf`/`.cfg`, GDB port, current `pc`, and recent OpenOCD diagnostics). |
| **Debug** | `BreakpointInfo` & `BreakpointRemovalResult` | Setting or deleting a breakpoint | Captures the assigned numeric `breakpoint_id` (needed later to delete it), resolved memory address/source line, and whether it is a SW or HW breakpoint. |
| **Debug** | `StopResult` | Continuing, stepping, or resetting the CPU | Describes why and where the CPU stopped (`state`, `reason`, `pc`, source `function`/`file`/`line`, hit `breakpoint_id`, and `timed_out` if halted due to a hang). |
| **Debug** | `RegisterDump` | Reading CPU registers | Provides an architectural snapshot split into `pc`, general-purpose registers (`gpr`), and Ibex diagnostic CSRs (`csr`, e.g., `mcause`, `mepc`, `mtval`), plus any unrecognized requested names. |
| **Debug** | `MemoryReadResult` | Reading RAM or MMIO registers | Returns both the contiguous `raw_hex` byte stream and pre-grouped little-endian `words` (1, 2, or 4 bytes) matching RV32 byte order so the LLM does not have to reverse bytes manually. |
| **Debug** | `DisasmResult` & `DisasmInstruction` | Disassembling code at PC or an address | Lists decoded RISC-V instructions alongside their addresses, raw machine `opcodes`, and symbol offsets—useful for checking ISA behavior or spotting corrupted instructions. |

---

### High-Level Data Flows Across the 3 Chains

#### Chain 1: Vivado RTL-to-Bitstream (Asynchronous Build Pipeline)

* **Protocol stack:** `LLM` ↔ `JSON-RPC (stdio)` ↔ `DockerVivadoAdapter` ↔ `docker exec` ↔ `Vivado Batch (Tcl)` inside the Linux container.
* **How data flows:**
  * Because FPGA synthesis and Place & Route take minutes, Vivado tools use a **fire-and-poll** pattern. When the LLM starts a stage (or the full flow), the server validates the relative workspace paths, launches Vivado detached inside the container, and immediately returns a `VivadoJob` with `status="running"` and a unique `job_id`.
  * When the LLM polls `get_vivado_job_status(job_id)`, the adapter inspects the persisted job state on the container filesystem and returns an updated `VivadoJob`. Once a stage completes, `VivadoJob.artifacts` is populated with normalized relative paths—allowing the LLM to pass `synth_dcp` directly into implementation, `routed_dcp` into bitstream generation, and `bitstream_path` into the flashing chain.
* *Low-level mechanics (job directories, wrapper scripts, Tcl artifacts, and log streaming) are detailed in [`docs/vivado-workflow.md`](docs/vivado-workflow.md).*

#### Chain 2: FPGA Board Probing & Bitstream Flashing (Synchronous One-Shot)

* **Protocol stack:** `LLM` ↔ `JSON-RPC (stdio)` ↔ `OpenFPGALoaderAdapter` ↔ `openFPGALoader` CLI (host or container) ↔ `FTDI USB / JTAG` ↔ `FPGA`.
* **How data flows:**
  * Unlike Vivado builds, board detection and flashing finish in a few seconds and execute **synchronously** within a single tool call.
  * The LLM supplies the workspace-relative `.bit` path (typically copied directly from `VivadoArtifacts.bitstream_path`) and target memory mode (volatile SRAM or SPI Flash). The service validates the `.bit` extension, board name, and flag combinations; the adapter translates the relative path to the host or container filesystem, runs `openFPGALoader` with a hard timeout, cleans noisy terminal progress bars, and returns a `BoardProbeResult` or `FlashResult`.
* *Backend selection (`local` vs. `docker`), OrbStack USB passthrough, and JTAG exclusivity rules are detailed in [`docs/flashing-and-usb.md`](docs/flashing-and-usb.md).*

#### Chain 3: JTAG Hardware Debugging (Stateful Interactive Session)

* **Protocol stack:** `LLM` ↔ `JSON-RPC (stdio)` ↔ `LocalOpenOCDGdbAdapter` ↔ `GDB/MI v3 (stdin/stdout pipes)` ↔ `riscv64-elf-gdb` ↔ `GDB RSP (TCP)` ↔ `OpenOCD` ↔ `FTDI USB / JTAG` ↔ `Ibex RISC-V Core`.
* **How data flows:**
  * Debugging is **session-based and stateful**: `debug_start_session` brings up OpenOCD (bridging USB JTAG to a local TCP port) and attaches RISC-V GDB in machine-readable mode (`GDB/MI`), optionally resetting the core and downloading the `.elf` firmware into SoC RAM. Both processes stay alive in server memory until `debug_stop_session` tears them down and releases the USB probe.
  * During an active session, every inspection or control tool (breakpoints, continue, single-step, register/memory reads, disassembly) is validated by `DebugService` to prevent GDB command injection, serialized through a single lock so parallel LLM calls never collide on the debugger pipe, and translated from raw GDB/MI records into typed DTOs (`BreakpointInfo`, `StopResult`, `RegisterDump`, `MemoryReadResult`, `DisasmResult`).
  * If target execution hangs (e.g., infinite loop or RTL bus lockup), `debug_continue` enforces a timeout, interrupts the core over JTAG, and returns a `StopResult` with `timed_out=True` and the stalled program counter so the LLM can continue diagnosing the fault.
* *Wire-level GDB/MI framing, concurrency locks, timeout recovery, and Ibex/RV32 quirks are detailed in [`docs/debugging-gdb-mi.md`](docs/debugging-gdb-mi.md).*

---

## 4. Prerequisites, Installation & Configuration

### Prerequisites

* **Python `>= 3.13`** and **`uv`** (recommended) or `pip`.
* **Vivado Backend (Docker / OrbStack):**
  * A running Linux container (default name: `vivado_container`) with Xilinx Vivado installed (default: `2024.1`), its workspace mounted to a host directory, and the three Tcl scripts (`mcp_synth_rtl.tcl`, `mcp_impl_dcp.tcl`, `mcp_write_bitstream.tcl`) placed under `/home/user/scripts/`.
* **Flashing Backend:**
  * `openFPGALoader` installed natively on the host (`FLASH_BACKEND=local`, recommended on macOS/Linux) **or** inside the container (`FLASH_BACKEND=docker`, requires attaching USB via `orb usb attach <id>` on OrbStack).
* **Debugging Backend:**
  * `openocd` and `riscv64-elf-gdb` installed on the host and available in `PATH` (or pointed to via `OPENOCD_BIN` / `GDB_BIN`), plus an OpenOCD `.cfg` for your board/SoC (e.g., Artix-7 `BSCANE2` + Ibex).

### Installation

```bash
# Using uv (uses uv.lock)
uv sync

# Or editable install via pip
pip install -e .
```

### Environment Variables (`fpga_mcp/config.py`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `VIVADO_CONTAINER` | `vivado_container` | Docker/OrbStack container name running Vivado. |
| `VIVADO_CONTAINER_USER` | `user` | Container user passed to `docker exec -u`. |
| `VIVADO_CONTAINER_HOME` | `/home/user` | Workspace root inside the container. |
| `VIVADO_SETTINGS` | `/home/user/Xilinx/Vivado/2024.1/settings64.sh` | Vivado environment setup script sourced by `run.sh`. |
| `VIVADO_SYNTH_TCL_SCRIPT` | `/home/user/scripts/mcp_synth_rtl.tcl` | Stage 1 synthesis Tcl script (fallback: `VIVADO_TCL_SCRIPT`). |
| `VIVADO_IMPL_TCL_SCRIPT` | `/home/user/scripts/mcp_impl_dcp.tcl` | Stage 2 implementation Tcl script. |
| `VIVADO_BITSTREAM_TCL_SCRIPT` | `/home/user/scripts/mcp_write_bitstream.tcl` | Stage 3 bitstream Tcl script. |
| `DEFAULT_FPGA_PART` | `xc7a100tcsg324-1` | Default Xilinx/AMD FPGA part string. |
| `FLASH_BACKEND` | `local` | Flashing execution host: `local` (host OS) or `docker` (container USB passthrough). |
| `HOST_WORKSPACE_ROOT` | *(host path — set explicitly)* | Host directory mounted as `VIVADO_CONTAINER_HOME`. Required for `FLASH_BACKEND=local` and `DEBUG_BACKEND=local`. |
| `OPENFPGALOADER_BIN` | `openFPGALoader` | Path or binary name for `openFPGALoader`. |
| `DEFAULT_FPGA_BOARD` | `nexys_a7_100` | Default `openFPGALoader -b` board identifier. |
| `FLASH_TIMEOUT_SECONDS` | `60` | Hard timeout (seconds) for board detection and flashing. |
| `DEBUG_BACKEND` | `local` | Debugging backend (currently `local`). |
| `OPENOCD_BIN` | `openocd` | Path or binary name for OpenOCD. |
| `GDB_BIN` | `riscv64-elf-gdb` | Path or binary name for RISC-V GDB (must support `--interpreter=mi3`). |
| `DEFAULT_OPENOCD_CFG` | `""` | Optional default workspace-relative path to the OpenOCD `.cfg` file. |
| `OPENOCD_GDB_PORT` | `3333` | Local TCP port used by OpenOCD's GDB RSP server. |
| `DEBUG_TIMEOUT_SECONDS` | `15.0` | Default timeout (seconds) for GDB/MI operations and `debug_continue`. |

### Connecting an MCP Client (Example `mcp.json`)

Configure your MCP host (e.g., LM Studio, Claude Desktop, VS Code, Cursor) to launch the server over `stdio`:

```json
{
  "mcpServers": {
    "fpga-mcp-server": {
      "command": "uv",
      "args": ["--directory", "/abs/path/to/MCP_SERVER", "run", "python", "-m", "fpga_mcp.main"],
      "env": {
        "HOST_WORKSPACE_ROOT": "/abs/path/to/mounted_workspace",
        "VIVADO_CONTAINER": "vivado_container",
        "FLASH_BACKEND": "local",
        "DEFAULT_FPGA_BOARD": "nexys_a7_100",
        "DEFAULT_OPENOCD_CFG": "configs/openocd_ibex_nexys_a7.cfg"
      }
    }
  }
}
```

### Pre-Flight Checklist (OrbStack & Hardware)

1. **Ensure the Vivado container is running** before calling any Vivado tool (`docker ps` should show `vivado_container` as `Up`).
2. **Verify path parity:** `HOST_WORKSPACE_ROOT` on your host must point to the exact directory bind-mounted as `VIVADO_CONTAINER_HOME` (`/home/user`) so relative paths returned by Vivado work identically in `flash_bitstream` and `debug_start_session`.
3. **Choose USB ownership cleanly:**
   * If `FLASH_BACKEND=local` and `DEBUG_BACKEND=local`, keep the FPGA USB device attached to the **host OS** (do not attach it to OrbStack).
   * If `FLASH_BACKEND=docker`, run `orb usb attach <device_id>` before flashing—note that USB passthrough detaches the probe from macOS, so local OpenOCD cannot access it until detached from OrbStack.
4. **Respect exclusive FTDI JTAG access:** OpenOCD holds an exclusive lock on the FPGA's FTDI USB channel for the entire debug session. **Always run `debug_stop_session` before calling `detect_fpga_board` or `flash_bitstream`**, and never start a debug session while flashing is in progress.

---

## 5. How to Use: Tool Reference & Prompting Guide

### Exposed MCP Tools (17 Total)

| Domain | Tool | Returns | Behavior |
| :--- | :--- | :--- | :--- |
| **Vivado** | `start_rtl_synthesis` | `VivadoJob` | Async Stage 1: RTL dir → post-synth `.dcp` + utilization report. |
| **Vivado** | `start_implementation` | `VivadoJob` | Async Stage 2: synth `.dcp` + `.xdc` → routed `.dcp`, timing (WNS), DRC. |
| **Vivado** | `start_bitstream_generation` | `VivadoJob` | Async Stage 3: routed `.dcp` → `.bit` bitstream. |
| **Vivado** | `start_full_bitstream_flow` | `VivadoJob` | Async wrapper chaining Stage 1 → 2 → 3 in one container job. |
| **Vivado** | `get_vivado_job_status` | `VivadoJob` | Stateless poll: status, elapsed time, parsed artifacts, log tail (`0..150`). |
| **Flash** | `detect_fpga_board` | `BoardProbeResult` | Sync JTAG probe (`openFPGALoader -b <board> --detect`). |
| **Flash** | `flash_bitstream` | `FlashResult` | Sync programming to volatile SRAM (default) or SPI Flash (`write_flash=True`). |
| **Debug** | `debug_start_session` | `DebugSessionInfo` | Spawns OpenOCD + GDB, attaches JTAG, optionally resets/halts & loads `.elf`. |
| **Debug** | `debug_stop_session` | `DebugSessionInfo` | Exits GDB & OpenOCD cleanly and releases the FTDI USB probe. |
| **Debug** | `debug_set_breakpoint` | `BreakpointInfo` | Inserts SW (`ebreak`, RAM) or HW (trigger comparator, ROM) breakpoint. |
| **Debug** | `debug_remove_breakpoint` | `BreakpointRemovalResult` | Deletes a breakpoint by numeric `breakpoint_id`. |
| **Debug** | `debug_continue` | `StopResult` | Runs target until halt/trap or timeout (forces JTAG halt via `SIGINT`). |
| **Debug** | `debug_step` | `StopResult` | Single-steps `instruction` (`stepi`), `step` (line into), or `next` (line over). |
| **Debug** | `debug_reset_target` | `StopResult` | Issues `monitor reset halt` or `monitor reset run` without restarting session. |
| **Debug** | `debug_read_registers` | `RegisterDump` | Dumps RV32 GPRs and Ibex diagnostic CSRs (`mcause`, `mepc`, `mtval`, `dcsr`, ...). |
| **Debug** | `debug_read_memory` | `MemoryReadResult` | Reads RAM/MMIO (`1..1024` bytes) returning raw hex and LE words (`1`/`2`/`4` B). |
| **Debug** | `debug_disassemble` | `DisasmResult` | Disassembles `1..64` RV32/RV32C instructions with raw hex opcodes. |

### How to Prompt the LLM Effectively

All file and folder arguments must be **clean relative POSIX paths** under the workspace root (no leading `/`, no `..`).

* **Vivado Build (step-by-step or full flow):**
  * *"Run the full RTL-to-bitstream flow for `projects/simplyv_ibex` using the default FPGA part, then check job status until completion."*
  * *"Run Stage 1 synthesis on `projects/my_design`, and once done tell me the `synth_dcp` path and LUT utilization."*
  * *"Check status of Vivado job `a1b2c3d4` and inspect the last 80 lines of logs to diagnose the DRC error."*
* **Board Detection & Flashing:**
  * *"Check if the `nexys_a7_100` board is connected over JTAG, then flash `projects/simplyv_ibex/simplyv_ibex.runs/impl_1/top.bit` into SRAM."*
* **Hardware Debugging & Fault Diagnosis:**
  * *"Start a debug session with `firmware/test_alu.elf` and `configs/openocd_ibex.cfg`. Set a breakpoint at `main`, continue until it hits, then disassemble 10 instructions from PC and read `pc`, `a0`, `a1`, `mcause`, `mepc`, and `mtval`."*
  * *"Single-step 1 machine instruction (`mode='instruction'`) and compare the register values before and after to verify whether the instruction obeyed RV32 ISA semantics."*
  * *"Stop the debug session so I can reflash the FPGA."*

### Operational Rules & LLM Caveats

* **Provide exact relative paths:** The MCP server does not expose a directory-browsing tool. Ambiguous folder names or host absolute paths will be rejected by the service layer.
* **Non-deterministic polling (Vivado):** Because an LLM has no internal clock, after calling a `start_*` tool it may either hand control back to you (wait 1–2 minutes and ask it to poll `job_id`) or call `get_vivado_job_status` repeatedly on its own.
* **XDC constraints for Stage 3:** Synthesis and unconstrained implementation can pass without `.xdc` files, but `write_bitstream` will fail DRC (`UCIO-1` / `NSTD-1`) without pin and `IOSTANDARD` constraints. Omit `xdc_rel_path` (default `"auto"`) to let Vivado auto-discover `.xdc` files inside the project folder.
* **Persistent MCP client required for Debugging:** Unlike Vivado jobs, a debug session lives in the server's memory. Ensure your MCP client keeps the server process alive across chat turns while debugging.
* **SW vs. HW breakpoints on Ibex:** Use `hardware=False` (default) for code in writable RAM; use `hardware=True` for read-only Boot ROM/Flash (keep in mind Ibex has a limited number of hardware trigger slots—remove unused breakpoints with `debug_remove_breakpoint`).

---

## 6. Extensibility

Because each service depends only on its abstract `Protocol` in `fpga_mcp/adapters/base.py`:

* **Swap an execution backend** (e.g., native Linux Vivado without Docker, remote Vivado over SSH/Slurm, or containerized OpenOCD): implement a new adapter matching the corresponding `Protocol` in `fpga_mcp/adapters/` and wire it in `fpga_mcp/main.py` (with any new env vars in `fpga_mcp/config.py`). No changes are required in `services/` or `tools/`.
* **Add a new hardware domain** (e.g., UART serial telemetry or RTL fault-injection scripts for Roadmap steps 3–5): add a parallel vertical slice (`schemas/models.py` DTOs → `adapters/base.py` Protocol → `adapters/<domain>_adapter.py` → `services/<domain>_service.py` → `tools/<domain>_tools.py`) and register it in `create_server()` inside `fpga_mcp/main.py`.

---

## 7. Extended Documentation

Detailed implementation notes and protocol internals live in `docs/`:

* [`docs/architecture.md`](docs/architecture.md) — Ports & Adapters deep-dive, `asyncio` concurrency rules, DTO lifecycle, and backend extension guide.
* [`docs/vivado-workflow.md`](docs/vivado-workflow.md) — Vivado Non-Project Mode, `.mcp_jobs/<job_id>/` internals, `run.sh`, `_FIELD_SEP` polling, Tcl line buffering, and `.runs/` artifact reference.
* [`docs/flashing-and-usb.md`](docs/flashing-and-usb.md) — `local` vs. `docker` flashing backends, OrbStack USB passthrough, SRAM vs. SPI Flash, and FTDI JTAG contention rules.
* [`docs/debugging-gdb-mi.md`](docs/debugging-gdb-mi.md) — OpenOCD + RISC-V GDB/MI v3 wire framing, two-phase execution & `SIGINT` halt recovery, Ibex register/memory/RV32C handling, and links to the official GNU GDB/MI reference.