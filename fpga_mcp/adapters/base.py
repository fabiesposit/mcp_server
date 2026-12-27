"""Abstract adapter protocol for Vivado execution backends.

Uses typing.Protocol (structural subtyping) so concrete adapters such as
DockerVivadoAdapter satisfy the contract by matching method signatures without
requiring explicit inheritance. This decouples VivadoService from Docker and
makes it straightforward to swap execution backends or inject mocks in tests.
"""

from typing import Protocol
from fpga_mcp.schemas.models import (
    BoardProbeResult,
    BreakpointInfo,
    BreakpointRemovalResult,
    DebugSessionInfo,
    DisasmResult,
    FlashResult,
    MemoryReadResult,
    RegisterDump,
    StepMode,
    StopResult,
    VivadoJob,
)

class VivadoAdapter(Protocol):
    
    """Structural interface for backends that run and monitor Vivado jobs.

    Any class implementing these async methods with compatible signatures can
    be injected into VivadoService without explicitly subclassing this protocol.
    """
    async def start_synthesis(
        self,
        rtl_rel_dir: str,
        top_module: str,
        part: str,
    ) -> VivadoJob: ...

    async def start_implementation(
        self,
        dcp_rel_path: str,
        xdc_rel_path: str,
    ) -> VivadoJob: ...

    async def start_bitstream(
        self,
        routed_dcp_rel_path: str,
    ) -> VivadoJob: ...

    async def start_full_flow(
        self,
        rtl_rel_dir: str,
        top_module: str,
        xdc_rel_path: str,
        part: str,
    ) -> VivadoJob: ...

    async def get_job_status(
        self,
        job_id: str,
        tail_lines: int = 30,
    ) -> VivadoJob: ...
    

    # Note: if the EDA tool, such as Vivado, or in general the framework, is moved to
    # a remote cluster or workstation and we need SSH or stays local but does not live 
    # in a container we need to write new adapters files and bind them with the service
    
    
            ### ---- flashing bitstream on fpga ---- ###

class FlashAdapter(Protocol):
    """Structural interface for backends that detect and program FPGA boards.

    Decouples FlashService from the concrete programmer and execution host
    (e.g., native macOS openFPGALoader, Docker/OrbStack openFPGALoader with
    USB passthrough, or OpenOCD `pld load`).
    """

    async def detect_board(self, board: str) -> BoardProbeResult: ...

    async def flash_bitstream(
        self,
        bitstream_rel_path: str,
        board: str,
        write_flash: bool = False,
        verify: bool = False,
    ) -> FlashResult: ...
    
    
    
    ### ---- JTAG / OpenOCD + GDB debugging ---- ###


class DebugAdapter(Protocol):
    """Structural interface for JTAG/GDB hardware debugging backends.

    Decouples DebugService from local OpenOCD + RISC-V GDB execution so
    alternative backends (e.g., remote SSH probe or containerized OpenOCD)
    can be plugged in without touching the service or MCP tool layers.
    """

    async def start_session(
        self,
        elf_rel_path: str,
        openocd_cfg_rel_path: str,
        load_elf: bool = True,
        reset_halt: bool = True,
    ) -> DebugSessionInfo: ...

    async def stop_session(self) -> DebugSessionInfo: ...

    async def set_breakpoint(
        self,
        location: str,
        hardware: bool = False,
        temporary: bool = False,
    ) -> BreakpointInfo: ...

    async def remove_breakpoint(
        self,
        breakpoint_id: int,
    ) -> BreakpointRemovalResult: ...

    async def continue_execution(
        self,
        timeout_seconds: float,
    ) -> StopResult: ...

    async def step(
        self,
        mode: StepMode,
        count: int,
    ) -> StopResult: ...

    async def reset_target(
        self,
        halt: bool = True,
    ) -> StopResult: ...

    async def read_registers(
        self,
        include_csrs: bool = True,
        names: list[str] | None = None,
    ) -> RegisterDump: ...

    async def read_memory(
        self,
        address: int,
        length_bytes: int,
        word_size: int = 4,
    ) -> MemoryReadResult: ...

    async def disassemble(
        self,
        address: int | None = None,
        instruction_count: int = 10,
    ) -> DisasmResult: ...