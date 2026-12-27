"""Data schema and contract layer for the FPGA Vivado MCP server.

Defines Pydantic BaseModel classes shared across the adapter, service, and MCP
tool layers. Guarantees runtime type validation, clean JSON serialization over
JSON-RPC, and automatic JSON Schema generation (@mcp_tool) for structured tool outputs
consumed by the LLM client.
"""

from typing import Literal

from pydantic import BaseModel, Field

VivadoStage = Literal["synth", "impl", "bitstream", "full"]
CompletedStage = Literal["synth", "impl", "bitstream"]
JobStatus = Literal["running", "succeeded", "failed"]

FlashTarget = Literal["sram", "flash"]

TargetState = Literal["disconnected", "running", "halted", "error"]
StepMode = Literal["instruction", "step", "next"]

class VivadoArtifacts(BaseModel):
    """Structured build artifacts produced by a Vivado job.

    All file paths are relative to the container home directory ('/home/user')
    so they can be passed directly into subsequent MCP tools.
    """

    resolved_top_module: str | None = None
    stage_completed: CompletedStage | None = None
    xdc_files: list[str] = Field(default_factory=list)
    synth_dcp: str | None = None
    synth_util_rpt: str | None = None
    routed_dcp: str | None = None
    impl_util_rpt: str | None = None
    timing_rpt: str | None = None
    drc_rpt: str | None = None
    wns_ns: float | None = None
    timing_met: bool | None = None
    bitstream_path: str | None = None


class VivadoJob(BaseModel):
    """Status and metadata payload for any asynchronous Vivado workflow job."""

    job_id: str
    stage: VivadoStage
    status: JobStatus
    input_path: str
    top_module: str | None = None
    xdc_path: str | None = None
    part: str | None = None
    elapsed_seconds: float
    exit_code: int | None = None
    artifacts: VivadoArtifacts | None = None
    log_tail: list[str] = Field(default_factory=list)
    
            ### ---- flashing bitstream on fpga ---- ###
    
class BoardProbeResult(BaseModel):
    """Result payload for probing a connected FPGA board over JTAG."""

    detected: bool
    board: str
    exit_code: int
    elapsed_seconds: float
    output_tail: list[str] = Field(default_factory=list)


class FlashResult(BaseModel):
    """Result payload for programming an FPGA bitstream via JTAG."""

    success: bool
    board: str
    bitstream_path: str
    target_memory: FlashTarget
    verified: bool
    elapsed_seconds: float
    exit_code: int
    output_tail: list[str] = Field(default_factory=list)
    
    
    ### ---- JTAG / OpenOCD + GDB debugging ---- ###


class DebugSessionInfo(BaseModel):
    """Lifecycle and connection state for the active OpenOCD + GDB session."""

    active: bool
    state: TargetState
    elf_path: str | None = None
    openocd_cfg: str | None = None
    gdb_port: int
    pc: str | None = None
    loaded_elf: bool = False
    openocd_log_tail: list[str] = Field(default_factory=list)


class BreakpointInfo(BaseModel):
    """Metadata of an installed GDB software or hardware breakpoint."""

    breakpoint_id: int
    location: str
    address: str | None = None
    function: str | None = None
    file: str | None = None
    line: int | None = None
    hardware: bool = False
    temporary: bool = False
    enabled: bool = True


class BreakpointRemovalResult(BaseModel):
    """Confirmation payload after deleting a breakpoint."""

    breakpoint_id: int
    removed: bool


class StopResult(BaseModel):
    """Execution state returned whenever the CPU halts, steps, or times out."""

    state: TargetState
    reason: str
    pc: str | None = None
    function: str | None = None
    file: str | None = None
    line: int | None = None
    breakpoint_id: int | None = None
    timed_out: bool = False
    elapsed_seconds: float = 0.0


class RegisterDump(BaseModel):
    """Architectural GPR and Machine/Debug CSR snapshot from Ibex."""

    pc: str | None = None
    gpr: dict[str, str] = Field(default_factory=dict)
    csr: dict[str, str] = Field(default_factory=dict)
    missing_names: list[str] = Field(default_factory=list)


class MemoryReadResult(BaseModel):
    """Raw hex bytes and little-endian formatted words read from target memory."""

    address: str
    length_bytes: int
    word_size: int
    raw_hex: str
    words: list[str] = Field(default_factory=list)


class DisasmInstruction(BaseModel):
    """Single disassembled RISC-V instruction with raw opcodes."""

    address: str
    opcodes: str | None = None
    instruction: str
    function: str | None = None
    offset: int | None = None


class DisasmResult(BaseModel):
    """Block of disassembled instructions around the requested address or PC."""

    start_address: str
    instructions: list[DisasmInstruction] = Field(default_factory=list)