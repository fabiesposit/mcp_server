"""Application service layer for Vivado RTL-to-bitstream workflows.

Sits between the MCP tool interface and the infrastructure adapter, remaining
agnostic of the underlying Docker/Vivado execution backend.

Core responsibilities:
  - Centralizes validation and sanitization of relative POSIX paths (RTL
    directories, `.dcp` checkpoints, and optional `.xdc` constraint files),
    target FPGA `part` identifiers, and `top_module` HDL names.
  - Protects downstream shell/Tcl execution from dirty or non-deterministic
    LLM-generated inputs (e.g., stray whitespace, absolute paths, `..` path
    traversal, wrong file extensions, or malformed identifiers).
  - Exposes orchestration methods for the three standalone workflow stages
    (`start_synthesis`, `start_implementation`, `start_bitstream`), the chained
    wrapper (`start_full_flow`), and bounded job-status polling (`get_status`).
"""

from pathlib import PurePosixPath
import re

from fpga_mcp.adapters.base import VivadoAdapter
from fpga_mcp.schemas.models import VivadoJob


class VivadoService:
    """Orchestrates and validates Vivado synthesis, implementation, and bitstream requests.

    Depends on the `VivadoAdapter` protocol rather than a concrete implementation,
    keeping domain validation and input sanitization decoupled from Docker or
    Vivado execution details.
    """

    # Valid HDL identifier: must start with a letter or underscore, followed by alphanumerics/underscores.
    _IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    # Valid Xilinx/AMD FPGA part string (e.g., 'xc7a100tcsg324-1').
    _PART_RE = re.compile(r"^[A-Za-z0-9_-]+$")

    def __init__(self, adapter: VivadoAdapter, default_part: str) -> None:
        """Initialize the service with an execution adapter and default FPGA part.

        Args:
            adapter: Backend implementation adhering to the VivadoAdapter protocol.
            default_part: Fallback Xilinx/AMD FPGA part string used when callers
                do not specify a target part.
        """
        self._adapter = adapter
        self._default_part = default_part

    # ------------------------------------------------------------------
    # Centralized input parsing & validation helpers
    #
    # Note: Most of the business logic in this decoupled service focuses
    # on strict path and parameter parsing. Because tool arguments come
    # from a non-deterministic LLM, inputs can arrive dirty (extra spaces,
    # leading slashes, path traversal, wrong extensions, or invalid names)
    # and must be normalized and verified before reaching the container.
    # ------------------------------------------------------------------

    def _validate_rel_path(
        self,
        raw_path: str,
        field_name: str,
        *,
        expected_ext: str | None = None,
    ) -> str:
        """Parse and validate a relative POSIX path under `/home/user`.

        Used uniformly across RTL directories, `.dcp` checkpoints, and `.xdc`
        constraint files to strip whitespace, block absolute paths or `..`
        traversal, and optionally enforce an expected file extension.
        """
        # Use PurePosixPath to parse Linux container paths lexically without touching the host OS.
        rel = PurePosixPath(raw_path.strip())
        # Reject absolute paths, parent-directory traversal, and empty/current-dir ('.') inputs.
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise ValueError(
                f"{field_name} must be a valid relative path under /home/user."
            )
        if expected_ext and rel.suffix.lower() != expected_ext:
            raise ValueError(
                f"{field_name} must point to a '{expected_ext}' file (got '{rel.as_posix()}')."
            )
        return rel.as_posix()

    def _validate_top_module(self, top_module: str | None) -> str:
        """Normalize optional `top_module` to `'auto'` or validate its HDL identifier syntax."""
        resolved = (top_module or "").strip() or "auto"
        if resolved != "auto" and not self._IDENT_RE.match(resolved):
            raise ValueError(f"Invalid top module name: '{resolved}'")
        return resolved

    def _validate_part(self, part: str | None) -> str:
        """Resolve optional FPGA `part` against the configured default and validate its format."""
        resolved = (part or self._default_part).strip()
        if not self._PART_RE.match(resolved):
            raise ValueError(f"Invalid FPGA part identifier: '{resolved}'")
        return resolved

    def _validate_optional_xdc(self, xdc_rel_path: str | None) -> str:
        """Normalize optional XDC input to `'auto'`, `'none'`, or a validated `.xdc` relative path."""
        cleaned = (xdc_rel_path or "").strip()
        if not cleaned or cleaned.lower() == "auto":
            return "auto"
        if cleaned.lower() == "none":
            return "none"
        return self._validate_rel_path(cleaned, "xdc_rel_path", expected_ext=".xdc")

    # ------------------------------------------------------------------
    # Workflow orchestration entrypoints (3 standalone stages + wrapper)
    # ------------------------------------------------------------------

    async def start_synthesis(
        self,
        rtl_rel_dir: str,
        top_module: str | None = None,
        part: str | None = None,
    ) -> VivadoJob:
        """Validate inputs and start Stage 1 (RTL synthesis -> post-synthesis `.dcp`)."""
        rel_dir = self._validate_rel_path(rtl_rel_dir, "rtl_rel_dir")
        resolved_top = self._validate_top_module(top_module)
        resolved_part = self._validate_part(part)
        return await self._adapter.start_synthesis(
            rtl_rel_dir=rel_dir,
            top_module=resolved_top,
            part=resolved_part,
        )

    async def start_implementation(
        self,
        dcp_rel_path: str,
        xdc_rel_path: str | None = None,
    ) -> VivadoJob:
        """Validate inputs and start Stage 2 (Place & Route from synthesis `.dcp` + optional `.xdc`)."""
        rel_dcp = self._validate_rel_path(
            dcp_rel_path, "dcp_rel_path", expected_ext=".dcp"
        )
        resolved_xdc = self._validate_optional_xdc(xdc_rel_path)
        return await self._adapter.start_implementation(
            dcp_rel_path=rel_dcp,
            xdc_rel_path=resolved_xdc,
        )

    async def start_bitstream(
        self,
        routed_dcp_rel_path: str,
    ) -> VivadoJob:
        """Validate inputs and start Stage 3 (Bitstream `.bit` generation from routed `.dcp`)."""
        rel_dcp = self._validate_rel_path(
            routed_dcp_rel_path, "routed_dcp_rel_path", expected_ext=".dcp"
        )
        return await self._adapter.start_bitstream(routed_dcp_rel_path=rel_dcp)

    async def start_full_flow(
        self,
        rtl_rel_dir: str,
        top_module: str | None = None,
        xdc_rel_path: str | None = None,
        part: str | None = None,
    ) -> VivadoJob:
        """Wrapper: validate all inputs and start the chained synth -> impl -> bitstream workflow."""
        rel_dir = self._validate_rel_path(rtl_rel_dir, "rtl_rel_dir")
        resolved_top = self._validate_top_module(top_module)
        resolved_xdc = self._validate_optional_xdc(xdc_rel_path)
        resolved_part = self._validate_part(part)
        return await self._adapter.start_full_flow(
            rtl_rel_dir=rel_dir,
            top_module=resolved_top,
            xdc_rel_path=resolved_xdc,
            part=resolved_part,
        )

    async def get_status(self, job_id: str, tail_lines: int = 30) -> VivadoJob:
        """Retrieve current status, artifacts, and bounded log tail for any Vivado job.

        Clamps `tail_lines` to [0, 150] to protect the LLM context window from
        oversized Vivado logs or invalid counts.
        """
        clamped = max(0, min(tail_lines, 150))
        return await self._adapter.get_job_status(job_id=job_id, tail_lines=clamped)