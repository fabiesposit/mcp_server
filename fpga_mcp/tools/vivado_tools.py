"""MCP tool interface layer exposing modular Vivado workflow operations to the LLM.

Registers five asynchronous tools on the MCPServer instance:
  1. start_rtl_synthesis        (Stage 1: RTL -> synth .dcp)
  2. start_implementation       (Stage 2: synth .dcp + .xdc -> routed .dcp)
  3. start_bitstream_generation (Stage 3: routed .dcp -> .bit)
  4. start_full_bitstream_flow  (Wrapper: chained Stage 1 -> 2 -> 3)
  5. get_vivado_job_status      (Unified status/artifact/log polling)
"""

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from fpga_mcp.schemas.models import VivadoJob
from fpga_mcp.services.vivado_service import VivadoService


def register_vivado_tools(mcp: MCPServer, service: VivadoService) -> None:
    """Register Vivado RTL-to-bitstream MCP tools on the server instance."""

    @mcp.tool()
    async def start_rtl_synthesis(
        rtl_rel_dir: str,
        top_module: str | None = None,
        part: str | None = None,
    ) -> VivadoJob:
        """Stage 1: Start an asynchronous Vivado RTL synthesis job (non-project mode).

        Collects RTL sources (.v, .sv, .vhd, .vhdl) under 'rtl_rel_dir' (skipping
        testbenches and Vivado-generated folders), runs synthesis, and writes
        the utilization report and synthesis checkpoint (.dcp) under
        '<rtl_rel_dir>/<dir_name>.runs/synth_1'.

        Returns immediately with a 'job_id'. Poll 'get_vivado_job_status' until
        completion; on success, 'artifacts.synth_dcp' can be passed directly to
        'start_implementation'.

        Args:
            rtl_rel_dir: Relative POSIX path under '/home/user' containing RTL
                sources (e.g., 'test/test_register').
            top_module: Optional top-level module/entity name. If omitted,
                Vivado auto-detects it via find_top.
            part: Optional Xilinx/AMD FPGA part string (default: xc7a100tcsg324-1).
        """
        try:
            return await service.start_synthesis(
                rtl_rel_dir=rtl_rel_dir,
                top_module=top_module,
                part=part,
            )
        except Exception as exc:
            raise ToolError(f"Failed to start Vivado synthesis: {exc}") from exc

    @mcp.tool()
    async def start_implementation(
        dcp_rel_path: str,
        xdc_rel_path: str | None = None,
    ) -> VivadoJob:
        """Stage 2: Start asynchronous Vivado implementation (opt, place, phys_opt, route).

        Opens a post-synthesis '.dcp' checkpoint (e.g., from 'artifacts.synth_dcp'),
        loads XDC pin/timing constraints, runs Place & Route, and writes the
        routed checkpoint ('<top>_routed.dcp') and utilization/timing/DRC reports
        under '<proj>.runs/impl_1'.

        Returns immediately with a 'job_id'. Poll 'get_vivado_job_status' until
        completion; on success, 'artifacts.routed_dcp' can be passed directly to
        'start_bitstream_generation'.

        Args:
            dcp_rel_path: Relative POSIX path under '/home/user' to the
                post-synthesis '.dcp' checkpoint.
            xdc_rel_path: Optional relative POSIX path to a '.xdc' constraints
                file. If omitted (or 'auto'), Vivado searches the project
                directory for '.xdc' files. Pass 'none' to skip loading XDC.
        """
        try:
            return await service.start_implementation(
                dcp_rel_path=dcp_rel_path,
                xdc_rel_path=xdc_rel_path,
            )
        except Exception as exc:
            raise ToolError(f"Failed to start Vivado implementation: {exc}") from exc

    @mcp.tool()
    async def start_bitstream_generation(
        routed_dcp_rel_path: str,
    ) -> VivadoJob:
        """Stage 3: Start asynchronous Vivado bitstream (.bit) generation.

        Opens a routed '.dcp' checkpoint (e.g., from 'artifacts.routed_dcp', which
        already embeds placement, routing, and XDC constraints) and runs
        'write_bitstream', producing '<top>.bit' alongside the routed checkpoint.

        Note: Bitstream generation requires valid pin/IOSTANDARD constraints
        (loaded during implementation) or Vivado DRC (UCIO-1/NSTD-1) will fail.

        Args:
            routed_dcp_rel_path: Relative POSIX path under '/home/user' to the
                routed '.dcp' checkpoint.
        """
        try:
            return await service.start_bitstream(
                routed_dcp_rel_path=routed_dcp_rel_path,
            )
        except Exception as exc:
            raise ToolError(f"Failed to start bitstream generation: {exc}") from exc

    @mcp.tool()
    async def start_full_bitstream_flow(
        rtl_rel_dir: str,
        top_module: str | None = None,
        xdc_rel_path: str | None = None,
        part: str | None = None,
    ) -> VivadoJob:
        """Wrapper: Run the complete Vivado flow (synthesis -> implementation -> bitstream).

        Chains Stage 1, Stage 2, and Stage 3 sequentially inside the container
        under a single background job. If any stage fails, subsequent stages are
        skipped and partial artifacts from completed stages remain available.

        Returns immediately with a single 'job_id'. Poll 'get_vivado_job_status'
        until completion to read timing results ('artifacts.wns_ns') and the
        final bitstream path ('artifacts.bitstream_path').

        Args:
            rtl_rel_dir: Relative POSIX path under '/home/user' containing RTL
                sources (e.g., 'test/test_register').
            top_module: Optional top-level module/entity name (auto-detected if omitted).
            xdc_rel_path: Optional relative POSIX path to a '.xdc' constraints
                file (auto-detected inside the project folder if omitted).
            part: Optional Xilinx/AMD FPGA part string (default: xc7a100tcsg324-1).
        """
        try:
            return await service.start_full_flow(
                rtl_rel_dir=rtl_rel_dir,
                top_module=top_module,
                xdc_rel_path=xdc_rel_path,
                part=part,
            )
        except Exception as exc:
            raise ToolError(f"Failed to start full Vivado bitstream flow: {exc}") from exc

    @mcp.tool()
    async def get_vivado_job_status(job_id: str, tail_lines: int = 30) -> VivadoJob:
        """Check status, generated artifacts, and recent logs of any Vivado job.

        Works for jobs started by 'start_rtl_synthesis', 'start_implementation',
        'start_bitstream_generation', or 'start_full_bitstream_flow'.

        Args:
            job_id: Unique job identifier returned by any start_* Vivado tool.
            tail_lines: Number of trailing lines to return from Vivado's log
                (default: 30; clamped to 0..150). Increase when diagnosing DRC,
                timing, or synthesis errors.
        """
        try:
            return await service.get_status(job_id=job_id, tail_lines=tail_lines)
        except Exception as exc:
            raise ToolError(str(exc)) from exc