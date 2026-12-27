"""Application service layer for FPGA board detection and bitstream flashing.

Sits between the MCP tool layer and the `FlashAdapter` protocol. Enforces
strict validation and sanitization of LLM-generated inputs (relative `.bit`
paths, board identifier allowlist, and valid memory/verify flag combinations)
while staying agnostic of whether flashing runs natively on the host or inside
a container.
"""

from pathlib import PurePosixPath
import re

from fpga_mcp.adapters.base import FlashAdapter
from fpga_mcp.schemas.models import BoardProbeResult, FlashResult


class FlashService:
    """Validates and orchestrates FPGA board probing and bitstream programming."""

    # Valid openFPGALoader board identifier (e.g., 'nexys_a7_100', 'arty_a7_35t').
    _BOARD_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

    def __init__(self, adapter: FlashAdapter, default_board: str) -> None:
        self._adapter = adapter
        self._default_board = default_board

    def _validate_bitstream_path(self, raw_path: str) -> str:
        """Validate a relative POSIX path pointing to a `.bit` file."""
        rel = PurePosixPath(raw_path.strip())
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise ValueError(
                "bitstream_rel_path must be a valid relative path under the workspace root."
            )
        if rel.suffix.lower() != ".bit":
            raise ValueError(
                f"bitstream_rel_path must point to a '.bit' file (got '{rel.as_posix()}')."
            )
        return rel.as_posix()

    def _validate_board(self, board: str | None) -> str:
        """Resolve optional board name against default_board and enforce safe syntax."""
        resolved = (board or self._default_board).strip()
        if not self._BOARD_RE.match(resolved):
            raise ValueError(f"Invalid FPGA board identifier: '{resolved}'")
        return resolved

    async def detect_board(self, board: str | None = None) -> BoardProbeResult:
        """Validate board identifier and probe JTAG connectivity."""
        resolved_board = self._validate_board(board)
        return await self._adapter.detect_board(board=resolved_board)

    async def flash_bitstream(
        self,
        bitstream_rel_path: str,
        board: str | None = None,
        write_flash: bool = False,
        verify: bool = False,
    ) -> FlashResult:
        """Validate inputs and program the bitstream onto the target FPGA board."""
        rel_bit = self._validate_bitstream_path(bitstream_rel_path)
        resolved_board = self._validate_board(board)
        if verify and not write_flash:
            raise ValueError(
                "verify=True is only supported when write_flash=True (non-volatile SPI Flash)."
            )
        return await self._adapter.flash_bitstream(
            bitstream_rel_path=rel_bit,
            board=resolved_board,
            write_flash=write_flash,
            verify=verify,
        )