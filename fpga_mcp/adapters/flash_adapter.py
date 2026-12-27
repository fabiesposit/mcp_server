"""Infrastructure adapters for FPGA programming via openFPGALoader.

Implements the `FlashAdapter` protocol with two lightweight concrete backends:
  - `LocalOpenFPGALoaderAdapter`: runs `openFPGALoader` natively on macOS/Linux.
  - `DockerOpenFPGALoaderAdapter`: runs `openFPGALoader` inside the OrbStack
    Docker container via `docker exec` (requires `orb usb attach <id>`).

Both share `_BaseOpenFPGALoaderAdapter` to avoid duplicating CLI flags,
subprocess timeout handling, log cleaning, and DTO construction.
"""

import asyncio
from pathlib import Path, PurePosixPath
import time

from fpga_mcp.schemas.models import BoardProbeResult, FlashResult


class _BaseOpenFPGALoaderAdapter:
    """Shared execution engine for openFPGALoader-based adapters."""

    def __init__(self, binary: str = "openFPGALoader", timeout_seconds: float = 60.0) -> None:
        self._binary = binary
        self._timeout = timeout_seconds

    def _resolve_bitstream(self, bitstream_rel_path: str) -> str:
        """Translate a workspace-relative `.bit` path for the target environment."""
        raise NotImplementedError

    def _wrap_cmd(self, cmd: list[str]) -> list[str]:
        """Optionally wrap the CLI command (e.g., with `docker exec`)."""
        return cmd

    async def _run(self, cmd: list[str]) -> tuple[int, list[str], float]:
        """Execute a command asynchronously with a timeout and clean its output.

        Uses `create_subprocess_exec` (no shell) so spaces in paths are safe
        and child stdout/stderr never corrupt the MCP JSON-RPC stdio stream.
        """
        started = time.monotonic()

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,  # Never hang on interactive prompts.
                stdout=asyncio.subprocess.PIPE,    # Keep CLI output off MCP stdout.
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Executable '{cmd[0]}' not found. Check PATH or set OPENFPGALOADER_BIN."
            ) from exc

        try:
            # Drain both pipes concurrently with a hard timeout so a wedged USB/FTDI
            # port cannot freeze the MCP server indefinitely.
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=self._timeout,
            )
        except TimeoutError as exc:
            # `wait_for` cancels the await, not the OS process: kill and reap it
            # so the USB/JTAG port is released immediately.
            proc.kill()
            await proc.wait()
            raise RuntimeError(
                f"openFPGALoader timed out after {self._timeout:.0f}s."
            ) from exc

        elapsed = round(time.monotonic() - started, 2)
        rc = proc.returncode if proc.returncode is not None else -1

        stdout = stdout_b.decode("utf-8", errors="replace").strip()
        stderr = stderr_b.decode("utf-8", errors="replace").strip()
        combined = "\n".join(s for s in (stdout, stderr) if s)

        # Keep only the final state of `\r`-redrawn progress bars and cap at 40 lines.
        output_tail: list[str] = []
        for line in combined.splitlines():
            segments = [seg.strip() for seg in line.split("\r") if seg.strip()]
            if segments:
                output_tail.append(segments[-1])

        return rc, output_tail[-40:], elapsed

    async def detect_board(self, board: str) -> BoardProbeResult:
        """Probe whether the target FPGA board is reachable over JTAG."""
        cmd = self._wrap_cmd([self._binary, "-b", board, "--detect"])
        rc, output_tail, elapsed = await self._run(cmd)
        return BoardProbeResult(
            detected=(rc == 0),
            board=board,
            exit_code=rc,
            elapsed_seconds=elapsed,
            output_tail=output_tail,
        )

    async def flash_bitstream(
        self,
        bitstream_rel_path: str,
        board: str,
        write_flash: bool = False,
        verify: bool = False,
    ) -> FlashResult:
        """Program a `.bit` file into volatile SRAM (default) or SPI Flash."""
        target_bit_path = self._resolve_bitstream(bitstream_rel_path)

        cmd = [self._binary, "-b", board]
        if write_flash:
            cmd.append("-f")
            if verify:
                cmd.append("--verify")
        cmd.append(target_bit_path)

        rc, output_tail, elapsed = await self._run(self._wrap_cmd(cmd))
        return FlashResult(
            success=(rc == 0),
            board=board,
            bitstream_path=bitstream_rel_path,  # Keep relative path consistent with Vivado DTOs.
            target_memory="flash" if write_flash else "sram",
            verified=bool(write_flash and verify and rc == 0),
            elapsed_seconds=elapsed,
            exit_code=rc,
            output_tail=output_tail,
        )


class LocalOpenFPGALoaderAdapter(_BaseOpenFPGALoaderAdapter):
    """Runs `openFPGALoader` natively on the host machine (macOS/Linux)."""

    def __init__(
        self,
        workspace_root: str,
        binary: str = "openFPGALoader",
        timeout_seconds: float = 60.0,
    ) -> None:
        super().__init__(binary=binary, timeout_seconds=timeout_seconds)
        # Fail fast at startup: we need the host mount root matching `/home/user`.
        if not workspace_root.strip():
            raise ValueError(
                "HOST_WORKSPACE_ROOT must be set when FLASH_BACKEND='local'."
            )
        self._workspace_root = Path(workspace_root).expanduser()

    def _resolve_bitstream(self, bitstream_rel_path: str) -> str:
        # Map relative container path to the host filesystem and check it exists
        # before attempting any USB/JTAG communication.
        bit_path = self._workspace_root / bitstream_rel_path
        if not bit_path.is_file():
            raise FileNotFoundError(f"Bitstream file not found: '{bit_path}'.")
        return str(bit_path)


class DockerOpenFPGALoaderAdapter(_BaseOpenFPGALoaderAdapter):
    """Runs `openFPGALoader` inside the Docker/OrbStack container via `docker exec`."""

    def __init__(
        self,
        container_name: str,
        container_user: str,
        container_home: str,
        binary: str = "openFPGALoader",
        timeout_seconds: float = 60.0,
    ) -> None:
        super().__init__(binary=binary, timeout_seconds=timeout_seconds)
        self._container = container_name
        self._user = container_user
        self._home = PurePosixPath(container_home)

    def _resolve_bitstream(self, bitstream_rel_path: str) -> str:
        return (self._home / bitstream_rel_path).as_posix()

    def _wrap_cmd(self, cmd: list[str]) -> list[str]:
        docker_cmd = ["docker", "exec"]
        if self._user:
            docker_cmd.extend(["-u", self._user])
        docker_cmd.append(self._container)
        return docker_cmd + cmd