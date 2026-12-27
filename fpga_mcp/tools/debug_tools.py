"""MCP tool interface layer exposing OpenOCD + RISC-V GDB debugging to the LLM.

Registers ten asynchronous tools on the MCPServer instance:
  1.  debug_start_session      (Launch OpenOCD + GDB, attach via JTAG, load ELF)
  2.  debug_stop_session       (Close GDB and OpenOCD, release USB/FTDI probe)
  3.  debug_set_breakpoint     (Insert SW or HW breakpoint at symbol/line/addr)
  4.  debug_remove_breakpoint  (Delete breakpoint by numeric ID)
  5.  debug_continue           (Resume execution until breakpoint/trap/timeout)
  6.  debug_step               (Single-step instruction, line-into, or line-over)
  7.  debug_reset_target       (Reset Ibex core into halted or running state)
  8.  debug_read_registers     (Dump RV32 GPRs and Ibex Machine/Debug CSRs)
  9.  debug_read_memory        (Read RAM or memory-mapped peripheral registers)
  10. debug_disassemble        (Disassemble RISC-V instructions with opcodes)
"""

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from fpga_mcp.schemas.models import (
    BreakpointInfo,
    BreakpointRemovalResult,
    DebugSessionInfo,
    DisasmResult,
    MemoryReadResult,
    RegisterDump,
    StepMode,
    StopResult,
)
from fpga_mcp.services.debug_service import DebugService


def register_debug_tools(mcp: MCPServer, service: DebugService) -> None:
    """Register OpenOCD + RISC-V GDB hardware debugging tools on the MCP server."""

    @mcp.tool()
    async def debug_start_session(
        elf_rel_path: str,
        openocd_cfg_rel_path: str | None = None,
        load_elf: bool = True,
        reset_halt: bool = True,
    ) -> DebugSessionInfo:
        """Start an OpenOCD + RISC-V GDB debug session connected to the FPGA via JTAG.

        Make sure no FPGA flashing operation (`openFPGALoader`) is running before
        starting, as both tools require exclusive access to the USB FTDI JTAG port.

        Args:
            elf_rel_path: Relative POSIX path under the workspace root to the
                compiled RISC-V firmware `.elf` file (with DWARF debug symbols).
            openocd_cfg_rel_path: Optional relative POSIX path to the OpenOCD
                `.cfg` file (e.g., Artix-7 BSCANE2 + Ibex config). Uses
                DEFAULT_OPENOCD_CFG if omitted.
            load_elf: If True (default), downloads the ELF firmware into SoC RAM
                over JTAG (`load`). Set False to attach without overwriting RAM.
            reset_halt: If True (default), resets and halts Ibex before loading.
        """
        try:
            return await service.start_session(
                elf_rel_path=elf_rel_path,
                openocd_cfg_rel_path=openocd_cfg_rel_path,
                load_elf=load_elf,
                reset_halt=reset_halt,
            )
        except Exception as exc:
            raise ToolError(f"Failed to start debug session: {exc}") from exc

    @mcp.tool()
    async def debug_stop_session() -> DebugSessionInfo:
        """Stop the active GDB and OpenOCD processes and release the JTAG USB port.

        Always call this before flashing a new bitstream onto the FPGA.
        """
        try:
            return await service.stop_session()
        except Exception as exc:
            raise ToolError(f"Failed to stop debug session: {exc}") from exc

    @mcp.tool()
    async def debug_set_breakpoint(
        location: str,
        hardware: bool = False,
        temporary: bool = False,
    ) -> BreakpointInfo:
        """Set a precise software or hardware breakpoint on the RISC-V target.

        Args:
            location: Breakpoint target as a C function/symbol ('main'),
                source file and line ('src/main.c:42'), or explicit hex address
                prefixed with '*' ('*0x00001040').
            hardware: If False (default), uses a software `ebreak` breakpoint
                (requires writable RAM). If True, uses an Ibex hardware trigger
                (required for read-only ROM/Flash; limited trigger slots).
            temporary: If True, breakpoint auto-deletes the first time it hits.
        """
        try:
            return await service.set_breakpoint(
                location=location,
                hardware=hardware,
                temporary=temporary,
            )
        except Exception as exc:
            raise ToolError(f"Failed to set breakpoint: {exc}") from exc

    @mcp.tool()
    async def debug_remove_breakpoint(breakpoint_id: int) -> BreakpointRemovalResult:
        """Remove an existing breakpoint by its numeric `breakpoint_id`."""
        try:
            return await service.remove_breakpoint(breakpoint_id=breakpoint_id)
        except Exception as exc:
            raise ToolError(f"Failed to remove breakpoint: {exc}") from exc

    @mcp.tool()
    async def debug_continue(timeout_seconds: float = 10.0) -> StopResult:
        """Resume CPU execution until a breakpoint/trap hits or timeout expires.

        If the target does not halt within `timeout_seconds` (for example due to
        a firmware infinite loop or an RTL bus lockup), the debugger interrupts
        Ibex and returns `timed_out=True` along with the current `pc`.

        Args:
            timeout_seconds: Maximum seconds to wait for a halt (0.5..120.0).
        """
        try:
            return await service.continue_execution(timeout_seconds=timeout_seconds)
        except Exception as exc:
            raise ToolError(f"Failed to continue execution: {exc}") from exc

    @mcp.tool()
    async def debug_step(
        mode: StepMode = "instruction",
        count: int = 1,
    ) -> StopResult:
        """Single-step Ibex execution from the halted state.

        Use `mode='instruction'` (`stepi`) together with `debug_disassemble` and
        `debug_read_registers` to verify whether a single RISC-V instruction
        obeyed ISA semantics (useful for distinguishing RTL faults from SW bugs).

        Args:
            mode: 'instruction' (one machine instruction), 'step' (step into C
                source line), or 'next' (step over C source line).
            count: Number of steps to execute (clamped to 1..50).
        """
        try:
            return await service.step(mode=mode, count=count)
        except Exception as exc:
            raise ToolError(f"Failed to step target: {exc}") from exc

    @mcp.tool()
    async def debug_reset_target(halt: bool = True) -> StopResult:
        """Reset the RISC-V target through OpenOCD (`monitor reset`).

        Args:
            halt: If True (default), halts immediately at the reset vector.
                If False, lets the firmware run freely after reset.
        """
        try:
            return await service.reset_target(halt=halt)
        except Exception as exc:
            raise ToolError(f"Failed to reset target: {exc}") from exc

    @mcp.tool()
    async def debug_read_registers(
        include_csrs: bool = True,
        names: list[str] | None = None,
    ) -> RegisterDump:
        """Read RV32 General Purpose Registers and Ibex Machine/Debug CSRs.

        Args:
            include_csrs: When `names` is omitted, also reads diagnostic CSRs
                (`mstatus`, `mcause`, `mepc`, `mtval`, `mie`, `mip`, `mcycle`,
                `minstret`, `dcsr`, `dpc`).
            names: Optional explicit list of register names (e.g. ['pc', 'a0',
                'a1', 'mcause']) to minimize JTAG traffic.
        """
        try:
            return await service.read_registers(
                include_csrs=include_csrs,
                names=names,
            )
        except Exception as exc:
            raise ToolError(f"Failed to read registers: {exc}") from exc

    @mcp.tool()
    async def debug_read_memory(
        address: str,
        length_bytes: int = 64,
        word_size: int = 4,
    ) -> MemoryReadResult:
        """Read bytes from target RAM or memory-mapped peripheral registers.

        Args:
            address: 32-bit hex (e.g. '0x00001000') or decimal memory address.
            length_bytes: Number of bytes to read (clamped to 1..1024).
            word_size: Word grouping for little-endian formatting (1, 2, or 4).
        """
        try:
            return await service.read_memory(
                address=address,
                length_bytes=length_bytes,
                word_size=word_size,
            )
        except Exception as exc:
            raise ToolError(f"Failed to read memory: {exc}") from exc

    @mcp.tool()
    async def debug_disassemble(
        address: str | None = None,
        instruction_count: int = 10,
    ) -> DisasmResult:
        """Disassemble RISC-V instructions (with raw opcodes) at PC or an address.

        Args:
            address: Optional start address (hex or decimal). Defaults to current PC.
            instruction_count: Number of instructions to return (clamped to 1..64).
        """
        try:
            return await service.disassemble(
                address=address,
                instruction_count=instruction_count,
            )
        except Exception as exc:
            raise ToolError(f"Failed to disassemble memory: {exc}") from exc