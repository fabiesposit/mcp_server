# Architecture & Design Deep-Dive

This document details the internal architecture of `fpga-mcp-server`, how the Ports & Adapters layers collaborate, how `asyncio` concurrency is managed, how Pydantic DTOs flow across boundaries, and how to extend the server with new backends or hardware domains.

---

## 1. Layered / Ports & Adapters Pattern

Every hardware domain in `fpga_mcp/` is organized into four strict layers:

1. **Tool Layer (`fpga_mcp/tools/`):**
   * Registers `@mcp.tool()` async functions on the `MCPServer` instance.
   * Holds **zero business logic**. Its only responsibilities are exposing typed signatures + LLM-oriented docstrings, delegating to the service layer, and wrapping Python exceptions into `mcp.server.mcpserver.exceptions.ToolError`.
2. **Service Layer (`fpga_mcp/services/`):**
   * Acts as a **validation firewall** between non-deterministic LLM inputs and OS/hardware commands.
   * Normalizes and validates relative POSIX paths (`PurePosixPath`), enforces regex allowlists, resolves defaults, and clamps output/timeout bounds to protect both the hardware and the LLM context window.
   * Depends **exclusively** on abstract `typing.Protocol` interfaces in `fpga_mcp/adapters/base.py` (Dependency Inversion).
3. **Port Layer (`fpga_mcp/adapters/base.py`):**
   * Defines `VivadoAdapter`, `FlashAdapter`, and `DebugAdapter` via `typing.Protocol` (structural subtyping).
   * Concrete adapters satisfy the contract by implementing matching `async` method signatures without requiring explicit inheritance.
4. **Adapter Layer (`fpga_mcp/adapters/`):**
   * Owns all infrastructure concerns: `docker exec`, `openFPGALoader` CLI, `openocd` + `riscv64-elf-gdb` subprocesses, timeout enforcement, log cleaning, and parsing raw outputs into typed Pydantic DTOs.

### Composition Root (`fpga_mcp/main.py` & `fpga_mcp/config.py`)

`create_server(config: ServerConfig | None = None) -> MCPServer` in `fpga_mcp/main.py` is the **only** place where concrete classes are instantiated and wired together:

* `ServerConfig` (`config.py`) is a `@dataclass(frozen=True)`, ensuring configuration is immutable after startup.
* `_create_flash_adapter(cfg)` selects `LocalOpenFPGALoaderAdapter` or `DockerOpenFPGALoaderAdapter` based on `FLASH_BACKEND`.
* `_create_debug_adapter(cfg)` selects `LocalOpenOCDGdbAdapter` based on `DEBUG_BACKEND`.
* Python logging is explicitly configured to `sys.stderr` (`logging.basicConfig(stream=sys.stderr, level=logging.INFO)`) so `stdout` remains strictly reserved for JSON-RPC 2.0 frames.

---

## 2. `asyncio` Execution Model & Subprocess Safety

The MCP Python SDK runs on a single **`asyncio` event loop** reading JSON-RPC requests from `stdin` and writing responses to `stdout`.

### Key Rules Observed Across All Adapters

* **Never block the event loop:** All external commands use `await asyncio.create_subprocess_exec(...)` instead of synchronous `subprocess.run(...)`, and no shell (`shell=True`) is invoked on the host.
* **Protect MCP `stdin`/`stdout`:**
  * Every non-interactive child process (`docker exec`, `openFPGALoader`, `openocd`) is launched with `stdin=asyncio.subprocess.DEVNULL` so it can never consume bytes from the MCP server's JSON-RPC `stdin`.
  * Child `stdout` and `stderr` are always piped (`asyncio.subprocess.PIPE`) and drained asynchronously so raw CLI output never corrupts the MCP `stdout` stream.
* **Prevent OS pipe-buffer deadlocks:**
  * Short-lived commands (`docker exec`, `openFPGALoader`) use `proc.communicate()`, which drains both `stdout` and `stderr` concurrently until EOF.
  * Long-lived `openocd` spawns a dedicated background task (`_openocd_reader_loop`) that continuously drains its combined `stdout`/`stderr` into a bounded `deque(maxlen=80)`.
* **Hard timeout cleanup:** When `asyncio.wait_for(...)` times out on a subprocess (e.g., `openFPGALoader`), canceling the await does **not** terminate the OS process. The adapter explicitly calls `proc.kill()` and `await proc.wait()` to reap the child and release USB/JTAG resources immediately.

---

## 3. DTO Lifecycle (`fpga_mcp/schemas/models.py`)

All structured outputs are Pydantic `BaseModel` classes with `Literal` union types (`VivadoStage`, `CompletedStage`, `JobStatus`, `FlashTarget`, `TargetState`, `StepMode`).

```text
  MCP Client (JSON)
        │  1. JSON-RPC deserialization (MCP SDK)
        ▼
  tools/*.py  ──► services/*.py  (2. Regex, path, range, & clamping firewall)
                        │
                        ▼
                  adapters/*.py  (3. Backend execution & raw output parsing)
                        │
                        ▼
                  schemas/models.py (4. Pydantic DTO runtime validation)
                        │
                        ▼
  MCP Client (JSON) ◄── 5. JSON serialization over stdout (MCP SDK)
```

### Shared Path Normalization Convention

All file paths inside DTOs (`VivadoArtifacts.synth_dcp`, `routed_dcp`, `bitstream_path`, `FlashResult.bitstream_path`, `DebugSessionInfo.elf_path`, `openocd_cfg`) are **relative POSIX paths** with respect to the shared workspace root (`VIVADO_CONTAINER_HOME` inside Docker = `HOST_WORKSPACE_ROOT` on the host). This allows the LLM to chain outputs directly between domains (e.g., `VivadoArtifacts.bitstream_path` → `flash_bitstream(bitstream_rel_path=...)`) without ever translating macOS vs. Linux absolute paths.

---

## 4. Extensibility Guide

### Swapping an Existing Backend

* **Native Linux Vivado (no Docker):**
  Implement `LocalVivadoAdapter` in `fpga_mcp/adapters/` matching `VivadoAdapter` (running `bash run.sh` directly via `asyncio.create_subprocess_exec` instead of `docker exec`). Wire it in `fpga_mcp/main.py` via a new `VIVADO_BACKEND` env var in `config.py`.
* **Remote Vivado Workstation / Cluster (SSH or Slurm):**
  Implement `SshVivadoAdapter` (or `SlurmVivadoAdapter`) replacing `docker exec` with `ssh user@host ...` (or `sbatch`/`squeue`). Add `SSH_HOST`/`SSH_USER` fields to `ServerConfig` and bind in `main.py`.
* **Containerized or Remote OpenOCD:**
  Implement a new class matching `DebugAdapter` in `fpga_mcp/adapters/` and select it in `_create_debug_adapter(cfg)` in `main.py`.

### Adding a New Hardware Domain

To add a new vertical slice (e.g., **UART telemetry** or **RTL fault injection** for Roadmap steps 3–5):

1. Add Pydantic response models to `fpga_mcp/schemas/models.py`.
2. Add a `typing.Protocol` interface to `fpga_mcp/adapters/base.py`.
3. Implement the concrete adapter in `fpga_mcp/adapters/<domain>_adapter.py`.
4. Implement input validation and orchestration in `fpga_mcp/services/<domain>_service.py`.
5. Register `@mcp.tool()` wrappers in `fpga_mcp/tools/<domain>_tools.py`.
6. Add any environment variables to `ServerConfig` (`config.py`) and wire the domain inside `create_server()` (`main.py`).