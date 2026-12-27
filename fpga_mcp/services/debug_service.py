"""Application service layer for OpenOCD + RISC-V GDB hardware debugging.

Acts as the validation firewall between non-deterministic LLM tool inputs and
the DebugAdapter, mirroring VivadoService conventions:
  - Validates relative POSIX paths for `.elf` binaries and OpenOCD `.cfg` files.
  - Enforces strict syntax on breakpoint locations, memory addresses, and
    register names to block GDB command injection.
  - Clamps step counts, memory lengths, disassembly sizes, and execution
    timeouts to protect both the FPGA session and the LLM context window.
"""

from pathlib import PurePosixPath
import re

from fpga_mcp.adapters.base import DebugAdapter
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


class DebugService:
    """Orchestrates and validates JTAG/GDB debugging operations."""

    # Breakpoint location allowlist:
    #   - C symbol (e.g. 'main', 'uart_send')
    #   - file:line (e.g. 'src/main.c:42')
    #   - explicit address (e.g. '*0x00001040')
    _LOCATION_RE = re.compile(
        r"^(\*0x[0-9A-Fa-f]{1,8}|[A-Za-z_][A-Za-z0-9_]*|[A-Za-z0-9_./-]+\.[A-Za-z0-9_]+:[1-9][0-9]*)$"
    )
    _REG_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
    _VALID_STEP_MODES: tuple[StepMode, ...] = ("instruction", "step", "next")

    def __init__(
        self,
        adapter: DebugAdapter,
        default_openocd_cfg: str = "",
        default_timeout_seconds: float = 15.0,
    ) -> None:
        self._adapter = adapter
        self._default_openocd_cfg = default_openocd_cfg.strip()
        self._default_timeout = default_timeout_seconds

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    def _validate_rel_path(
        self,
        raw_path: str,
        field_name: str,
        *,
        expected_ext: str | None = None,
    ) -> str:
        rel = PurePosixPath(raw_path.strip())
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise ValueError(
                f"{field_name} must be a valid relative POSIX path under the workspace root."
            )
        if expected_ext and rel.suffix.lower() != expected_ext:
            raise ValueError(
                f"{field_name} must point to a '{expected_ext}' file (got '{rel.as_posix()}')."
            )
        return rel.as_posix()

    def _parse_address(self, raw_address: str, field_name: str = "address") -> int:
        """Parse a hex or decimal address string into a validated 32-bit RV32 integer.

        JSON has no native hex literal, so the LLM passes addresses as strings
        (e.g., '0x00001040' or '4160'). Converting and bounds-checking here
        guarantees the adapter always receives a safe 32-bit integer.
        """
        cleaned = raw_address.strip()
        try:
            # Support both explicit '0x...' hexadecimal and plain base-10 strings.
            addr = int(cleaned, 16) if cleaned.lower().startswith("0x") else int(cleaned, 10)
        except ValueError as exc:
            raise ValueError(
                f"{field_name} must be a valid hex (e.g. '0x00001040') or decimal address."
            ) from exc

        # Ibex is a 32-bit core (RV32): reject negative values or 64-bit addresses.
        if addr < 0 or addr > 0xFFFFFFFF:
            raise ValueError(f"{field_name} out of 32-bit RV32 address range: '{raw_address}'")
        return addr

    def _validate_location(self, location: str) -> str:
        cleaned = location.strip()
        if not self._LOCATION_RE.match(cleaned):
            raise ValueError(
                f"Invalid breakpoint location '{location}'. "
                "Use a C symbol ('main'), 'file.c:line', or '*0xADDR'."
            )
        return cleaned

    # ------------------------------------------------------------------
    # Orchestration methods (10 tools)
    # ------------------------------------------------------------------

    async def start_session(
        self,
        elf_rel_path: str,
        openocd_cfg_rel_path: str | None = None,
        load_elf: bool = True,
        reset_halt: bool = True,
    ) -> DebugSessionInfo:
        rel_elf = self._validate_rel_path(elf_rel_path, "elf_rel_path", expected_ext=".elf")
        cfg_candidate = (openocd_cfg_rel_path or self._default_openocd_cfg).strip()
        if not cfg_candidate:
            raise ValueError(
                "openocd_cfg_rel_path is required (or set DEFAULT_OPENOCD_CFG in server config)."
            )
        rel_cfg = self._validate_rel_path(cfg_candidate, "openocd_cfg_rel_path", expected_ext=".cfg")
        return await self._adapter.start_session(
            elf_rel_path=rel_elf,
            openocd_cfg_rel_path=rel_cfg,
            load_elf=load_elf,
            reset_halt=reset_halt,
        )

    async def stop_session(self) -> DebugSessionInfo:
        return await self._adapter.stop_session()

    async def set_breakpoint(
        self,
        location: str,
        hardware: bool = False,
        temporary: bool = False,
    ) -> BreakpointInfo:
        clean_loc = self._validate_location(location)
        return await self._adapter.set_breakpoint(
            location=clean_loc,
            hardware=hardware,
            temporary=temporary,
        )

    async def remove_breakpoint(self, breakpoint_id: int) -> BreakpointRemovalResult:
        if breakpoint_id < 1:
            raise ValueError(f"breakpoint_id must be >= 1 (got {breakpoint_id}).")
        return await self._adapter.remove_breakpoint(breakpoint_id=breakpoint_id)

    async def continue_execution(self, timeout_seconds: float | None = None) -> StopResult:
        raw = self._default_timeout if timeout_seconds is None else timeout_seconds
        clamped = max(0.5, min(float(raw), 120.0))
        return await self._adapter.continue_execution(timeout_seconds=clamped)

    async def step(self, mode: StepMode = "instruction", count: int = 1) -> StopResult:
        if mode not in self._VALID_STEP_MODES:
            raise ValueError(
                f"Invalid step mode '{mode}'. Expected one of {self._VALID_STEP_MODES}."
            )
        clamped_count = max(1, min(int(count), 50))
        return await self._adapter.step(mode=mode, count=clamped_count)

    async def reset_target(self, halt: bool = True) -> StopResult:
        return await self._adapter.reset_target(halt=halt)

    async def read_registers(
        self,
        include_csrs: bool = True,
        names: list[str] | None = None,
    ) -> RegisterDump:
        """Validate optional register filters and read GPRs/CSRs from the halted target.

        If `names` is omitted, the adapter reads the standard RV32 GPR set plus
        Ibex diagnostic CSRs (when `include_csrs=True`). If explicit names are
        provided, they are sanitized before reaching GDB/MI.
        """
        clean_names: list[str] | None = None
        if names is not None:
            clean_names = []
            # Cap list length to prevent oversized LLM queries from stalling JTAG.
            for raw_name in names[:64]:
                # LLMs often write GDB CLI syntax ('$pc', '$a0'), while GDB/MI
                # register tables expect bare names ('pc', 'a0').
                cleaned = raw_name.strip().lstrip("$")
                if not self._REG_NAME_RE.match(cleaned):
                    raise ValueError(f"Invalid register name: '{raw_name}'")
                clean_names.append(cleaned)

        return await self._adapter.read_registers(
            include_csrs=include_csrs,
            names=clean_names,
        )

    async def read_memory(
        self,
        address: str,
        length_bytes: int = 64,
        word_size: int = 4,
    ) -> MemoryReadResult:
        """Validate address/word size, clamp byte count, and read target memory.

        Clamping `length_bytes` to [1, 1024] avoids slow multi-kilobyte JTAG
        transfers and prevents raw hex dumps from flooding the LLM context window.
        """
        addr = self._parse_address(address)
        clamped_len = max(1, min(int(length_bytes), 1024))

        # Only natural RV32 memory widths (byte, half-word, word) are allowed
        # for little-endian word formatting in the adapter.
        if word_size not in (1, 2, 4):
            raise ValueError(f"word_size must be 1, 2, or 4 (got {word_size}).")

        return await self._adapter.read_memory(
            address=addr,
            length_bytes=clamped_len,
            word_size=word_size,
        )

    async def disassemble(
        self,
        address: str | None = None,
        instruction_count: int = 10,
    ) -> DisasmResult:
        """Validate optional start address, clamp instruction count, and disassemble.

        Passing `address=None` lets the adapter disassemble starting from the
        current target PC; otherwise the explicit address is validated first.
        """
        parsed_addr = self._parse_address(address) if address is not None else None
        # Clamp to [1, 64] instructions to bound JTAG reads and response size.
        clamped_count = max(1, min(int(instruction_count), 64))

        return await self._adapter.disassemble(
            address=parsed_addr,
            instruction_count=clamped_count,
        )