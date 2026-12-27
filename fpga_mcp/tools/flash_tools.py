"""MCP tool interface layer exposing FPGA board probing and flashing to the LLM.

Registers two asynchronous tools on the MCPServer instance:
  1. detect_fpga_board (Verify USB/JTAG connectivity before programming)
  2. flash_bitstream   (Load a `.bit` file into volatile SRAM or SPI Flash)
"""

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from fpga_mcp.schemas.models import BoardProbeResult, FlashResult
from fpga_mcp.services.flash_service import FlashService


def register_flash_tools(mcp: MCPServer, service: FlashService) -> None:
    """Register FPGA board detection and bitstream flashing tools on the server."""

    @mcp.tool()
    async def detect_fpga_board(board: str | None = None) -> BoardProbeResult:
        """Check whether the target FPGA board is connected and visible over JTAG.

        Call this before flashing if you want to verify USB connectivity, power
        state, or JTAG chain access. Returns immediately after probing.

        Args:
            board: Optional openFPGALoader board name (default: 'nexys_a7_100').
        """
        try:
            return await service.detect_board(board=board)
        except Exception as exc:
            raise ToolError(f"Failed to probe FPGA board: {exc}") from exc

    @mcp.tool()
    async def flash_bitstream(
        bitstream_rel_path: str,
        board: str | None = None,
        write_flash: bool = False,
        verify: bool = False,
    ) -> FlashResult:
        """Program a Vivado `.bit` bitstream onto the connected FPGA board.

        Accepts the relative path returned in `artifacts.bitstream_path` by
        `get_vivado_job_status`. Unlike Vivado build tools, this operation runs
        to completion (typically a few seconds) and returns the final result
        directly without polling.

        Args:
            bitstream_rel_path: Relative POSIX path under the workspace root to
                the `.bit` file (e.g., from `artifacts.bitstream_path`).
            board: Optional openFPGALoader board name (default: 'nexys_a7_100').
            write_flash: If False (default), loads into volatile FPGA SRAM (fast,
                lost on power cycle). If True, writes to non-volatile SPI Flash
                so the design persists across power cycles.
            verify: Optional read-back verification after writing SPI Flash.
                Only valid when `write_flash=True`.
        """
        try:
            return await service.flash_bitstream(
                bitstream_rel_path=bitstream_rel_path,
                board=board,
                write_flash=write_flash,
                verify=verify,
            )
        except Exception as exc:
            raise ToolError(f"Failed to flash bitstream: {exc}") from exc